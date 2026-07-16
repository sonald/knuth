from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from pydantic import Field

from knuth.core.types import KnuthModel, RunStatus


_CHILD_RUN_PREFIX = "run_child_"


def child_run_id_for(
    parent_run_id: str,
    parent_tool_call_id: str,
    child_key: str | None = None,
) -> str:
    """Derive a durable child id within one parent tool invocation.

    ``child_key=None`` preserves the original one-child delegate identity.
    A stable non-empty key lets an orchestrating tool own multiple children
    without inventing a separate workflow aggregate.
    """
    if not parent_run_id or not parent_tool_call_id:
        raise ValueError("parent run id and parent tool call id are required")
    if child_key is not None and not child_key:
        raise ValueError("child key must be non-empty when provided")
    identity = (
        f"knuth://delegate/{parent_run_id}/{parent_tool_call_id}"
        if child_key is None
        else (
            "knuth://child/"
            f"{parent_run_id}/{parent_tool_call_id}/{child_key}"
        )
    )
    return f"{_CHILD_RUN_PREFIX}{uuid5(NAMESPACE_URL, identity).hex}"


def is_child_run_id(run_id: str) -> bool:
    return run_id.startswith(_CHILD_RUN_PREFIX)


class AgentRun(KnuthModel):
    """Run projection row: status and cursor state folded from decision events."""

    id: str
    query: str
    status: RunStatus = RunStatus.CREATED
    created_at: str
    updated_at: str
    max_turns: int = Field(default=32, ge=1)
    parent_run_id: str | None = None
    parent_tool_call_id: str | None = None
    child_key: str | None = None
    agent_definition_digest: str | None = None
    policy_cap_digest: str | None = None

    # Projection cursor state (derived, rebuildable by refolding events).
    steps: int = 0
    # ``steps`` is a monotonic attempt counter (every ``step.started``, including
    # attempts later abandoned by an interrupt). ``committed_turns`` counts only
    # model turns that completed, so interrupted attempts never consume the
    # user-visible ``max_turns`` budget.
    committed_turns: int = 0
    open_batch_id: str | None = None
    current_step_id: str | None = None
    last_seq: int = 0


class Artifact(KnuthModel):
    """Immutable blob referenced by events; part of the ledger's side store."""

    id: str
    run_id: str
    kind: str
    sha256: str
    created_at: str


__all__ = [
    "AgentRun",
    "Artifact",
    "child_run_id_for",
    "is_child_run_id",
]
