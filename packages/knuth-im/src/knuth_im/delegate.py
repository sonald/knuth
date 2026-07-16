"""Knuth IM host adapter for one-level foreground child runs."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anyio

from knuth.core.invocations import ToolInvocation, ToolInvocationStatus
from knuth.core.runs import AgentRun, child_run_id_for, is_child_run_id
from knuth.core.tools import ToolResult
from knuth.core.types import RunStatus
from knuth_runtime import AgentRuntime, LedgerError
from knuth_toold import (
    ToolEffect,
    ToolManifest,
    ToolRisk,
    ToolRuntimeContext,
)


FOREGROUND_CHILD_TOOL_NAMES = frozenset(
    {
        "read_file",
        "glob",
        "grep",
        "skill",
    }
)


def foreground_delegate_tool_names(run_id: str) -> frozenset[str] | None:
    """Restrict deterministic child runs to the fixed read-only v1 catalog."""
    if is_child_run_id(run_id):
        return FOREGROUND_CHILD_TOOL_NAMES
    return None


class ForegroundDelegateToolProvider:
    """A model-visible delegate request whose result is supplied by the host."""

    name = "knuth-delegate"
    _BINDING_REVISION = "knuth-foreground-delegate:v1"

    async def list_tools(self) -> list[ToolManifest]:
        return [
            ToolManifest(
                name="delegate",
                description=(
                    "Delegate a bounded read-only repository investigation to a"
                    " foreground child agent and wait for its textual result."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 20000,
                        }
                    },
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.READ,
                risk=ToolRisk.LOW,
                max_arguments_bytes=24000,
            )
        ]

    def binding_revision(self, _run_id: str, _tool_name: str) -> str:
        return self._BINDING_REVISION

    async def call_tool(
        self,
        invocation: ToolInvocation,
        _ctx: ToolRuntimeContext,
    ) -> ToolResult:
        return ToolResult.from_error(
            "delegate_not_executable_in_tool_provider",
            (
                f"Delegate call {invocation.tool_call_id} must be driven by the"
                " host foreground delegate supervisor."
            ),
            retryable=False,
        )

    async def awaits_external_result(self, _invocation: ToolInvocation) -> bool:
        return True


class ForegroundDelegateSupervisor:
    """Drive one deterministic child Run, then settle the parent tool result."""

    def __init__(self, runtime: AgentRuntime, *, max_turns: int = 8) -> None:
        if max_turns < 1:
            raise ValueError("delegate max_turns must be positive")
        self._runtime = runtime
        self._max_turns = max_turns
        self._creation_lock = anyio.Lock()

    async def resolve(
        self,
        parent_run_id: str,
        parent_tool_call_id: str,
        live_manager: Any,
    ) -> dict[str, Any]:
        invocation = await self._delegate_invocation(
            parent_run_id,
            parent_tool_call_id,
        )
        prompt = invocation.args.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise LedgerError("delegate prompt must be a non-empty string")
        child_run_id = child_run_id_for(parent_run_id, parent_tool_call_id)

        async with self._creation_lock:
            live = await self._ensure_child_live(
                child_run_id=child_run_id,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
                prompt=prompt,
                live_manager=live_manager,
            )

        if live is not None:
            await live.finished.wait()

        child = await self._runtime.run_state(child_run_id)
        self._require_same_child(
            child.run,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
            prompt=prompt,
        )
        if child.run.status not in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.INTERRUPTED,
        }:
            return {
                "status": "blocked",
                "childRunId": child_run_id,
                "childStatus": child.run.status.value,
            }

        outcome, observation = await self._terminal_result(child.run)
        await self._runtime.submit_tool_result(
            parent_run_id,
            parent_tool_call_id,
            outcome,
            observation,
            tool_status=f"delegate_child_{child.run.status.value}",
        )
        return {
            "status": "resolved",
            "childRunId": child_run_id,
            "childStatus": child.run.status.value,
            "outcome": outcome,
        }

    async def _delegate_invocation(
        self,
        parent_run_id: str,
        parent_tool_call_id: str,
    ) -> ToolInvocation:
        state = await self._runtime.run_state(parent_run_id)
        batch = state.open_batch
        if batch is None:
            raise LedgerError(f"run {parent_run_id} has no open delegate batch")
        invocation = next(
            (
                item
                for item in batch.invocations
                if item.tool_call_id == parent_tool_call_id
            ),
            None,
        )
        if invocation is None:
            raise LedgerError(
                f"unknown delegate tool call {parent_tool_call_id} in {parent_run_id}"
            )
        if invocation.tool_name != "delegate":
            raise LedgerError(
                f"tool call {parent_tool_call_id} is {invocation.tool_name}, not delegate"
            )
        if invocation.status not in {
            ToolInvocationStatus.WAITING_TOOL_RESULT,
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
        }:
            raise LedgerError(
                f"delegate tool call {parent_tool_call_id} is"
                f" {invocation.status.value}, not waiting or resolved"
            )
        return invocation

    async def _ensure_child_live(
        self,
        *,
        child_run_id: str,
        parent_run_id: str,
        parent_tool_call_id: str,
        prompt: str,
        live_manager: Any,
    ) -> Any | None:
        attached = live_manager.attach_if_live(child_run_id)
        if attached is not None:
            live, subscriber = attached
            live.fanout.remove(subscriber)
            await subscriber.aclose()
            return live

        try:
            child = await self._runtime.run_state(child_run_id)
        except KeyError:
            child = None

        if child is not None:
            self._require_same_child(
                child.run,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
                prompt=prompt,
            )
            if child.run.status == RunStatus.RUNNING:
                raise LedgerError(
                    f"child run {child_run_id} is running without a local live"
                    " session; explicit crash recovery is required"
                )
            return None

        async def build_factory() -> Callable[[Any], Any]:
            def make(listener: Any):
                return self._runtime.start(
                    prompt,
                    run_id=child_run_id,
                    parent_run_id=parent_run_id,
                    parent_tool_call_id=parent_tool_call_id,
                    max_turns=self._max_turns,
                    listeners=[listener],
                )

            return make

        live, subscriber = await live_manager.start_or_attach(
            child_run_id,
            prompt=prompt,
            build_factory=build_factory,
        )
        live.fanout.remove(subscriber)
        await subscriber.aclose()
        return live

    def _require_same_child(
        self,
        child: AgentRun,
        *,
        parent_run_id: str,
        parent_tool_call_id: str,
        prompt: str,
    ) -> None:
        if (
            child.parent_run_id != parent_run_id
            or child.parent_tool_call_id != parent_tool_call_id
            or child.query != prompt
            or child.max_turns != self._max_turns
        ):
            raise LedgerError(
                f"child run {child.id} conflicts with the frozen delegate request"
            )

    async def _terminal_result(
        self,
        child: AgentRun,
    ) -> tuple[str, str]:
        page = await self._runtime.events(child.id, limit=1000)
        terminal = next(
            (
                event
                for event in reversed(page.events)
                if event.type
                in {
                    "run.succeeded",
                    "run.failed",
                    "run.cancelled",
                    "run.interrupted",
                }
            ),
            None,
        )
        payload: dict[str, Any] = {
            "child_run_id": child.id,
            "status": child.status.value,
        }
        if terminal is not None and terminal.type == "run.succeeded":
            payload["answer"] = terminal.answer
        elif terminal is not None and terminal.type == "run.failed":
            payload["error"] = terminal.error.model_dump(mode="json")
        elif terminal is not None and terminal.type == "run.cancelled":
            payload["reason"] = terminal.reason
        elif terminal is not None and terminal.type == "run.interrupted":
            payload["reason"] = terminal.reason
            payload["active_phase"] = terminal.active_phase

        outcome = "succeeded" if child.status == RunStatus.SUCCEEDED else "failed"
        return (
            outcome,
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )


__all__ = [
    "FOREGROUND_CHILD_TOOL_NAMES",
    "ForegroundDelegateSupervisor",
    "ForegroundDelegateToolProvider",
    "foreground_delegate_tool_names",
]
