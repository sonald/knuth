from __future__ import annotations

import unittest
import io
from types import SimpleNamespace

import anyio
from rich.console import Console
from textual.widgets import Input, RichLog, Static

from knuth.core.events import (
    ModelCompletedDraft,
    UsageInfo,
    emit_transient_runtime_event,
    store_runtime_event,
)
from knuth.core.runtime_events import (
    ModelReasoningCompletedDraft,
    ModelReasoningDeltaDraft,
)
from knuth.core.types import RunStatus
from knuth_runtime import RunResult

from knuth_cli.async_workbench import app as app_module
from knuth_cli.async_workbench.app import AsyncCLIWorkbench
from knuth_cli.async_workbench.controller import AsyncCLIWorkbenchController
from knuth_cli.interactive_commands import builtin_command_catalog


class _ControlledSession:
    def __init__(
        self,
        run_id: str,
        status: RunStatus = RunStatus.SUCCEEDED,
        usage: UsageInfo | None = None,
        event_drafts: list[object] | None = None,
    ) -> None:
        self.run_id = run_id
        self.status = status
        self.usage = usage
        self.event_drafts = list(event_drafts or [])
        self._listeners = ()
        self._event = anyio.Event()
        self.interrupts: list[str] = []

    async def __aenter__(self):
        for seq, draft in enumerate(self.event_drafts, start=1):
            if getattr(draft, "durability", None) == "transient":
                event = emit_transient_runtime_event(
                    self.run_id,
                    draft,
                    event_id=f"evt-{self.run_id}-{seq}",
                    created_at="2026-06-26T00:00:00Z",
                )
            else:
                event = store_runtime_event(
                    self.run_id,
                    seq,
                    draft,
                    event_id=f"evt-{self.run_id}-{seq}",
                    created_at="2026-06-26T00:00:00Z",
                )
            for listener in self._listeners:
                if listener.interest.matches(event):
                    await listener.handle_event(event)
        if self.usage is not None:
            event = store_runtime_event(
                self.run_id,
                len(self.event_drafts) + 1,
                ModelCompletedDraft(step_id="step-1", usage=self.usage),
                event_id=f"evt-{self.run_id}",
                created_at="2026-06-26T00:00:00Z",
            )
            for listener in self._listeners:
                if listener.interest.matches(event):
                    await listener.handle_event(event)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def result(self) -> RunResult:
        await self._event.wait()
        return RunResult(answer="ok", run_id=self.run_id, status=self.status)

    def finish(self) -> None:
        self._event.set()

    def interrupt(self, reason: str) -> bool:
        self.interrupts.append(reason)
        return True


