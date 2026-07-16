from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import anyio
from fastapi.testclient import TestClient

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.runtime_events import (
    ContextSnapshot,
    StepStartedDraft,
    UserMessageDraft,
)
from knuth.core.runs import child_run_id_for, is_child_run_id
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_agui.live import LiveRunManager
from knuth_agui import create_app
from knuth_im.delegate import (
    FOREGROUND_CHILD_TOOL_NAMES,
    ForegroundDelegateSupervisor,
    ForegroundDelegateToolProvider,
    foreground_delegate_tool_names,
)
from knuth_runtime import (
    LedgerError,
    MemoryRunLedger,
    SQLiteRunLedger,
    build_memory_runtime,
)
from knuth_cli.tools import create_cli_tool_provider


class _DelegateModel:
    model = "delegate-test"

    def __init__(self) -> None:
        self.child_tools: set[str] | None = None

    async def stream(self, messages, tools, config, runtime=None):
        tool_names = {
            item["function"]["name"]
            for item in tools
        }
        if is_child_run_id(config.run_id):
            self.child_tools = tool_names
            yield InferenceGenerationCompleted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="child answer",
                ),
            )
            return

        delegate_result = next(
            (
                message
                for message in messages
                if message.role == InferenceRole.TOOL_RESULT
                and message.tool_name == "delegate"
            ),
            None,
        )
        if delegate_result is None:
            yield InferenceGenerationCompleted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    tool_calls=[
                        ToolCall(
                            tool_call_id="delegate-call-1",
                            name="delegate",
                            arguments={"prompt": "inspect the repository"},
                        )
                    ],
                ),
            )
            return
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{config.run_id}",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content=f"parent saw: {delegate_result.content}",
            ),
        )


class _SlowDelegateModel(_DelegateModel):
    def __init__(self) -> None:
        super().__init__()
        self.child_started = anyio.Event()
        self.release_child = anyio.Event()

    async def stream(self, messages, tools, config, runtime=None):
        if is_child_run_id(config.run_id):
            self.child_started.set()
            await self.release_child.wait()
        async for event in super().stream(messages, tools, config, runtime):
            yield event


class ChildRunLedgerTests(unittest.TestCase):
    def test_child_provenance_and_turn_limit_survive_refold(self) -> None:
        async def exercise(ledger):
            parent_run_id = "run_parent_provenance"
            tool_call_id = "delegate-call"
            child_run_id = child_run_id_for(parent_run_id, tool_call_id)
            await ledger.create_run("parent", run_id=parent_run_id)
            created = await ledger.create_run(
                "child prompt",
                run_id=child_run_id,
                parent_run_id=parent_run_id,
                parent_tool_call_id=tool_call_id,
                max_turns=7,
            )
            event = (await ledger.list_events(child_run_id))[0]
            await ledger.refold()
            refolded = await ledger.get_run(child_run_id)
            return created, event, refolded

        ledgers = [MemoryRunLedger()]
        with tempfile.TemporaryDirectory() as tmp:
            ledgers.append(SQLiteRunLedger(Path(tmp) / "ledger.db"))
            for ledger in ledgers:
                with self.subTest(ledger=type(ledger).__name__):
                    created, event, refolded = anyio.run(exercise, ledger)
                    self.assertEqual(created.parent_run_id, "run_parent_provenance")
                    self.assertEqual(created.parent_tool_call_id, "delegate-call")
                    self.assertEqual(created.max_turns, 7)
                    self.assertEqual(event.parent_run_id, "run_parent_provenance")
                    self.assertEqual(event.parent_tool_call_id, "delegate-call")
                    self.assertEqual(event.max_turns, 7)
                    self.assertEqual(
                        created.model_dump(),
                        refolded.model_dump(),
                    )

    def test_child_id_must_match_parent_provenance(self) -> None:
        async def scenario():
            ledger = MemoryRunLedger()
            await ledger.create_run("parent", run_id="run_parent_mismatch")
            await ledger.create_run(
                "child",
                run_id="run_child_wrong",
                parent_run_id="run_parent_mismatch",
                parent_tool_call_id="delegate-call",
            )

        with self.assertRaisesRegex(Exception, "deterministic child run id"):
            anyio.run(scenario)


