"""Knuth IM host adapter for bounded foreground child runs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anyio

from knuth.core.invocations import ToolInvocation, ToolInvocationStatus
from knuth.core.runs import AgentRun, child_run_id_for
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


def _digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ForegroundDelegateConfig:
    """Host-owned, bounded child definition used by catalog and supervisor."""

    max_depth: int = 3
    max_children_per_root: int = 8
    max_turns: int = 8

    def __post_init__(self) -> None:
        if self.max_depth < 1:
            raise ValueError("delegate max_depth must be positive")
        if self.max_children_per_root < 1:
            raise ValueError("delegate max_children_per_root must be positive")
        if self.max_turns < 1:
            raise ValueError("delegate max_turns must be positive")

    @property
    def agent_definition_digest(self) -> str:
        return _digest(
            {
                "profile": "knuth-im-foreground-readonly:v2",
                "max_turns": self.max_turns,
            }
        )

    def tool_names(self, depth: int) -> frozenset[str]:
        names = set(FOREGROUND_CHILD_TOOL_NAMES)
        if depth < self.max_depth:
            names.add("delegate")
        return frozenset(names)

    def policy_cap_digest(self, depth: int) -> str:
        return _digest(
            {
                "cap": "knuth-im-foreground-readonly:v2",
                "depth": depth,
                "max_depth": self.max_depth,
                "tool_names": sorted(self.tool_names(depth)),
            }
        )


async def _lineage(
    runtime: AgentRuntime,
    run_id: str,
    *,
    delegate_agent_definition_digest: str,
) -> tuple[int, str]:
    """Return delegate-only depth and top-level root from durable provenance."""
    seen: set[str] = set()
    current = (await runtime.run_state(run_id)).run
    depth = 0
    while current.parent_run_id is not None:
        if current.id in seen:
            raise LedgerError(f"child run provenance cycle at {current.id}")
        seen.add(current.id)
        if (
            current.agent_definition_digest
            == delegate_agent_definition_digest
        ):
            depth += 1
        try:
            current = (await runtime.run_state(current.parent_run_id)).run
        except KeyError as exc:
            raise LedgerError(
                f"child run {run_id} references missing parent"
                f" {current.parent_run_id}"
            ) from exc
    return depth, current.id


class ForegroundDelegateCatalog:
    """Async run-scoped catalog cap reconstructed from durable child facts."""

    def __init__(
        self,
        config: ForegroundDelegateConfig | None = None,
        *,
        passthrough_policy_cap_digests: frozenset[str] = frozenset(),
    ) -> None:
        self.config = config or ForegroundDelegateConfig()
        self._passthrough_policy_cap_digests = (
            passthrough_policy_cap_digests
        )
        self._runtime: AgentRuntime | None = None

    def bind(self, runtime: AgentRuntime) -> None:
        if self._runtime is not None and self._runtime is not runtime:
            raise RuntimeError("foreground delegate catalog is already bound")
        self._runtime = runtime

    async def __call__(self, run_id: str) -> frozenset[str] | None:
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError("foreground delegate catalog is not bound")
        try:
            run = (await runtime.run_state(run_id)).run
        except KeyError:
            # Registry/debug callers may ask for a synthetic run id.
            return None
        if run.parent_run_id is None:
            return None
        if run.policy_cap_digest in self._passthrough_policy_cap_digests:
            return None
        depth, _ = await _lineage(
            runtime,
            run_id,
            delegate_agent_definition_digest=(
                self.config.agent_definition_digest
            ),
        )
        names = self.config.tool_names(depth)
        if (
            run.agent_definition_digest
            != self.config.agent_definition_digest
            or run.policy_cap_digest
            != self.config.policy_cap_digest(depth)
        ):
            # A hot configuration/code change must not widen an existing child.
            return frozenset()
        return names


class ForegroundDelegateToolProvider:
    """A model-visible delegate request whose result is supplied by the host."""

    name = "knuth-delegate"
    _BINDING_REVISION = "knuth-foreground-delegate:v2"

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
    """Drive deterministic child Runs, including bounded foreground recursion."""

    def __init__(
        self,
        runtime: AgentRuntime,
        *,
        config: ForegroundDelegateConfig | None = None,
    ) -> None:
        self._runtime = runtime
        self._config = config or ForegroundDelegateConfig()
        self._creation_lock = anyio.Lock()
        self._active_children: dict[str, str] = {}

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
            try:
                existing = (await self._runtime.run_state(child_run_id)).run
            except KeyError:
                existing = None
            if existing is None:
                parent_depth, root_run_id = await _lineage(
                    self._runtime,
                    parent_run_id,
                    delegate_agent_definition_digest=(
                        self._config.agent_definition_digest
                    ),
                )
                child_depth = parent_depth + 1
                if child_depth > self._config.max_depth:
                    raise LedgerError(
                        f"delegate depth {child_depth} exceeds max depth"
                        f" {self._config.max_depth}"
                    )
                child_count = await self._descendant_count(root_run_id)
                if child_count >= self._config.max_children_per_root:
                    raise LedgerError(
                        f"root run {root_run_id} reached child limit"
                        f" {self._config.max_children_per_root}"
                    )
            else:
                child_depth, _ = await _lineage(
                    self._runtime,
                    child_run_id,
                    delegate_agent_definition_digest=(
                        self._config.agent_definition_digest
                    ),
                )

            live = await self._ensure_child_live(
                child_run_id=child_run_id,
                child_depth=child_depth,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
                prompt=prompt,
                live_manager=live_manager,
            )

        self._active_children[parent_run_id] = child_run_id
        try:
            if live is not None:
                await live.finished.wait()
            child = await self._drive_child_to_boundary(
                child_run_id,
                live_manager,
            )
        finally:
            if self._active_children.get(parent_run_id) == child_run_id:
                self._active_children.pop(parent_run_id, None)

        await self._require_same_child(
            child,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
            prompt=prompt,
        )
        if child.status not in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.INTERRUPTED,
        }:
            return {
                "status": "blocked",
                "childRunId": child_run_id,
                "childStatus": child.status.value,
            }

        outcome, observation = await self._terminal_result(child)
        await self._runtime.submit_tool_result(
            parent_run_id,
            parent_tool_call_id,
            outcome,
            observation,
            tool_status=f"delegate_child_{child.status.value}",
        )
        return {
            "status": "resolved",
            "childRunId": child_run_id,
            "childStatus": child.status.value,
            "outcome": outcome,
        }

    async def interrupt(self, run_id: str, live_manager: Any) -> bool:
        """Route a stop on a waiting parent to the deepest active child."""
        target = self._deepest_active_child(run_id)
        if target is None:
            return False
        return await live_manager.interrupt(target)

    def request_pause(self, run_id: str, live_manager: Any) -> bool:
        """Route pause on a waiting parent to the deepest active child."""
        target = self._deepest_active_child(run_id)
        if target is None:
            return False
        return live_manager.request_pause(
            target,
            reason="delegate_paused_by_user",
        )

    def _deepest_active_child(self, run_id: str) -> str | None:
        target = self._active_children.get(run_id)
        if target is None:
            return None
        seen = {run_id}
        while target in self._active_children and target not in seen:
            seen.add(target)
            target = self._active_children[target]
        return target

    async def _drive_child_to_boundary(
        self,
        child_run_id: str,
        live_manager: Any,
    ) -> AgentRun:
        while True:
            state = await self._runtime.run_state(child_run_id)
            if state.run.status != RunStatus.WAITING_TOOL_RESULT:
                return state.run
            batch = state.open_batch
            waiting = (
                batch.by_status(ToolInvocationStatus.WAITING_TOOL_RESULT)
                if batch is not None
                else ()
            )
            if not waiting:
                live = await self._resume_child(child_run_id, live_manager)
                await live.finished.wait()
                continue
            if any(item.tool_name != "delegate" for item in waiting):
                return state.run
            nested = waiting[0]
            result = await self.resolve(
                child_run_id,
                nested.tool_call_id,
                live_manager,
            )
            if result["status"] != "resolved":
                return (await self._runtime.run_state(child_run_id)).run
            live = await self._resume_child(child_run_id, live_manager)
            await live.finished.wait()

    async def _resume_child(self, run_id: str, live_manager: Any) -> Any:
        async def build_factory() -> Callable[[Any], Any]:
            def make(listener: Any):
                return self._runtime.resume(run_id, listeners=[listener])

            return make

        live, subscriber = await live_manager.start_or_attach(
            run_id,
            prompt=None,
            build_factory=build_factory,
        )
        live.fanout.remove(subscriber)
        await subscriber.aclose()
        return live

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
        child_depth: int,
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
            await self._require_same_child(
                child.run,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
                prompt=prompt,
            )
            if child.run.status in {RunStatus.CREATED, RunStatus.RUNNING}:
                raise LedgerError(
                    f"child run {child_run_id} is {child.run.status.value} without"
                    " a local live session; explicit crash recovery is required"
                )
            return None

        async def build_factory() -> Callable[[Any], Any]:
            def make(listener: Any):
                return self._runtime.start(
                    prompt,
                    run_id=child_run_id,
                    parent_run_id=parent_run_id,
                    parent_tool_call_id=parent_tool_call_id,
                    max_turns=self._config.max_turns,
                    agent_definition_digest=(
                        self._config.agent_definition_digest
                    ),
                    policy_cap_digest=(
                        self._config.policy_cap_digest(child_depth)
                    ),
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

    async def _require_same_child(
        self,
        child: AgentRun,
        *,
        parent_run_id: str,
        parent_tool_call_id: str,
        prompt: str,
    ) -> None:
        depth, _ = await _lineage(
            self._runtime,
            child.id,
            delegate_agent_definition_digest=(
                self._config.agent_definition_digest
            ),
        )
        if (
            child.parent_run_id != parent_run_id
            or child.parent_tool_call_id != parent_tool_call_id
            or child.query != prompt
            or child.max_turns != self._config.max_turns
            or child.agent_definition_digest
            != self._config.agent_definition_digest
            or child.policy_cap_digest
            != self._config.policy_cap_digest(depth)
        ):
            raise LedgerError(
                f"child run {child.id} conflicts with the frozen delegate request"
            )

    async def _descendant_count(self, root_run_id: str) -> int:
        count = 0
        pending = [root_run_id]
        while pending:
            parent = pending.pop()
            children = await self._runtime.child_runs(
                parent,
                limit=1000,
            )
            count += sum(
                child.agent_definition_digest
                == self._config.agent_definition_digest
                for child in children
            )
            if count >= self._config.max_children_per_root:
                return count
            pending.extend(child.id for child in children)
        return count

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
    "ForegroundDelegateCatalog",
    "ForegroundDelegateConfig",
    "ForegroundDelegateSupervisor",
    "ForegroundDelegateToolProvider",
]
