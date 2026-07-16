from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from knuth.core.commands import (
    CommandInvocation,
    parse_slash_invocation,
    render_skill_command_prompt,
)
from knuth.core.types import RunStatus
from knuth_runtime.observation import RuntimeEventInterest, RuntimeEventOverflowPolicy

from knuth_cli.interactive_commands import builtin_command_catalog, load_command_catalog

FeedbackCallback = Callable[[str], Awaitable[None] | None]
StatusCallback = Callable[[str], Awaitable[None] | None]
UsageCallback = Callable[[object], Awaitable[None] | None]
_INTERRUPT_DEADLINE_S = 5.0


class _WorkbenchTurnForced(Exception):
    def __init__(self, run_id: str | None) -> None:
        super().__init__("turn force-stopped")
        self.run_id = run_id


class _WorkbenchRenderer:
    interest = RuntimeEventInterest.for_prefixes("model.", "tool.", "approval.")
    required = False
    buffer_size = 1000
    overflow_policy = RuntimeEventOverflowPolicy.BLOCK

    def __init__(
        self,
        on_feedback: FeedbackCallback | None,
        on_usage: UsageCallback | None = None,
    ) -> None:
        self._on_feedback = on_feedback
        self._on_usage = on_usage
        self._content: list[str] = []
        self._reasoning: list[str] = []

    async def handle_event(self, event) -> None:
        event_type = getattr(event, "type", None)
        if event_type == "model.content.delta":
            self._content.append(getattr(event, "delta", ""))
        elif event_type == "model.reasoning.delta":
            self._reasoning.append(getattr(event, "delta", ""))
        elif event_type == "model.reasoning.completed":
            await self._flush_reasoning()
        elif event_type == "model.completed":
            if self._on_usage is not None and getattr(event, "usage", None) is not None:
                result = self._on_usage(event)
                if hasattr(result, "__await__"):
                    await result
            await self.flush()
        elif event_type == "model.failed":
            error = getattr(getattr(event, "error", None), "message", "model failed")
            await self._emit(f"error: {error}")
        elif event_type == "model.aborted":
            await self._emit("aborted")
        elif event_type == "tool.invocation_started":
            await self._emit(f"tool started: {getattr(event, 'tool_name', 'tool')}")
        elif event_type == "tool.invocation_completed":
            await self._emit(f"tool completed: {getattr(event, 'tool_name', 'tool')}")
        elif event_type == "approval.requested":
            await self._emit(f"approval required: {getattr(event, 'title', '')}")

    async def flush(self) -> None:
        text = "".join(self._content).strip()
        self._content = []
        if text:
            await self._emit(text)

    async def _flush_reasoning(self) -> None:
        text = "".join(self._reasoning).strip()
        self._reasoning = []
        if text:
            await self._emit(f"reasoning: {text}")

    async def _emit(self, text: str) -> None:
        if self._on_feedback is None or not text:
            return
        result = self._on_feedback(text)
        if hasattr(result, "__await__"):
            await result


