from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import anyio
from fastapi.testclient import TestClient

from knuth.core.events import InferenceAborted, InferenceGenerationCompleted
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
    ForegroundDelegateCatalog,
    ForegroundDelegateConfig,
    ForegroundDelegateSupervisor,
    ForegroundDelegateToolProvider,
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


class _InterruptibleDelegateModel(_DelegateModel):
    def __init__(self) -> None:
        super().__init__()
        self.child_started = anyio.Event()

    async def stream(self, messages, tools, config, runtime=None):
        if is_child_run_id(config.run_id):
            self.child_started.set()
            await runtime.abort_signal.wait_interrupted()
            yield InferenceAborted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                reason=runtime.abort_signal.reason,
            )
            return
        async for event in super().stream(messages, tools, config, runtime):
            yield event


class _RecursiveDelegateModel:
    model = "recursive-delegate-test"

    def __init__(self) -> None:
        self.tools_by_prompt: dict[str, set[str]] = {}

    async def stream(self, messages, tools, config, runtime=None):
        prompt = next(
            (
                message.content
                for message in reversed(messages)
                if message.role == InferenceRole.USER
                and isinstance(message.content, str)
                and message.content in {"root", "recurse once", "leaf"}
            ),
            "",
        )
        self.tools_by_prompt[prompt] = {
            item["function"]["name"]
            for item in tools
        }
        delegate_result = next(
            (
                message
                for message in messages
                if message.role == InferenceRole.TOOL_RESULT
                and message.tool_name == "delegate"
            ),
            None,
        )
        if prompt == "leaf":
            content = "leaf answer"
            tool_calls = []
        elif delegate_result is None:
            child_prompt = "recurse once" if prompt == "root" else "leaf"
            content = None
            tool_calls = [
                ToolCall(
                    tool_call_id=f"delegate-{config.run_id}",
                    name="delegate",
                    arguments={"prompt": child_prompt},
                )
            ]
        else:
            content = f"{prompt} saw {delegate_result.content}"
            tool_calls = []
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{config.run_id}",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content=content,
                tool_calls=tool_calls,
            ),
        )


class _TwoDelegateCallsModel:
    model = "two-delegate-calls"

    async def stream(self, messages, tools, config, runtime=None):
        if is_child_run_id(config.run_id):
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
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{config.run_id}",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="delegate-one",
                        name="delegate",
                        arguments={"prompt": "first child"},
                        index=0,
                    ),
                    ToolCall(
                        tool_call_id="delegate-two",
                        name="delegate",
                        arguments={"prompt": "second child"},
                        index=1,
                    ),
                ],
            ),
        )


def _delegate_runtime(model, config: ForegroundDelegateConfig):
    catalog = ForegroundDelegateCatalog(config)
    runtime = build_memory_runtime(
        inference_client=model,
        inference_config=InferenceConfig(),
        ledger=MemoryRunLedger(),
        tool_providers=[
            create_cli_tool_provider(),
            ForegroundDelegateToolProvider(),
        ],
        tool_names_for_run=catalog,
    )
    catalog.bind(runtime)
    return runtime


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

    def test_keyed_children_share_one_parent_tool_call_and_survive_refold(
        self,
    ) -> None:
        async def exercise(ledger):
            parent_run_id = "run_parent_keyed_children"
            tool_call_id = "workflow-call"
            await ledger.create_run("parent", run_id=parent_run_id)
            children = []
            for child_key in ("audit:a", "audit:b"):
                child_run_id = child_run_id_for(
                    parent_run_id,
                    tool_call_id,
                    child_key,
                )
                children.append(
                    await ledger.create_run(
                        f"inspect {child_key}",
                        run_id=child_run_id,
                        parent_run_id=parent_run_id,
                        parent_tool_call_id=tool_call_id,
                        child_key=child_key,
                    )
                )
            await ledger.refold()
            refolded = await ledger.list_child_runs(parent_run_id)
            return children, refolded

        ledgers = [MemoryRunLedger()]
        with tempfile.TemporaryDirectory() as tmp:
            ledgers.append(SQLiteRunLedger(Path(tmp) / "ledger.db"))
            for ledger in ledgers:
                with self.subTest(ledger=type(ledger).__name__):
                    created, refolded = anyio.run(exercise, ledger)
                    self.assertEqual(
                        {run.child_key for run in created},
                        {"audit:a", "audit:b"},
                    )
                    self.assertEqual(
                        {run.child_key for run in refolded},
                        {"audit:a", "audit:b"},
                    )
                    self.assertEqual(
                        {run.parent_tool_call_id for run in refolded},
                        {"workflow-call"},
                    )


