"""Translate Battalion's synchronous role contract to ExecIt 0.1.0.dev0."""
from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from importlib.metadata import version
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from battalion.execution import record_llm_call, record_stream_observation
from battalion.llm.client import InfraFailure
from battalion.llm.configuration import InferenceConfigurationError, NodeLLMConfig
from battalion.llm.cost_policy import CostPolicy, active_cost_policy
from battalion.state.models import LLMCallCost

if TYPE_CHECKING:
    import execit


def _library():
    try:
        if version("execit") == "0.1.0.dev0":
            import execit
            return execit
    except ImportError:
        pass
    raise InferenceConfigurationError(
        "ExecIt transport requires the execit 0.1.0.dev0 wheel on Python 3.14"
    )


def _request(
    config: NodeLLMConfig, messages: list[dict[str, str]], *,
    stream: bool, policy: CostPolicy,
) -> execit.Request:
    lib = _library()
    provider, _, model = config.model.partition("/")
    endpoint = config.endpoint_url
    if provider == "ollama_chat":
        provider = "ollama"
        if endpoint in ("http://localhost:11434", "http://127.0.0.1:11434"):
            endpoint = "http://127.0.0.1:11434/v1"
    if not model or provider not in ("openai", "ollama", "groq"):
        raise InferenceConfigurationError("ExecIt requires a supported provider/model")
    if config.is_keyless != (provider == "ollama"):
        raise InferenceConfigurationError("Only Ollama requires keyless ExecIt requests")
    if config.inference_location == "local" and provider != "ollama":
        raise InferenceConfigurationError("Hosted ExecIt targets cannot be classified local")
    if (config.backend or "").casefold() == "freellmapi":
        raise InferenceConfigurationError("ExecIt does not support FreeLLMAPI routing")

    params = config.extra_params
    if params.keys() - {"max_tokens", "max_completion_tokens", "top_p", "timeout"}:
        raise InferenceConfigurationError("Unsupported ExecIt generation setting")
    if "max_tokens" in params and "max_completion_tokens" in params:
        raise InferenceConfigurationError("Specify only one ExecIt output token limit")
    if any(set(message) != {"role", "content"} for message in messages):
        raise InferenceConfigurationError("ExecIt requires text role/content messages")

    constraints = [lib.Constraint.STREAMING if stream else lib.Constraint.NON_STREAMING]
    if not config.max_retries:
        constraints.append(lib.Constraint.NO_RETRIES)
    if policy is CostPolicy.LOCAL_ONLY:
        constraints.append(lib.Constraint.LOCAL_ONLY)
    if policy is not CostPolicy.PAID_CAPABLE:
        constraints.append(lib.Constraint.ZERO_COST)
    request = lib.Request(
        request_id=f"llm-{uuid4()}",
        target=lib.Target(provider, model, endpoint),
        messages=tuple(lib.Message(**message) for message in messages),
        credential=None if config.is_keyless else config.api_key_env or f"{provider.upper()}_API_KEY",
        generation=lib.Generation(
            temperature=config.temperature, top_p=params.get("top_p"),
            max_output_tokens=params.get("max_tokens", params.get("max_completion_tokens")),
        ),
        constraints=tuple(constraints),
        retry_allowance=config.max_retries,
        timeout=params.get("timeout", 30),
    )
    failure = lib.preflight(request, stream=stream)
    if failure:
        raise InferenceConfigurationError(f"ExecIt preflight failed ({failure.detail or failure.category})")
    return request


def setup_request(config: NodeLLMConfig, policy: CostPolicy) -> execit.Request:
    """Check the real settings before bounding the one-token setup probe."""
    request = _request(config, [{"role": "user", "content": "ping"}], stream=False, policy=policy)
    return replace(request, retry_allowance=0, generation=replace(request.generation, max_output_tokens=1))


def _run(handle: execit.Execution) -> execit.Result:
    # A synchronous host may already be running an event loop. Preserve the
    # active node capture and cost policy in that case.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(copy_context().run, asyncio.run, handle.run()).result()
    return asyncio.run(handle.run())


def execute(
    node: str, config: NodeLLMConfig, messages: list[dict[str, str]], *,
    on_stream: Callable[[dict], None] | None = None,
    probe: bool = False,
) -> dict:
    """Never replay after a stream, callback, evidence or provider failure."""
    attempts = 0
    try:
        request = setup_request(config, active_cost_policy()) if probe else _request(
            config, messages, stream=on_stream is not None, policy=active_cost_policy(),
        )
        lib = _library()

        def forward(event):
            if isinstance(event, lib.StreamEvent):
                kind = "token" if event.kind == "content" else "reasoning"
                on_stream({"type": kind, "content": event.text})
                record_stream_observation(kind, event.text)

        handle = lib.Execution(
            request, stream=on_stream is not None,
            on_event=forward if on_stream is not None else None,
            credential_resolver=os.environ.get if request.credential else None,
        )
        try:
            result = _run(handle)
        except lib.CallbackError:
            result = handle.report
        attempts = len(result.attempts)
        inputs, outputs = result.input_usage, result.output_usage
        if attempts and not probe:
            # dev0 never reports charges. No price estimate or zero is implied.
            record_llm_call(LLMCallCost(
                call_id=request.request_id, transport="execit", attempts=attempts,
                outcome=result.status, model=result.reported_model or config.model,
                requested_model=config.model, response_model=result.reported_model,
                endpoint_url=request.target.endpoint, backend=config.backend,
                inference_location=config.inference_location, cost_policy=active_cost_policy(),
                input_tokens=inputs.value, output_tokens=outputs.value,
                input_completeness=inputs.completeness, output_completeness=outputs.completeness,
            ))
        if result.failure:
            failure = result.failure
            raise InfraFailure(node, config.model, attempts, RuntimeError(
                f"ExecIt {failure.phase} failure ({failure.detail or failure.category})"
            ))
        return {
            "choices": [{"message": {"content": result.content}}],
            "model": result.reported_model,
            "usage": {"prompt_tokens": inputs.value, "completion_tokens": outputs.value},
        }
    except InfraFailure:
        raise
    except InferenceConfigurationError as exc:
        raise InfraFailure(node, config.model, attempts, exc) from None
    except Exception:
        raise InfraFailure(node, config.model, attempts, RuntimeError("ExecIt execution failed")) from None