class _WorkbenchRuntime:
    def __init__(
        self,
        statuses: list[RunStatus] | None = None,
        usages: list[UsageInfo | None] | None = None,
        event_drafts: list[object] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.sessions: list[_ControlledSession] = []
        self.statuses = list(statuses or [])
        self.usages = list(usages or [])
        self.event_drafts = list(event_drafts or [])
        self.approvals = [
            SimpleNamespace(
                id="approval-1",
                run_id="run-1",
                title="Read file",
                status="pending",
                approval_preview={"tool": "read_file"},
            )
        ]

    def start(self, prompt: str, *, listeners=(), images=()):
        self.calls.append(("start", prompt, None))
        status = self.statuses.pop(0) if self.statuses else RunStatus.SUCCEEDED
        usage = self.usages.pop(0) if self.usages else None
        event_drafts = self.event_drafts
        self.event_drafts = []
        session = _ControlledSession("run-1", status, usage, event_drafts)
        session._listeners = tuple(listeners)
        self.sessions.append(session)
        return session

    def continue_run(self, run_id: str, prompt: str, *, listeners=()):
        self.calls.append(("continue_run", prompt, run_id))
        status = self.statuses.pop(0) if self.statuses else RunStatus.SUCCEEDED
        usage = self.usages.pop(0) if self.usages else None
        event_drafts = self.event_drafts
        self.event_drafts = []
        session = _ControlledSession(run_id, status, usage, event_drafts)
        session._listeners = tuple(listeners)
        self.sessions.append(session)
        return session

    def resume(self, run_id: str, *, listeners=()):
        self.calls.append(("resume", "", run_id))
        status = self.statuses.pop(0) if self.statuses else RunStatus.SUCCEEDED
        usage = self.usages.pop(0) if self.usages else None
        event_drafts = self.event_drafts
        self.event_drafts = []
        session = _ControlledSession(run_id, status, usage, event_drafts)
        session._listeners = tuple(listeners)
        self.sessions.append(session)
        return session

    async def events(self, run_id: str):
        return []

    async def status(self, run_id: str):
        return RunStatus.SUCCEEDED

    async def tools(self):
        return []

    async def skills(self):
        return []

    async def pending_approvals(self, run_id: str | None = None):
        return list(self.approvals)

    async def approve(self, approval_id: str, *, actor=None):
        self.calls.append(("approve", approval_id, None))
        self.approvals = [
            approval for approval in self.approvals if approval.id != approval_id
        ]
        return SimpleNamespace(id=approval_id, run_id="run-1")

    async def deny(self, approval_id: str, *, actor=None):
        self.calls.append(("deny", approval_id, None))
        self.approvals = [
            approval for approval in self.approvals if approval.id != approval_id
        ]
        return SimpleNamespace(id=approval_id, run_id="run-1")

    async def cancel(self, run_id: str, reason: str):
        self.calls.append(("cancel", reason, run_id))
        self.approvals = []
        return RunStatus.CANCELLED


class _SkillWorkbenchRuntime(_WorkbenchRuntime):
    async def skills(self):
        return [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="example-skill",
                    description="Use when examples are needed.",
                )
            )
        ]


async def _wait_until(predicate) -> None:
    for _ in range(100):
        if predicate():
            return
        await anyio.sleep(0)
    raise AssertionError("condition was not reached")