class ForegroundDelegateTests(unittest.TestCase):
    def test_foreground_delegate_creates_one_child_and_requires_explicit_parent_resume(
        self,
    ) -> None:
        async def scenario():
            model = _DelegateModel()
            config = ForegroundDelegateConfig(max_depth=1, max_turns=6)
            runtime = _delegate_runtime(model, config)
            parent_run_id = "run_parent_delegate"
            async with runtime.start("delegate this", run_id=parent_run_id) as session:
                parent_result = await session.result()
            self.assertEqual(
                parent_result.status,
                RunStatus.WAITING_TOOL_RESULT,
            )

            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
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
            config = ForegroundDelegateConfig(max_depth=1)
            catalog = ForegroundDelegateCatalog(config)
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=catalog,
            )
            catalog.bind(runtime)
            async with runtime.start(
                "delegate this",
                run_id="run_parent_delegate_http",
            ) as session:
                await session.result()
            return runtime

        runtime = anyio.run(prepare)
        app = create_app(
            runtime,
            delegate_supervisor=ForegroundDelegateSupervisor(
                runtime,
                config=ForegroundDelegateConfig(max_depth=1),
            ),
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
            config = ForegroundDelegateConfig(max_depth=1)
            catalog = ForegroundDelegateCatalog(config)
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=catalog,
            )
            catalog.bind(runtime)
            parent_run_id = "run_parent_delegate_disconnect"
            async with runtime.start("delegate this", run_id=parent_run_id) as session:
                await session.result()

            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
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
            config = ForegroundDelegateConfig(max_depth=1)
            catalog = ForegroundDelegateCatalog(config)
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=ledger,
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=catalog,
            )
            catalog.bind(runtime)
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
                agent_definition_digest=config.agent_definition_digest,
                policy_cap_digest=config.policy_cap_digest(1),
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
            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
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

    def test_recursive_delegate_respects_depth_and_builds_a_run_tree(self) -> None:
        async def scenario():
            config = ForegroundDelegateConfig(
                max_depth=2,
                max_children_per_root=4,
                max_turns=5,
            )
            model = _RecursiveDelegateModel()
            runtime = _delegate_runtime(model, config)
            root_id = "run_recursive_delegate"
            async with runtime.start("root", run_id=root_id) as session:
                await session.result()

            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
            manager = LiveRunManager(runtime)
            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                resolved = await supervisor.resolve(
                    root_id,
                    f"delegate-{root_id}",
                    manager,
                )
                await manager.shutdown()
                task_group.cancel_scope.cancel()

            self.assertEqual(
                await runtime.status(root_id),
                RunStatus.WAITING_TOOL_RESULT,
            )
            async with runtime.resume(root_id) as session:
                root_result = await session.result()
            direct = await runtime.child_runs(root_id)
            nested = await runtime.child_runs(direct[0].id)
            return runtime, model, resolved, root_result, direct, nested

        runtime, model, resolved, root_result, direct, nested = anyio.run(scenario)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(root_result.status, RunStatus.SUCCEEDED)
        self.assertEqual(len(direct), 1)
        self.assertEqual(len(nested), 1)
        self.assertEqual(direct[0].parent_run_id, "run_recursive_delegate")
        self.assertEqual(nested[0].parent_run_id, direct[0].id)
        self.assertIn("delegate", model.tools_by_prompt["recurse once"])
        self.assertNotIn("delegate", model.tools_by_prompt["leaf"])
        self.assertTrue(direct[0].agent_definition_digest)
        self.assertTrue(direct[0].policy_cap_digest)
        self.assertTrue(nested[0].agent_definition_digest)
        self.assertTrue(nested[0].policy_cap_digest)

        app = create_app(runtime)
        with TestClient(app) as client:
            threads = client.get("/threads").json()["threads"]
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["threadId"], "run_recursive_delegate")
        self.assertEqual(len(threads[0]["children"]), 1)
        self.assertEqual(len(threads[0]["children"][0]["children"]), 1)

    def test_root_child_quota_blocks_a_second_child(self) -> None:
        async def scenario():
            config = ForegroundDelegateConfig(
                max_depth=1,
                max_children_per_root=1,
                max_turns=4,
            )
            runtime = _delegate_runtime(_TwoDelegateCallsModel(), config)
            root_id = "run_delegate_quota"
            async with runtime.start("root", run_id=root_id) as session:
                await session.result()
            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
            manager = LiveRunManager(runtime)
            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                await supervisor.resolve(root_id, "delegate-one", manager)
                async with runtime.resume(root_id) as session:
                    waiting = await session.result()
                self.assertEqual(waiting.status, RunStatus.WAITING_TOOL_RESULT)
                try:
                    await supervisor.resolve(root_id, "delegate-two", manager)
                except LedgerError as exc:
                    error = str(exc)
                else:
                    error = None
                finally:
                    await manager.shutdown()
                    task_group.cancel_scope.cancel()
            return error

        self.assertIn("child limit", anyio.run(scenario) or "")

    def test_stop_on_waiting_parent_routes_to_the_active_child(self) -> None:
        async def scenario():
            config = ForegroundDelegateConfig(max_depth=1)
            model = _InterruptibleDelegateModel()
            runtime = _delegate_runtime(model, config)
            root_id = "run_delegate_stop_route"
            async with runtime.start("delegate this", run_id=root_id) as session:
                await session.result()
            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
            manager = LiveRunManager(runtime)
            resolution: dict | None = None

            async def drive() -> None:
                nonlocal resolution
                resolution = await supervisor.resolve(
                    root_id,
                    "delegate-call-1",
                    manager,
                )

            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                task_group.start_soon(drive)
                await model.child_started.wait()
                interrupted = await supervisor.interrupt(root_id, manager)
                with anyio.fail_after(1):
                    while resolution is None:
                        await anyio.sleep(0)
                await manager.shutdown()
                task_group.cancel_scope.cancel()
            return runtime, interrupted, resolution

        runtime, interrupted, resolution = anyio.run(scenario)
        self.assertTrue(interrupted)
        assert resolution is not None
        self.assertEqual(resolution["status"], "resolved")
        self.assertEqual(resolution["childStatus"], "interrupted")
        self.assertEqual(resolution["outcome"], "failed")
        self.assertEqual(
            anyio.run(runtime.status, "run_delegate_stop_route"),
            RunStatus.WAITING_TOOL_RESULT,
        )


if __name__ == "__main__":
    unittest.main()
