"""Installed ExecIt contract through Battalion. HTTP never leaves this process."""
import asyncio
import json
from dataclasses import asdict
from importlib.metadata import version

import pytest
from typer.testing import CliRunner

from battalion.cli import app
from battalion.config import load_config
from battalion.execution import ExecutionCapture, summarize_costs
from battalion.llm.client import InfraFailure, NodeLLMConfig, call_llm
from battalion.llm.configuration import InferenceConfigurationError
from battalion.llm.cost_policy import CostPolicy, cost_policy_context
from battalion.llm.response import extract_content
from battalion.nodes.architect import run_architect
from battalion.setup import ConnectivityCheckFailed, MissingApiKey, run_setup
from battalion.state.models import CostSource, RunStatus
from battalion.state.persistence import load_state, save_state
from support.graph import invoke_graph
from support.responses import litellm_response
from support.state import make_llm_configs, make_run_state

pytest.importorskip("execit")
import httpx2

OLLAMA = "http://127.0.0.1:11434/v1"
GROQ = "https://api.groq.com/openai/v1"
MESSAGES = [{"role": "system", "content": "Answer briefly."},
            {"role": "user", "content": "hello"}]


@pytest.fixture
def wire(monkeypatch):
    """Exercise real SDK serialization and stream parsing with scripted HTTP."""
    assert version("execit") == "0.1.0.dev0"
    sent, replies = [], []

    def respond(request):
        sent.append((str(request.url), request.headers.get("authorization"), json.loads(request.content)))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda **_: httpx2.MockTransport(respond))
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-test")
    monkeypatch.setenv("GROQ_API_KEY", "groq-test")
    monkeypatch.setenv("CUSTOM_KEY", "custom-test")
    return sent, replies


def response():
    data = litellm_response("answer")
    data.update(id="reply", object="chat.completion", created=123, model="reported",
                usage={"prompt_tokens": 0})
    data["choices"][0].update(index=0, finish_reason="stop")
    data["choices"][0]["message"]["role"] = "assistant"
    return httpx2.Response(200, json=data)


def stream_response(*, interrupted=False):
    common = dict(id="reply", object="chat.completion.chunk", model="reported", created=123)
    frames = [
        dict(common, choices=[dict(index=0, delta={"role": "assistant", "reasoning_content": "why"})]),
        dict(common, choices=[dict(index=0, delta={"content": "answer"})]),
    ]
    if not interrupted:
        frames.append(dict(common, choices=[dict(index=0, delta={}, finish_reason="stop")]))
    frames.append(dict(common, choices=[], usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}))
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    if not interrupted:
        body += "data: [DONE]\n\n"
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                           stream=httpx2.ByteStream(body.encode()))