class AsyncCLIWorkbenchControllerTests(unittest.TestCase):
    def test_running_input_waits_as_pending_follow_up(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                calls_while_running = list(runtime.calls)
                pending = controller.pending_text
                runtime.sessions[0].finish()
                await _wait_until(lambda: len(runtime.sessions) >= 2)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return calls_while_running, pending, runtime.calls

        calls_while_running, pending, calls = anyio.run(scenario)

        self.assertEqual(calls_while_running, [("start", "first", None)])
        self.assertEqual(pending, "second")
        self.assertEqual(
            calls,
            [("start", "first", None), ("continue_run", "second", "run-1")],
        )

    def test_multiple_running_inputs_merge_pending_with_blank_lines(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                await controller.submit_text("third")
                pending = controller.pending_text
                runtime.sessions[0].finish()
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return pending, runtime.calls

        pending, calls = anyio.run(scenario)

        self.assertEqual(pending, "second\n\nthird")
        self.assertEqual(calls[1], ("continue_run", "second\n\nthird", "run-1"))

    def test_pending_command_shows_and_clears_follow_up(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                await controller.submit_text("/pending")
                await controller.submit_text("/pending clear")
                pending_after_clear = controller.pending_text
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return messages, pending_after_clear, runtime.calls

        messages, pending_after_clear, calls = anyio.run(scenario)

        self.assertIn("second", messages)
        self.assertIn("pending cleared", messages)
        self.assertEqual(pending_after_clear, "")
        self.assertEqual(calls, [("start", "first", None)])

    def test_interrupt_command_stops_active_session(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/interrupt")
                interrupts = list(runtime.sessions[0].interrupts)
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return interrupts

        self.assertEqual(anyio.run(scenario), ["user_stop"])

    def test_second_interrupt_force_stops_active_session(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/interrupt")
                await controller.submit_text("/interrupt")
                while controller.state == "running":
                    await anyio.sleep(0)
                tg.cancel_scope.cancel()
            return controller.state, messages, runtime.sessions[0].interrupts

        state, messages, interrupts = anyio.run(scenario)

        self.assertEqual(state, "interrupted")
        self.assertEqual(interrupts, ["user_stop"])
        self.assertIn("interrupt forced", messages)
        self.assertIn("interrupted (forced)", messages)

    def test_early_interrupt_arms_deadline_event(self) -> None:
        async def scenario() -> bool:
            controller = AsyncCLIWorkbenchController(_WorkbenchRuntime())
            controller._active_session = _ControlledSession("run-1")
            await controller.interrupt()
            assert controller._interrupt_event is not None
            return controller._interrupt_event.is_set()

        self.assertTrue(anyio.run(scenario))

    def test_builtin_catalog_includes_pending_and_interrupt(self) -> None:
        names = {command.name for command in builtin_command_catalog().commands}

        self.assertIn("pending", names)
        self.assertIn("interrupt", names)

    def test_waiting_approval_keeps_pending_follow_up_unsent(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.WAITING_APPROVAL])
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                await _wait_until(lambda: controller.state != "running")
                tg.cancel_scope.cancel()
            return controller.state, controller.pending_text, runtime.calls

        state, pending, calls = anyio.run(scenario)

        self.assertEqual(state, "waiting_approval")
        self.assertEqual(pending, "second")
        self.assertEqual(calls, [("start", "first", None)])

    def test_waiting_tool_result_keeps_pending_follow_up_unsent(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.WAITING_TOOL_RESULT])
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                await _wait_until(lambda: controller.state != "running")
                tg.cancel_scope.cancel()
            return controller.state, controller.pending_text, runtime.calls

        state, pending, calls = anyio.run(scenario)

        self.assertEqual(state, "waiting_tool_result")
        self.assertEqual(pending, "second")
        self.assertEqual(calls, [("start", "first", None)])

    def test_unknown_slash_queues_as_plain_pending_text(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/not-a-command explain")
                pending = controller.pending_text
                runtime.sessions[0].finish()
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return pending, runtime.calls

        pending, calls = anyio.run(scenario)

        self.assertEqual(pending, "/not-a-command explain")
        self.assertEqual(calls[1], ("continue_run", "/not-a-command explain", "run-1"))

    def test_skill_command_queues_compiled_prompt_while_running(self) -> None:
        async def scenario():
            runtime = _SkillWorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/skill:example-skill with care")
                pending = controller.pending_text
                runtime.sessions[0].finish()
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return pending, runtime.calls

        pending, calls = anyio.run(scenario)

        self.assertIn("Use the `example-skill` skill", pending)
        self.assertIn("with care", pending)
        self.assertIn("Use the `example-skill` skill", calls[1][1])

    def test_resume_command_resumes_named_run_when_idle(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "/resume run-2")
                while not runtime.sessions:
                    await anyio.sleep(0)
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return controller.current_run_id, runtime.calls

        run_id, calls = anyio.run(scenario)

        self.assertEqual(run_id, "run-2")
        self.assertEqual(calls, [("resume", "", "run-2")])

    def test_session_switch_commands_wait_while_active_or_pending(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/new")
                await controller.submit_text("/clear")
                await controller.submit_text("/resume run-2")
                await controller.submit_text("/exit")
                active_messages = list(messages)
                runtime.sessions[0].finish()
                while controller.state == "running":
                    await anyio.sleep(0)
                tg.start_soon(controller.submit_text, "pending")
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                await controller.submit_text("/exit")
                pending_messages = list(messages)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return active_messages, pending_messages, controller.exit_requested

        active_messages, pending_messages, exit_requested = anyio.run(scenario)

        self.assertEqual(len([msg for msg in active_messages if "waits" in msg]), 4)
        self.assertTrue(any("/exit waits" in msg for msg in pending_messages))
        self.assertFalse(exit_requested)

    def test_session_switch_commands_wait_in_waiting_states(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.WAITING_APPROVAL])
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                runtime.sessions[0].finish()
                while controller.state != "waiting_approval":
                    await anyio.sleep(0)
                await controller.submit_text("/new")
                await controller.submit_text("/exit")
                tg.cancel_scope.cancel()
            return messages, controller.exit_requested, runtime.calls

        messages, exit_requested, calls = anyio.run(scenario)

        self.assertEqual(len([msg for msg in messages if "waits" in msg]), 2)
        self.assertFalse(exit_requested)
        self.assertEqual(calls, [("start", "first", None)])

    def test_approval_action_resolves_then_resumes_before_pending_sends(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(
                statuses=[RunStatus.WAITING_APPROVAL, RunStatus.SUCCEEDED]
            )
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                while controller.state != "waiting_approval":
                    await anyio.sleep(0)
                tg.start_soon(controller.submit_text, "approve")
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                calls_before_resume_finishes = list(runtime.calls)
                runtime.sessions[1].finish()
                while len(runtime.sessions) < 3:
                    await anyio.sleep(0)
                runtime.sessions[2].finish()
                tg.cancel_scope.cancel()
            return calls_before_resume_finishes, runtime.calls

        calls_before_resume_finishes, calls = anyio.run(scenario)

        self.assertEqual(
            calls_before_resume_finishes,
            [
                ("start", "first", None),
                ("approve", "approval-1", None),
                ("resume", "", "run-1"),
            ],
        )
        self.assertEqual(calls[-1], ("continue_run", "second", "run-1"))

    def test_approval_action_resolves_all_pending_approvals_before_resume(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(
                statuses=[RunStatus.WAITING_APPROVAL, RunStatus.SUCCEEDED]
            )
            runtime.approvals.append(
                SimpleNamespace(
                    id="approval-2",
                    run_id="run-1",
                    title="Write file",
                    status="pending",
                    approval_preview={"tool": "write_file"},
                )
            )
            controller = AsyncCLIWorkbenchController(runtime)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                runtime.sessions[0].finish()
                while controller.state != "waiting_approval":
                    await anyio.sleep(0)
                tg.start_soon(controller.submit_text, "approve")
                while len(runtime.sessions) < 2:
                    await anyio.sleep(0)
                calls_before_resume_finishes = list(runtime.calls)
                runtime.sessions[1].finish()
                tg.cancel_scope.cancel()
            return calls_before_resume_finishes

        calls = anyio.run(scenario)

        self.assertEqual(
            calls,
            [
                ("start", "first", None),
                ("approve", "approval-1", None),
                ("approve", "approval-2", None),
                ("resume", "", "run-1"),
            ],
        )

    def test_usage_command_includes_live_completed_usage_and_cost(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(
                usages=[
                    UsageInfo(
                        input_tokens=10,
                        output_tokens=5,
                        total_tokens=15,
                        cost_usd=0.001,
                    )
                ]
            )
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("/usage")
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return messages

        messages = anyio.run(scenario)

        usage = "\n".join(messages)
        self.assertIn("input tokens: 10", usage)
        self.assertIn("output tokens: 5", usage)
        self.assertIn("total tokens: 15", usage)
        self.assertIn("cost: $0.001000", usage)
        self.assertIn("active request unfinalized", usage)

    def test_usage_command_filters_live_usage_by_requested_run_id(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(
                usages=[
                    UsageInfo(
                        input_tokens=10,
                        output_tokens=5,
                        total_tokens=15,
                        cost_usd=0.001,
                    )
                ]
            )
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                runtime.sessions[0].finish()
                while controller.state == "running":
                    await anyio.sleep(0)
                await controller.submit_text("/usage run-2")
                tg.cancel_scope.cancel()
            return messages

        messages = anyio.run(scenario)

        usage = "\n".join(messages)
        self.assertIn("run-2 usage", usage)
        self.assertIn("model calls: 0", usage)
        self.assertNotIn("total tokens: 15", usage)
        self.assertNotIn("active request unfinalized", usage)

    def test_usage_command_does_not_mark_other_run_unfinalized_while_active(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime()
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await _wait_until(lambda: controller.state == "running")
                await controller.submit_text("/usage old-run")
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return messages

        usage = "\n".join(anyio.run(scenario))

        self.assertIn("old-run usage", usage)
        self.assertIn("model calls: 0", usage)
        self.assertNotIn("active request unfinalized", usage)

    def test_status_bar_includes_confirmed_usage_from_live_model_completion(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(
                usages=[
                    UsageInfo(
                        input_tokens=10,
                        output_tokens=5,
                        total_tokens=15,
                        cost_usd=0.001,
                    )
                ]
            )
            statuses: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_status=statuses.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                runtime.sessions[0].finish()
                await _wait_until(lambda: controller.state != "running")
                tg.cancel_scope.cancel()
            return statuses

        statuses = anyio.run(scenario)

        self.assertTrue(any("usage: 15 tokens" in status for status in statuses))

    def test_reasoning_summary_is_rendered_before_answer(self) -> None:
        async def scenario():
            messages: list[str] = []
            runtime = _WorkbenchRuntime(
                event_drafts=[
                    ModelReasoningDeltaDraft(delta="inspect context"),
                    ModelReasoningCompletedDraft(),
                ]
            )
            controller = AsyncCLIWorkbenchController(
                runtime, on_feedback=messages.append
            )
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                runtime.sessions[0].finish()
                tg.cancel_scope.cancel()
            return messages

        messages = anyio.run(scenario)

        self.assertEqual(messages, ["reasoning: inspect context"])

    def test_approval_cancel_cancels_run_without_sending_pending(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.WAITING_APPROVAL])
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                while controller.state != "waiting_approval":
                    await anyio.sleep(0)
                await controller.submit_text("cancel")
                tg.cancel_scope.cancel()
            return controller.state, controller.pending_text, runtime.calls, messages

        state, pending, calls, messages = anyio.run(scenario)

        self.assertEqual(state, "cancelled")
        self.assertEqual(pending, "")
        self.assertEqual(
            calls,
            [
                ("start", "first", None),
                ("cancel", "approval cancelled by user", "run-1"),
            ],
        )
        self.assertTrue(any("run-1: cancelled" in message for message in messages))
        self.assertTrue(any("pending follow-up discarded" in message for message in messages))

    def test_new_input_after_cancel_starts_after_pending_is_discarded(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.WAITING_APPROVAL])
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                while controller.state != "waiting_approval":
                    await anyio.sleep(0)
                await controller.submit_text("cancel")
                tg.start_soon(controller.submit_text, "third")
                await _wait_until(lambda: len(runtime.sessions) == 2)
                runtime.sessions[1].finish()
                await _wait_until(lambda: controller.state == "settled")
                tg.cancel_scope.cancel()
            return messages, runtime.calls

        messages, calls = anyio.run(scenario)

        self.assertEqual(
            calls,
            [
                ("start", "first", None),
                ("cancel", "approval cancelled by user", "run-1"),
                ("continue_run", "third", "run-1"),
            ],
        )

    def test_pending_after_interrupt_is_discarded(self) -> None:
        async def scenario():
            runtime = _WorkbenchRuntime(statuses=[RunStatus.INTERRUPTED])
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async with anyio.create_task_group() as tg:
                tg.start_soon(controller.submit_text, "first")
                await anyio.sleep(0)
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                await _wait_until(lambda: controller.state == "interrupted")
                tg.cancel_scope.cancel()
            return controller.pending_text, messages

        pending, messages = anyio.run(scenario)

        self.assertEqual(pending, "")
        self.assertTrue(any("pending follow-up discarded" in message for message in messages))


class AsyncCLIWorkbenchAppTests(unittest.TestCase):
    def test_app_mounts_chat_input_and_status(self) -> None:
        async def scenario() -> None:
            app = AsyncCLIWorkbench(AsyncCLIWorkbenchController(_WorkbenchRuntime()))
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                self.assertIsInstance(app.query_one("#chat-stream"), RichLog)
                self.assertIsInstance(app.query_one("#input-bar"), Input)
                self.assertIsInstance(app.query_one("#status-bar"), Static)

        anyio.run(scenario)

    def test_ctrl_c_clears_draft_before_interrupting_run(self) -> None:
        async def scenario() -> tuple[str, list[str]]:
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(
                _WorkbenchRuntime(), on_feedback=messages.append
            )
            app = AsyncCLIWorkbench(controller)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                input_bar = app.query_one("#input-bar", Input)
                input_bar.value = "draft"
                await app.action_interrupt()
                return input_bar.value, messages

        draft, messages = anyio.run(scenario)

        self.assertEqual(draft, "")
        self.assertEqual(messages, [])

    def test_ctrl_q_uses_guarded_quit_path(self) -> None:
        async def scenario() -> tuple[bool, list[str]]:
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(
                _WorkbenchRuntime(), on_feedback=messages.append
            )
            app = AsyncCLIWorkbench(controller)
            controller.set_callbacks(on_feedback=messages.append)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                async with anyio.create_task_group() as tg:
                    tg.start_soon(controller.submit_text, "first")
                    await anyio.sleep(0)
                    await _wait_until(lambda: controller.state == "running")
                    await app.action_quit()
                    controller._active_session.finish()
                    tg.cancel_scope.cancel()
                return controller.exit_requested, messages

        exit_requested, messages = anyio.run(scenario)

        self.assertFalse(exit_requested)
        self.assertTrue(any("/quit waits" in message for message in messages))

    def test_submit_error_reports_and_resets_running_state(self) -> None:
        class ErrorSession:
            run_id = "run-error"

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def result(self):
                raise RuntimeError("boom")

        class Runtime(_WorkbenchRuntime):
            def start(self, prompt: str, *, listeners=(), images=()):
                return ErrorSession()

        async def scenario() -> tuple[str, list[str]]:
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(Runtime())
            app = AsyncCLIWorkbench(controller)
            controller.set_callbacks(on_feedback=messages.append)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                await app._submit("first")
                return controller.state, messages

        state, messages = anyio.run(scenario)

        self.assertEqual(state, "settled")
        self.assertIn("Run failed: RuntimeError: boom", messages)

    def test_submit_error_discards_pending_follow_up(self) -> None:
        class ErrorSession(_ControlledSession):
            async def result(self):
                await self._event.wait()
                raise RuntimeError("boom")

        class Runtime(_WorkbenchRuntime):
            def start(self, prompt: str, *, listeners=(), images=()):
                session = ErrorSession("run-error")
                self.sessions.append(session)
                return session

        async def scenario() -> tuple[str, list[str]]:
            runtime = Runtime()
            messages: list[str] = []
            controller = AsyncCLIWorkbenchController(runtime, on_feedback=messages.append)
            async def submit_like_app(text: str) -> None:
                try:
                    await controller.submit_text(text)
                except Exception as exc:
                    await controller.handle_error(exc)

            async with anyio.create_task_group() as tg:
                tg.start_soon(submit_like_app, "first")
                await _wait_until(lambda: controller.state == "running")
                await controller.submit_text("second")
                runtime.sessions[0].finish()
                await _wait_until(lambda: any("Run failed" in msg for msg in messages))
                tg.cancel_scope.cancel()
            return controller.pending_text, messages

        pending, messages = anyio.run(scenario)

        self.assertEqual(pending, "")
        self.assertTrue(any("pending follow-up discarded" in message for message in messages))

    def test_run_async_workbench_does_not_replay_transcript_after_exit(self) -> None:
        class FakeApp:
            def __init__(self, controller):
                self.controller = controller

            async def run_async(self):
                await self.controller._emit("already shown")

        async def scenario() -> str:
            output = io.StringIO()
            old_app = app_module.AsyncCLIWorkbench
            app_module.AsyncCLIWorkbench = FakeApp
            try:
                await app_module.run_async_workbench(
                    _WorkbenchRuntime(), Console(file=output)
                )
            finally:
                app_module.AsyncCLIWorkbench = old_app
            return output.getvalue()

        self.assertEqual(anyio.run(scenario), "")


if __name__ == "__main__":
    unittest.main()