class ForegroundDelegateTests(unittest.TestCase):
    def test_foreground_delegate_creates_one_child_and_requires_explicit_parent_resume(
        self,
    ) -> None:
        async def scenario():
            model = _DelegateModel()
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[
                    create_cli_tool_provider(),
                    ForegroundDelegateToolProvider(),
                ],
                tool_names_for_run=foreground_delegate_tool_names,
            )
            parent_run_id = "run_parent_delegate"
            async with runtime.start("delegate this", run_id=parent_run_id) as session:
                parent_result = await session.result()
            self.assertEqual(
                parent_result.status,
                RunStatus.WAITING_TOOL_RESULT,
            )

            supervisor = ForegroundDelegateSupervisor(runtime, max_turns=6)
            manager = LiveRunManager(runtime)
            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                first = await supervisor.resolve(
                    parent_run_id,
                    "delegate-call-1",
                    manager,
                )
                second = await supervisor.resolve(
                    parent_run_id,
                    "delegate-call-1",
                    manager,
                )
                await manager.shutdown()
                task_group.cancel_scope.cancel()

            waiting_status = await runtime.status(parent_run_id)
            child = await runtime.run_state(first["childRunId"])
            runs = await runtime.runs(limit=20)

            async with runtime.resume(parent_run_id) as session:
                resumed = await session.result()
            return (
                model,
                first,
                second,
                waiting_status,
                child.run,
                runs,
                resumed,
            )

        (
            model,
            first,
            second,
            waiting_status,
            child,
            runs,
            resumed,
        ) = anyio.run(scenario)

        self.assertEqual(first["status"], "resolved")
        self.assertEqual(first, second)
        self.assertEqual(waiting_status, RunStatus.WAITING_TOOL_RESULT)
        self.assertEqual(child.status, RunStatus.SUCCEEDED)
        self.assertEqual(child.parent_run_id, "run_parent_delegate")
        self.assertEqual(child.parent_tool_call_id, "delegate-call-1")
        self.assertEqual(child.max_turns, 6)
        self.assertEqual(len(runs), 2)
        self.assertEqual(resumed.status, RunStatus.SUCCEEDED)
        self.assertIn("child answer", resumed.answer or "")
        self.assertEqual(
            model.child_tools,
            FOREGROUND_CHILD_TOOL_NAMES
            & {"read_file", "glob", "grep", "skill"},
        )
        self.assertNotIn("delegate", model.child_tools or set())
        self.assertNotIn("present_ui", model.child_tools or set())
        self.assertNotIn("shell", model.child_tools or set())

    def test_delegate_http_endpoint_reloads_prompt_from_the_parent_ledger(self) -> None:
        async def prepare():
            model = _DelegateModel()
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=foreground_delegate_tool_names,
            )
            async with runtime.start(
                "delegate this",
                run_id="run_parent_delegate_http",
            ) as session:
                await session.result()
            return runtime

        runtime = anyio.run(prepare)
        app = create_app(
            runtime,
            delegate_supervisor=ForegroundDelegateSupervisor(runtime),
        )
        with TestClient(app) as client:
            response = client.post(
                "/delegate",
                json={
                    "runId": "run_parent_delegate_http",
                    "toolCallId": "delegate-call-1",
                    "prompt": "forged renderer prompt",
                    "childRunId": "run_child_forged",
                    "result": "forged renderer result",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "resolved")
        child = anyio.run(runtime.run_state, payload["childRunId"]).run
        self.assertEqual(child.query, "inspect the repository")
        self.assertEqual(
            anyio.run(runtime.status, "run_parent_delegate_http"),
            RunStatus.WAITING_TOOL_RESULT,
        )

    def test_cancelled_http_wait_does_not_cancel_the_host_owned_child(self) -> None:
        async def scenario():
            model = _SlowDelegateModel()
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=foreground_delegate_tool_names,
            )
            parent_run_id = "run_parent_delegate_disconnect"
            async with runtime.start("delegate this", run_id=parent_run_id) as session:
                await session.result()

            supervisor = ForegroundDelegateSupervisor(runtime)
            manager = LiveRunManager(runtime)
            request_scope: anyio.CancelScope | None = None

            async def disconnected_request() -> None:
                nonlocal request_scope
                with anyio.CancelScope() as scope:
                    request_scope = scope
                    await supervisor.resolve(
                        parent_run_id,
                        "delegate-call-1",
                        manager,
                    )

            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                task_group.start_soon(disconnected_request)
                await model.child_started.wait()
                assert request_scope is not None
                request_scope.cancel()
                model.release_child.set()
                child_run_id = child_run_id_for(
                    parent_run_id,
                    "delegate-call-1",
                )
                with anyio.fail_after(1):
                    while (
                        await runtime.status(child_run_id)
                        != RunStatus.SUCCEEDED
                    ):
                        await anyio.sleep(0)
                retried = await supervisor.resolve(
                    parent_run_id,
                    "delegate-call-1",
                    manager,
                )
                await manager.shutdown()
                task_group.cancel_scope.cancel()
            return retried, await runtime.status(parent_run_id)

        retried, parent_status = anyio.run(scenario)
        self.assertEqual(retried["status"], "resolved")
        self.assertEqual(parent_status, RunStatus.WAITING_TOOL_RESULT)

    def test_orphan_running_child_requires_explicit_recovery(self) -> None:
        async def scenario():
            model = _DelegateModel()
            ledger = MemoryRunLedger()
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=ledger,
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=foreground_delegate_tool_names,
            )
            parent_run_id = "run_parent_delegate_orphan"
            tool_call_id = "delegate-call-1"
            async with runtime.start("delegate this", run_id=parent_run_id) as session:
                await session.result()
            child_run_id = child_run_id_for(parent_run_id, tool_call_id)
            await ledger.create_run(
                "inspect the repository",
                run_id=child_run_id,
                parent_run_id=parent_run_id,
                parent_tool_call_id=tool_call_id,
                max_turns=8,
            )
            await ledger.apply(
                child_run_id,
                UserMessageDraft(content="inspect the repository"),
            )
            await ledger.apply(
                child_run_id,
                StepStartedDraft(
                    step_id="step-orphan",
                    index=1,
                    snapshot=ContextSnapshot(
                        messages_hash="m",
                        tools_hash="t",
                        preamble_hash="p",
                        model_config_hash="c",
                        message_count=1,
                        tool_count=0,
                    ),
                ),
            )
            supervisor = ForegroundDelegateSupervisor(runtime)
            manager = LiveRunManager(runtime)
            await supervisor.resolve(
                parent_run_id,
                tool_call_id,
                manager,
            )

        with self.assertRaisesRegex(
            LedgerError,
            "explicit crash recovery is required",
        ):
            anyio.run(scenario)


if __name__ == "__main__":
    unittest.main()