@pytest.mark.parametrize("model,endpoint,key_env,url,bearer", [
    pytest.param("ollama_chat/qwen2.5:0.5b", "http://localhost:11434", None, OLLAMA, None, id="native-ollama"),
    pytest.param("ollama/qwen3.5:4b", OLLAMA, None, OLLAMA, None, id="ollama-4b"),
    pytest.param("ollama/qwen3.5:9b", OLLAMA, None, OLLAMA, None, id="ollama-9b"),
    pytest.param("groq/openai/gpt-oss-20b", GROQ, None, GROQ, "Bearer groq-test", id="groq"),
    pytest.param("openai/gpt-4o-mini", None, "CUSTOM_KEY", "https://api.openai.com/v1",
                 "Bearer custom-test", id="openai"),
])
@pytest.mark.parametrize("stream", [False, True], ids=["ordinary", "stream"])
def test_role_request_and_durable_evidence(tmp_path, wire, model, endpoint, key_env, url, bearer, stream):
    sent, replies = wire
    replies.append(stream_response() if stream else response())
    config = NodeLLMConfig(model=model, endpoint_url=endpoint, api_key_env=key_env,
                           transport="execit", temperature=0.25, backend="configured",
                           extra_params={"max_tokens": 128, "top_p": 0.8})
    state = make_run_state()
    capture = ExecutionCapture.start(state, "driver_red", model, tmp_path)
    events = []
    reply = call_llm("driver", config, MESSAGES, on_stream=events.append if stream else None)
    finished = capture.finish(state, state)
    assert extract_content(reply) == "answer"
    [(destination, auth, body)] = sent
    assert (destination, auth) == (url + "/chat/completions", bearer)
    assert body["model"] == model.split("/", 1)[1]
    assert body["messages"] == MESSAGES
    assert (body["temperature"], body["max_completion_tokens"], body["top_p"]) == (0.25, 128, 0.8)
    if "qwen3.5" in model:
        assert body["reasoning_effort"] == "none"
    if url == GROQ:
        assert body["include_reasoning"] is False
    path = tmp_path / "run.json"
    save_state(finished, path)
    record = load_state(path).execution_record
    assert record == finished.execution_record
    assert "custom-test" not in path.read_text(encoding="utf-8")
    [execution] = record.node_executions
    [call] = execution.llm_calls
    assert (call.transport, call.attempts, call.outcome) == ("execit", 1, "completed")
    assert (call.requested_model, call.response_model, call.backend) == (model, "reported", "configured")
    assert call.endpoint_url == (url if endpoint else None)
    assert call.routed_model is None and call.routed_provider is None
    assert call.cost is None and call.cost_source is CostSource.UNKNOWN
    if stream:
        assert events == [{"type": "reasoning", "content": "why"}, {"type": "token", "content": "answer"}]
        assert (execution.streamed_reasoning_characters, execution.streamed_content_characters) == (3, 6)
        assert (call.input_tokens, call.output_tokens, call.input_completeness) == (4, 2, "unknown")
    else:
        assert (call.input_tokens, call.output_tokens, call.output_completeness) == (0, None, "unknown")
        summary = summarize_costs(record)
        assert summary["input_tokens"] == 0 and summary["output_tokens"] is None
        assert summary["phases"][0]["output_tokens"] is None