class AsyncCLIWorkbenchController:
    def __init__(
        self,
        runtime: Any,
        *,
        on_feedback: FeedbackCallback | None = None,
        on_status: StatusCallback | None = None,
    ) -> None:
        self.runtime = runtime
        self.current_run_id: str | None = None
        self.state = "idle"
        self._active_session = None
        self._pending_parts: list[str] = []
        self._on_feedback = on_feedback
        self._on_status = on_status
        self.transcript: list[str] = []
        self.exit_requested = False
        self._live_usage_events: list[object] = []
        self._interrupt_event: anyio.Event | None = None
        self._force_event: anyio.Event | None = None
        self._interrupt_armed = False

    @property
    def pending_text(self) -> str:
        return "\n\n".join(self._pending_parts)

    def set_callbacks(
        self,
        *,
        on_feedback: FeedbackCallback | None = None,
        on_status: StatusCallback | None = None,
    ) -> None:
        self._on_feedback = on_feedback
        self._on_status = on_status

    async def attach_run(self, run_id: str | None, status: RunStatus | None) -> None:
        self.current_run_id = run_id
        self.state = _state_for_status(status) if run_id is not None else "idle"
        await self._set_status()

    async def handle_error(self, exc: Exception) -> None:
        if self.state == "running":
            self.state = "settled" if self.current_run_id is not None else "idle"
        await self._emit(f"Run failed: {exc.__class__.__name__}: {exc}")
        await self._discard_pending("failure")
        await self._set_status()

    async def submit_text(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self.state == "waiting_approval" and not text.startswith("/"):
            await self._handle_approval_text(text)
            return
        if text.startswith("/"):
            invocation = await self._parse_command(text)
            if invocation is not None:
                await self._handle_command(text, invocation)
                return
        await self._submit_model_visible(text)

    async def interrupt(self) -> None:
        if self._active_session is None:
            await self._emit("no active run")
            return
        interrupt = getattr(self._active_session, "interrupt", None)
        if interrupt is None:
            await self._emit("active run cannot be interrupted")
            return
        if self._interrupt_armed:
            if self._force_event is None:
                self._force_event = anyio.Event()
            if self._force_event is not None:
                self._force_event.set()
            await self._emit("interrupt forced")
            return
        self._interrupt_armed = True
        if self._interrupt_event is None:
            self._interrupt_event = anyio.Event()
        interrupt("user_stop")
        if self._interrupt_event is not None:
            self._interrupt_event.set()
        await self._emit("interrupt sent")

    async def clear_pending(self) -> None:
        self._pending_parts = []
        await self._set_status()

    async def _submit_model_visible(self, text: str) -> None:
        if self.state == "running":
            self._queue_pending(text)
            await self._emit(f"pending queued: {len(text)} chars")
            await self._set_status()
            return
        if self.state in {"waiting_approval", "waiting_tool_result"}:
            await self._emit(f"run is {self.state}; resolve it before sending input")
            return
        if self.pending_text:
            await self._emit("pending follow-up exists; use /pending clear before new input")
            return
        await self._drive_prompt(text)

    async def _drive_prompt(self, prompt: str) -> None:
        while True:
            renderer = _WorkbenchRenderer(self._emit, self._record_usage)
            session_factory = (
                self.runtime.start(prompt, listeners=[renderer])
                if self.current_run_id is None
                else self.runtime.continue_run(
                    self.current_run_id, prompt, listeners=[renderer]
                )
            )
            self.state = "running"
            await self._set_status()
            try:
                async with session_factory as session:
                    self._active_session = session
                    self.current_run_id = getattr(session, "run_id", self.current_run_id)
                    result = await self._await_session_result(session)
            except _WorkbenchTurnForced as forced:
                self.current_run_id = forced.run_id or self.current_run_id
                self.state = "interrupted"
                await self._emit("interrupted (forced)")
                await self._discard_pending("interrupt")
                await self._set_status()
                return
            finally:
                self._active_session = None
                self._interrupt_event = None
                self._force_event = None
                self._interrupt_armed = False
                await renderer.flush()

            self.current_run_id = result.run_id
            self.state = _state_for_status(result.status)
            await self._set_status()
            if result.status == RunStatus.SUCCEEDED and self.pending_text:
                prompt = self.pending_text
                self._pending_parts = []
                continue
            if result.status in {RunStatus.INTERRUPTED, RunStatus.CANCELLED, RunStatus.FAILED}:
                await self._discard_pending(result.status.value)
            if result.status != RunStatus.SUCCEEDED or not self.pending_text:
                return

    async def _handle_command(
        self, raw_text: str, invocation: CommandInvocation
    ) -> None:
        name = invocation.name
        if invocation.command.source == "skill":
            await self._submit_model_visible(
                render_skill_command_prompt(invocation.command.skill_name or name, invocation.raw_args)
            )
            return
        if name in {"help", "tools", "status", "usage", "pending", "interrupt"}:
            await self._handle_immediate_command(name, invocation)
            return
        if name == "skill":
            await self._handle_skill_builtin(invocation)
            return
        if name in {"new", "clear", "resume", "exit", "quit"}:
            if self._has_blocking_run_or_pending():
                await self._emit(
                    f"/{name} waits for the active run to finish or pending to clear"
                )
                return
            if name == "resume":
                await self._resume_command(invocation.raw_args.strip())
                return
            if name in {"exit", "quit"}:
                self.exit_requested = True
                return
            if name in {"new", "clear"}:
                self.current_run_id = None
                self.state = "idle"
                await self._emit("started a new conversation")
                await self._set_status()
                return
        await self._submit_model_visible(raw_text)

    async def _resume_command(self, raw_args: str) -> None:
        parts = raw_args.split()
        if len(parts) > 1:
            await self._emit("Usage: /resume [run_id]")
            return
        run_id = parts[0] if parts else self.current_run_id
        if run_id is None:
            await self._emit("No active run to resume.")
            return
        await self._drive_resume(run_id)

    async def _handle_immediate_command(
        self, name: str, invocation: CommandInvocation
    ) -> None:
        if name == "help":
            catalog = await load_command_catalog(self.runtime, best_effort=True)
            await self._emit(
                "\n".join(f"/{command.name}  {command.description}" for command in catalog.commands)
            )
        elif name == "tools":
            tools = await self.runtime.tools()
            lines = []
            for item in tools:
                function = item.get("function", {})
                lines.append(f"{function.get('name')}  {function.get('description', '')}")
            await self._emit("\n".join(lines) if lines else "no tools")
        elif name == "status":
            if self.current_run_id is None:
                await self._emit("no active run")
            else:
                status = await self.runtime.status(self.current_run_id)
                await self._emit(f"{self.current_run_id}: {getattr(status, 'value', status)}")
        elif name == "usage":
            await self._emit(await self._usage_text(invocation.raw_args.strip()))
        elif name == "pending":
            if invocation.raw_args.strip() == "clear":
                await self.clear_pending()
                await self._emit("pending cleared")
            elif invocation.raw_args.strip():
                await self._emit("Usage: /pending [clear]")
            else:
                await self._emit(self.pending_text or "no pending follow-up")
        elif name == "interrupt":
            await self.interrupt()

    async def _handle_skill_builtin(self, invocation: CommandInvocation) -> None:
        parts = invocation.raw_args.split(maxsplit=1)
        if not parts:
            await self._emit("Usage: /skill <skill_name> [args]")
            return
        skill_name = parts[0]
        if not await self._has_skill(skill_name):
            await self._emit(f"Skill not found: {skill_name}")
            return
        await self._submit_model_visible(
            render_skill_command_prompt(skill_name, parts[1] if len(parts) > 1 else "")
        )

    async def _usage_text(self, raw_args: str) -> str:
        parts = raw_args.split()
        if len(parts) > 1:
            return "Usage: /usage [run_id]"
        run_id = parts[0] if parts else self.current_run_id
        if run_id is None:
            return "No active run. Use /usage <run_id>."
        try:
            events = await self.runtime.events(run_id)
        except KeyError:
            return f"Run not found: {run_id}"
        usage_events = self._usage_events(run_id, events)
        calls = 0
        input_tokens = output_tokens = total_tokens = 0
        cost_usd = 0.0
        has_input = has_output = has_total = has_cost = False
        for event in usage_events:
            if getattr(event, "type", None) != "model.completed":
                continue
            usage = getattr(event, "usage", None)
            if usage is None:
                continue
            calls += 1
            value = getattr(usage, "input_tokens", None)
            if value is not None:
                has_input = True
                input_tokens += int(value)
            value = getattr(usage, "output_tokens", None)
            if value is not None:
                has_output = True
                output_tokens += int(value)
            value = getattr(usage, "total_tokens", None)
            if value is not None:
                has_total = True
                total_tokens += int(value)
            value = getattr(usage, "cost_usd", None)
            if value is not None:
                has_cost = True
                cost_usd += float(value)
        is_active_run = run_id == self.current_run_id and self.state == "running"
        if calls == 0:
            if is_active_run:
                return f"{run_id} usage\nmodel calls: 0\nactive request unfinalized"
            return f"{run_id} usage\nmodel calls: 0"
        lines = [
            f"{run_id} usage",
            f"model calls: {calls}",
            "input tokens: " + (str(input_tokens) if has_input else "unavailable"),
            "output tokens: " + (str(output_tokens) if has_output else "unavailable"),
            "total tokens: " + (str(total_tokens) if has_total else "unavailable"),
            "cost: " + (f"${cost_usd:.6f}" if has_cost else "unavailable"),
        ]
        if is_active_run:
            lines.append("active request unfinalized")
        return "\n".join(lines)

    def _queue_pending(self, text: str) -> None:
        self._pending_parts.append(text)

    def _has_blocking_run_or_pending(self) -> bool:
        return self.state in {"running", "waiting_approval", "waiting_tool_result"} or bool(
            self.pending_text
        )

    async def _record_usage(self, event: object) -> None:
        self._live_usage_events.append(event)
        await self._set_status()

    def _usage_events(self, run_id: str, durable_events: list[object]) -> list[object]:
        seen_event_ids: set[str] = set()
        result = []
        live_events = [
            event
            for event in self._live_usage_events
            if getattr(event, "run_id", None) == run_id
        ]
        for event in [*durable_events, *live_events]:
            event_id = getattr(event, "id", None)
            if isinstance(event_id, str) and event_id:
                if event_id in seen_event_ids:
                    continue
                seen_event_ids.add(event_id)
            result.append(event)
        return result

    async def _drive_resume(self, run_id: str) -> None:
        renderer = _WorkbenchRenderer(self._emit, self._record_usage)
        self.current_run_id = run_id
        self.state = "running"
        await self._set_status()
        try:
            async with self.runtime.resume(run_id, listeners=[renderer]) as session:
                self._active_session = session
                result = await self._await_session_result(session)
        except _WorkbenchTurnForced as forced:
            self.current_run_id = forced.run_id or self.current_run_id
            self.state = "interrupted"
            await self._emit("interrupted (forced)")
            await self._discard_pending("interrupt")
            await self._set_status()
            return
        finally:
            self._active_session = None
            self._interrupt_event = None
            self._force_event = None
            self._interrupt_armed = False
            await renderer.flush()
        self.current_run_id = result.run_id
        self.state = _state_for_status(result.status)
        await self._set_status()
        if result.status == RunStatus.SUCCEEDED and self.pending_text:
            prompt = self.pending_text
            self._pending_parts = []
            await self._drive_prompt(prompt)
        elif result.status in {RunStatus.INTERRUPTED, RunStatus.CANCELLED, RunStatus.FAILED}:
            await self._discard_pending(result.status.value)

    async def _await_session_result(self, session) -> Any:
        if self._interrupt_event is None:
            self._interrupt_event = anyio.Event()
        if self._force_event is None:
            self._force_event = anyio.Event()
        interrupt_event = self._interrupt_event
        force_event = self._force_event
        forced = False
        result_holder: list[Any] = []

        try:
            async with anyio.create_task_group() as tg:
                async def await_result() -> None:
                    result_holder.append(await session.result())
                    tg.cancel_scope.cancel()

                async def force_on_second_interrupt() -> None:
                    await force_event.wait()
                    nonlocal forced
                    forced = True
                    tg.cancel_scope.cancel()

                async def force_after_deadline() -> None:
                    await interrupt_event.wait()
                    await anyio.sleep(_INTERRUPT_DEADLINE_S)
                    nonlocal forced
                    forced = True
                    tg.cancel_scope.cancel()

                tg.start_soon(await_result)
                tg.start_soon(force_on_second_interrupt)
                tg.start_soon(force_after_deadline)
        except BaseExceptionGroup as group:
            if len(group.exceptions) == 1:
                raise group.exceptions[0] from None
            raise

        if forced or not result_holder:
            raise _WorkbenchTurnForced(getattr(session, "run_id", None))
        return result_holder[0]

    async def _handle_approval_text(self, text: str) -> None:
        choice = text.strip().lower()
        if choice in {"cancel", "c"}:
            await self._cancel_current_run()
            return
        if choice not in {"approve", "yes", "y", "deny", "no", "n"}:
            await self._emit("approval required: type approve or deny")
            return
        if self.current_run_id is None:
            await self._emit("no active run")
            return
        approvals = await self.runtime.pending_approvals(self.current_run_id)
        if not approvals:
            await self._emit("no pending approval")
            return
        if choice in {"approve", "yes", "y"}:
            for approval in approvals:
                await self.runtime.approve(approval.id, actor="cli:user")
        else:
            for approval in approvals:
                await self.runtime.deny(approval.id, actor="cli:user")
        await self._drive_resume(self.current_run_id)

    async def _cancel_current_run(self) -> None:
        if self.current_run_id is None:
            await self._emit("no active run")
            return
        cancel = getattr(self.runtime, "cancel", None)
        if cancel is None:
            await self._emit("active run cannot be cancelled")
            return
        status = await cancel(self.current_run_id, "approval cancelled by user")
        self.state = _state_for_status(status)
        await self._set_status()
        await self._emit(f"{self.current_run_id}: {getattr(status, 'value', status)}")
        if status in {RunStatus.INTERRUPTED, RunStatus.CANCELLED, RunStatus.FAILED}:
            await self._discard_pending(getattr(status, "value", str(status)))

    async def _parse_command(self, text: str) -> CommandInvocation | None:
        invocation = parse_slash_invocation(
            text, builtin_command_catalog(), surface="cli.workbench"
        )
        if invocation is not None:
            return invocation
        catalog = await load_command_catalog(self.runtime)
        return parse_slash_invocation(text, catalog, surface="cli.workbench")

    async def _has_skill(self, skill_name: str) -> bool:
        skills_fn = getattr(self.runtime, "skills", None)
        if skills_fn is None:
            return False
        skills = await skills_fn()
        return any(
            getattr(getattr(skill, "metadata", skill), "name", None) == skill_name
            for skill in skills
        )

    async def _emit(self, text: str) -> None:
        if not text:
            return
        self.transcript.append(text)
        if self._on_feedback is None:
            return
        result = self._on_feedback(text)
        if hasattr(result, "__await__"):
            await result

    async def _discard_pending(self, reason: str) -> None:
        if not self.pending_text:
            return
        self._pending_parts = []
        await self._emit(f"pending follow-up discarded after {reason}")
        await self._set_status()

    async def _set_status(self) -> None:
        parts = [self.state]
        if self.current_run_id:
            parts.append(self.current_run_id)
        if self.pending_text:
            parts.append(f"pending: 1 follow-up · {len(self.pending_text)} chars")
        usage_total = _confirmed_usage_total(self.current_run_id, self._live_usage_events)
        if usage_total is not None:
            parts.append(f"usage: {usage_total} tokens")
        text = " · ".join(parts)
        if self._on_status is None:
            return
        result = self._on_status(text)
        if hasattr(result, "__await__"):
            await result


def _state_for_status(status: RunStatus | None) -> str:
    if status == RunStatus.WAITING_APPROVAL:
        return "waiting_approval"
    if status == RunStatus.WAITING_TOOL_RESULT:
        return "waiting_tool_result"
    if status == RunStatus.SUCCEEDED:
        return "settled"
    return getattr(status, "value", "settled") if status is not None else "settled"


def _confirmed_usage_total(run_id: str | None, events: list[object]) -> int | None:
    if run_id is None:
        return None
    total_tokens = 0
    found_total = False
    for event in events:
        if getattr(event, "type", None) != "model.completed":
            continue
        if getattr(event, "run_id", None) != run_id:
            continue
        usage = getattr(event, "usage", None)
        if usage is None:
            continue
        total = getattr(usage, "total_tokens", None)
        if total is None:
            continue
        found_total = True
        total_tokens += int(total)
    return total_tokens if found_total else None
