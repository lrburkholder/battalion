"""Per-role inference dispatch and Battalion infrastructure failures."""
from __future__ import annotations

import time
from typing import Any, Callable

from battalion.llm.configuration import (
    ModelDiversityError, NodeLLMConfig, validate_model_diversity,
)


class InfraFailure(Exception):
    """Raised when an LLM call fails after any permitted retries.
    Distinct from a raw provider exception so graph wiring (BTN-7/BTN-8)
    can route this to interrupt trigger #5 rather than crashing."""

    def __init__(self, node_name: str, model: str, attempts: int, last_error: Exception):
        self.node_name = node_name
        self.model = model
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(
            f"LLM call for node '{node_name}' (model={model}) failed after "
            f"{attempts} attempt(s): {last_error}"
        )


class InferenceIdentityContradiction(InfraFailure):
    """Provider evidence disproves an admitted Driver/Reviewer distinction."""


class CostPolicyViolation(InfraFailure):
    """A provider reported paid inference inside a zero-cost run."""


def build_node_configs(raw: dict[str, dict]) -> dict[str, NodeLLMConfig]:
    """Build per-node LLM configs from plain config data (e.g. loaded from
    a config file). Nodes never hardcode their own model.

    Raises:
        ModelDiversityError: If driver and reviewer models are the same.
    """
    configs = {node: NodeLLMConfig(**cfg) for node, cfg in raw.items()}

    validate_model_diversity(configs)

    return configs


def call_llm(
    node_name: str,
    config: NodeLLMConfig,
    messages: list[dict[str, str]],
    completion_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    backoff_seconds: float = 0.0,
    on_stream: Callable[[dict], None] | None = None,
) -> Any:
    """Dispatch exactly once. Each transport owns its own retry boundary."""
    if config.transport == "execit":
        from battalion.llm.execit_client import execute

        if completion_fn is not None or backoff_seconds:
            raise InfraFailure(node_name, config.model, 0, ValueError(
                "ExecIt controls completion and retry timing"
            ))
        return execute(node_name, config, messages, on_stream=on_stream)

    from battalion.llm.litellm_client import complete

    return complete(
        node_name, config, messages, completion_fn,
        sleep_fn, backoff_seconds, on_stream,
    )