def test_setup_cli_selects_transport_per_role_and_rejects_missing_runtime_key(wire, tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    result = CliRunner().invoke(app, [
        "setup", "--config", str(path), "--no-validate", "--transport", "architect=execit",
        "--model-architect", "groq/openai/gpt-oss-20b", "--endpoint", f"architect={GROQ}",
    ])
    assert result.exit_code == 0, result.output
    models = load_config(path).models
    assert models["architect"].transport == "execit" and models["driver"].transport == "litellm"
    monkeypatch.delenv("GROQ_API_KEY")
    with pytest.raises(InfraFailure, match="credential") as error:
        call_llm("architect", models["architect"], MESSAGES)
    assert not wire[0] and error.value.attempts == 0


def test_setup_validates_real_routes_once_and_rereads_auth_at_runtime(wire, tmp_path, monkeypatch):
    sent, replies = wire
    local = dict(transport="execit", model="ollama_chat/qwen3.5:4b", endpoint_url="http://localhost:11434",
                 canonical_model_family="qwen", extra_params={"max_completion_tokens": 64})
    hosted = dict(transport="execit", model="groq/openai/gpt-oss-20b", endpoint_url=GROQ,
                  api_key_env="CUSTOM_KEY", canonical_model_family="gpt-oss")
    models = {"default": local, "reviewer": hosted}
    path = tmp_path / "config.yaml"
    monkeypatch.delenv("CUSTOM_KEY")
    with pytest.raises(MissingApiKey):
        run_setup(path, existing_yaml={"models": models})
    assert not sent and not path.exists()

    monkeypatch.setenv("CUSTOM_KEY", "probe-secret")
    replies.extend([response(), response(), response()])
    run_setup(path, existing_yaml={"models": models})
    assert [(auth, body["max_completion_tokens"]) for _, auth, body in sent] == [
        (None, 1), ("Bearer probe-secret", 1),
    ]
    assert "probe-secret" not in path.read_text()
    monkeypatch.setenv("CUSTOM_KEY", "runtime-secret")
    config = load_config(path).models["reviewer"]
    call_llm("reviewer", config, MESSAGES)
    assert sent[-1][1] == "Bearer runtime-secret"


@pytest.mark.parametrize("fields", [
    pytest.param(dict(model="openai/test", endpoint_url="https://other.invalid/v1"), id="override"),
    pytest.param(dict(model="ollama/other", endpoint_url=OLLAMA), id="unqualified-tag"),
    pytest.param(dict(model="ollama/qwen3.5:4b", endpoint_url=OLLAMA, api_key_env="CUSTOM_KEY"), id="local-key"),
    pytest.param(dict(model="groq/openai/gpt-oss-20b", endpoint_url=GROQ, keyless=True), id="missing-auth"),
    pytest.param(dict(model="openai/test", extra_params={"seed": 42}), id="unsupported-setting"),
    pytest.param(dict(model="openai/test", extra_params={"max_tokens": 0}), id="invalid-limit"),
])
def test_rejected_route_never_reaches_either_transport_or_saves(wire, tmp_path, fields):
    sent, _ = wire
    config = NodeLLMConfig(transport="execit", **fields)
    with pytest.raises(InfraFailure) as error:
        call_llm("architect", config, MESSAGES)
    assert error.value.attempts == 0
    path = tmp_path / "config.yaml"
    with pytest.raises(InferenceConfigurationError):
        run_setup(path, node_overrides={"architect": asdict(config)}, validate=False)
    assert not path.exists() and not sent


@pytest.mark.parametrize("policy", [CostPolicy.LOCAL_ONLY, CostPolicy.FREE_ONLY])
def test_mandatory_policy_is_never_downgraded(wire, policy):
    config = NodeLLMConfig(model="ollama/qwen3.5:4b", endpoint_url=OLLAMA, transport="execit")
    with cost_policy_context(policy), pytest.raises(InfraFailure, match="unverified") as error:
        call_llm("driver", config, MESSAGES)
    assert error.value.attempts == 0 and not wire[0]


def test_before_send_retry_then_interrupted_stream_is_not_replayed(wire, tmp_path):
    from execit._retry import BeforeSendFailure  # dev0's synthetic no-bytes-sent marker

    sent, replies = wire
    replies.extend([BeforeSendFailure("test"), stream_response(interrupted=True)])
    config = NodeLLMConfig(transport="execit", model="openai/gpt-4o-mini", max_retries=3)
    state = make_run_state()
    capture = ExecutionCapture.start(state, "architect", config.model, tmp_path)
    events = []

    async def host():
        call_llm("architect", config, MESSAGES, on_stream=events.append)

    with pytest.raises(InfraFailure, match="incomplete_stream") as error:
        asyncio.run(host())
    [execution] = capture.finish(state, state).execution_record.node_executions
    [call] = execution.llm_calls
    assert error.value.attempts == call.attempts == len(sent) == 2
    assert sent[0] == sent[1]
    assert [event["content"] for event in events] == ["why", "answer"]
    assert (call.outcome, call.output_tokens, call.output_completeness) == ("failed", 2, "partial")


def test_callback_failure_is_sanitized_and_not_replayed(wire):
    sent, replies = wire
    replies.append(stream_response())

    def broken(event):
        raise ValueError("private transcript")

    with pytest.raises(InfraFailure, match="callback") as error:
        call_llm("driver", NodeLLMConfig(transport="execit", model="openai/test"), MESSAGES, on_stream=broken)
    assert error.value.attempts == len(sent) == 1
    assert "private transcript" not in str(error.value)


def test_groq_failure_pauses_real_architect_and_aborts_setup_without_replay(wire, tmp_path):
    sent, replies = wire
    replies.extend(httpx2.Response(429, json={"error": {"message": "groq-test"}}) for _ in range(2))
    config = NodeLLMConfig(transport="execit", model="groq/openai/gpt-oss-20b", endpoint_url=GROQ)
    final = invoke_graph(make_run_state(spec="test"), tmp_path, configs=make_llm_configs(architect=config),
                         architect=run_architect)
    assert final["status"] is RunStatus.AWAITING_HUMAN
    assert final["interrupt_log"][-1].trigger == "infra-failure"
    assert "groq-test" not in repr(final)
    [call] = final["execution_record"].node_executions[0].llm_calls
    assert call.attempts == len(sent) == 1 and call.outcome == "failed"

    path = tmp_path / "config.yaml"
    with pytest.raises(ConnectivityCheckFailed, match="rate_limit") as error:
        run_setup(path, node_overrides={"architect": asdict(config)})
    assert len(sent) == 2 and not path.exists()
    assert "groq-test" not in str(error.value)
