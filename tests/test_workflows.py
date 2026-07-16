from __future__ import annotations

import json
import time
import unittest

import anyio
from fastapi.testclient import TestClient

from knuth.core.invocations import (
    ToolCallDecision,
    ToolInvocation,
    args_hash_for,
)
from knuth.core.events import InferenceGenerationCompleted
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.types import RunStatus
from knuth_agui import create_app
from knuth_agui.live import LiveRunManager
from knuth_im.delegate import (
    ForegroundDelegateCatalog,
    ForegroundDelegateConfig,
)
from knuth_im.workflow import (
    QuickJSWorkflowSandbox,
    WorkflowConfig,
    WorkflowSandboxError,
    WorkflowSupervisor,
    WorkflowToolProvider,
)
from knuth_llmd import InferenceConfig
from knuth_runtime import (
    MemoryRunLedger,
    PolicyEngine,
    build_memory_runtime,
)
from knuth_toold import ToolBroker, ToolRegistry


class QuickJSWorkflowSandboxTests(unittest.TestCase):
    def test_pipeline_runs_agent_calls_concurrently_without_io_capabilities(
        self,
    ) -> None:
        async def scenario():
            active = 0
            peak = 0
            lock = anyio.Lock()

            async def call_agent(call_key, prompt, options):
                nonlocal active, peak
                async with lock:
                    active += 1
                    peak = max(peak, active)
                await anyio.sleep(0.05)
                async with lock:
                    active -= 1
                return {
                    "callKey": call_key,
                    "value": int(prompt.removeprefix("value:")) * 2,
                    "maxTurns": options["maxTurns"],
                }

            sandbox = QuickJSWorkflowSandbox(
                WorkflowConfig(
                    max_concurrency=3,
                    max_calls=3,
                    deadline_s=5,
                )
            )
            result = await sandbox.run(
                """
const values = await pipeline(args.values, async (value, index) => {
  const response = await agent(
    `item:${index}`,
    `value:${value}`,
    {maxTurns: 2},
  );
  return response.value;
});
return {
  values,
  capabilities: {
    process: typeof process,
    require: typeof require,
    deno: typeof Deno,
    fetch: typeof fetch,
    websocket: typeof WebSocket,
  },
};
""",
                {"values": [1, 2, 3]},
                call_agent,
            )
            return result, peak

        result, peak = anyio.run(scenario)

        self.assertEqual(result["values"], [2, 4, 6])
        self.assertEqual(peak, 3)
        self.assertEqual(
            result["capabilities"],
            {
                "process": "undefined",
                "require": "undefined",
                "deno": "undefined",
                "fetch": "undefined",
                "websocket": "undefined",
            },
        )

    def test_infinite_script_is_terminated_at_the_wall_clock_deadline(self) -> None:
        async def scenario():
            sandbox = QuickJSWorkflowSandbox(
                WorkflowConfig(deadline_s=0.5)
            )

            async def unused_agent(_call_key, _prompt, _options):
                raise AssertionError("agent must not be called")

            await sandbox.run(
                "while (true) {}",
                None,
                unused_agent,
            )

        started = time.monotonic()
        with self.assertRaisesRegex(
            WorkflowSandboxError,
            "exceeded the 0.5s deadline",
        ) as raised:
            anyio.run(scenario)
        self.assertEqual(raised.exception.code, "deadline_exceeded")
        self.assertLess(time.monotonic() - started, 4)

    def test_same_call_key_with_different_input_can_be_rejected_by_host(
        self,
    ) -> None:
        async def scenario():
            seen: dict[str, str] = {}

            async def call_agent(call_key, prompt, _options):
                existing = seen.setdefault(call_key, prompt)
                if existing != prompt:
                    raise RuntimeError("call_key_conflict")
                return {"answer": prompt}

            sandbox = QuickJSWorkflowSandbox(
                WorkflowConfig(max_concurrency=2, max_calls=2, deadline_s=5)
            )
            await sandbox.run(
                """
return await Promise.all([
  agent("same", "first"),
  agent("same", "second"),
]);
""",
                None,
                call_agent,
            )

        with self.assertRaisesRegex(WorkflowSandboxError, "call_key_conflict"):
            anyio.run(scenario)


class WorkflowToolPolicyTests(unittest.TestCase):
    def test_workflow_launch_requires_explicit_approval_even_in_auto_mode(
        self,
    ) -> None:
        async def scenario():
            provider = WorkflowToolProvider()
            registry = ToolRegistry()
            registry.add_provider(provider)
            binding = (await registry.snapshot("run-workflow")).get("workflow")
            invocation = ToolInvocation(
                tool_call_id="workflow-call",
                run_id="run-workflow",
                batch_id="batch-workflow",
                step_id="step-workflow",
                tool_name="workflow",
                args={"script": "return 1;"},
                args_hash=args_hash_for({"script": "return 1;"}),
                binding_digest=binding.digest,
            )
            proposal = await ToolBroker(
                registry,
                PolicyEngine(
                    permission_mode="auto",
                    auto_classifier=lambda *_args: _allow_auto(),
                ),
            ).propose(invocation)
            return proposal

        async def _allow_auto():
            return True, "allowed"

        proposal = anyio.run(scenario)

        self.assertEqual(
            proposal.decision,
            ToolCallDecision.REQUIRES_APPROVAL,
        )
        self.assertEqual(proposal.decision_source, "host_rule")
        self.assertIn("explicit launch approval", proposal.decision_reason)


class _WorkflowModel:
    model = "workflow-test"

    def __init__(
        self,
        *,
        script: str | None = None,
        args: object = None,
    ) -> None:
        self.agent_tools: dict[str, set[str]] = {}
        self.agent_calls = 0
        self.script = script or """
const outputs = await pipeline(args.items, async (item, index) => {
  return await agent(
    `review:${index}`,
    `child:${item}`,
    {label: item, maxTurns: 2},
  );
});
return outputs.map(output => output.answer);
"""
        self.args = {"items": ["one", "two"]} if args is None else args

    async def stream(self, messages, tools, config, runtime=None):
        latest_prompt = next(
            (
                message.content
                for message in reversed(messages)
                if message.role == InferenceRole.USER
                and isinstance(message.content, str)
            ),
            "",
        )
        tool_names = {
            item["function"]["name"]
            for item in tools
        }
        if latest_prompt.startswith("child:"):
            self.agent_calls += 1
            self.agent_tools[config.run_id] = tool_names
            yield InferenceGenerationCompleted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content=f"answer:{latest_prompt}",
                ),
            )
            return

        workflow_result = next(
            (
                message
                for message in messages
                if message.role == InferenceRole.TOOL_RESULT
                and message.tool_name == "workflow"
            ),
            None,
        )
        if workflow_result is None:
            yield InferenceGenerationCompleted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    tool_calls=[
                        ToolCall(
                            tool_call_id="workflow-call-1",
                            name="workflow",
                            arguments={
                                "name": "parallel-review",
                                "script": self.script,
                                "args": self.args,
                            },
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
                content=f"parent saw {workflow_result.content}",
            ),
        )


class WorkflowSupervisorTests(unittest.TestCase):
    def test_workflow_uses_bounded_root_runs_and_replays_completed_result(
        self,
    ) -> None:
        async def scenario():
            model = _WorkflowModel()
            config = WorkflowConfig(
                max_concurrency=2,
                max_calls=4,
                max_agent_turns=3,
                deadline_s=10,
            )
            provider = WorkflowToolProvider(config)
            catalog = ForegroundDelegateCatalog(
                ForegroundDelegateConfig(),
                passthrough_policy_cap_digests=frozenset(
                    {config.policy_cap_digest}
                ),
            )
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[provider],
                tool_names_for_run=catalog,
            )
            catalog.bind(runtime)
            provider.bind(runtime)
            parent_run_id = "run_workflow_parent"
            async with runtime.start(
                "run a workflow",
                run_id=parent_run_id,
            ) as session:
                awaiting_approval = await session.result()
            approval = (await runtime.pending_approvals(parent_run_id))[0]
            await runtime.approve(approval.id, actor="test:user")
            async with runtime.resume(parent_run_id) as session:
                waiting_for_workflow = await session.result()

            supervisor = WorkflowSupervisor(
                runtime,
                provider,
                config=config,
            )
            manager = LiveRunManager(runtime)
            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                supervisor.bind(task_group)
                first = await supervisor.resolve(
                    parent_run_id,
                    "workflow-call-1",
                    manager,
                )
                second = await supervisor.resolve(
                    parent_run_id,
                    "workflow-call-1",
                    manager,
                )
                await manager.shutdown()
                task_group.cancel_scope.cancel()

            children_before_resume = await runtime.child_runs(parent_run_id)
            async with runtime.resume(parent_run_id) as session:
                parent_result = await session.result()
            return (
                model,
                config,
                awaiting_approval,
                waiting_for_workflow,
                first,
                second,
                children_before_resume,
                parent_result,
            )

        (
            model,
            config,
            awaiting_approval,
            waiting_for_workflow,
            first,
            second,
            workflow_agents,
            parent_result,
        ) = anyio.run(scenario)

        self.assertEqual(awaiting_approval.status, RunStatus.WAITING_APPROVAL)
        self.assertEqual(
            waiting_for_workflow.status,
            RunStatus.WAITING_TOOL_RESULT,
        )
        self.assertEqual(first["status"], "resolved")
        self.assertEqual(first["outcome"], "succeeded")
        self.assertEqual(first, second)
        self.assertEqual(model.agent_calls, 2)
        self.assertEqual(len(workflow_agents), 2)
        self.assertTrue(
            all(run.status == RunStatus.SUCCEEDED for run in workflow_agents)
        )
        self.assertTrue(
            all(
                run.policy_cap_digest == config.policy_cap_digest
                for run in workflow_agents
            )
        )
        self.assertTrue(
            all(
                "workflow" not in model.agent_tools[run.id]
                for run in workflow_agents
            )
        )
        self.assertEqual(
            {run.child_key for run in workflow_agents},
            {"review:0", "review:1"},
        )
        self.assertEqual(
            {run.parent_tool_call_id for run in workflow_agents},
            {"workflow-call-1"},
        )
        self.assertEqual(parent_result.status, RunStatus.SUCCEEDED)
        self.assertIn("answer:child:one", parent_result.answer or "")
        self.assertIn("answer:child:two", parent_result.answer or "")

    def test_stop_terminates_a_cpu_bound_script_and_commits_failure(self) -> None:
        async def scenario():
            model = _WorkflowModel(script="while (true) {}")
            config = WorkflowConfig(deadline_s=30)
            provider = WorkflowToolProvider(config)
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[provider],
            )
            provider.bind(runtime)
            parent_run_id = "run_workflow_stop"
            async with runtime.start("run a workflow", run_id=parent_run_id) as session:
                await session.result()
            approval = (await runtime.pending_approvals(parent_run_id))[0]
            await runtime.approve(approval.id, actor="test:user")
            async with runtime.resume(parent_run_id) as session:
                await session.result()

            supervisor = WorkflowSupervisor(
                runtime,
                provider,
                config=config,
            )
            manager = LiveRunManager(runtime)
            resolution: dict | None = None

            async def drive():
                nonlocal resolution
                resolution = await supervisor.resolve(
                    parent_run_id,
                    "workflow-call-1",
                    manager,
                )

            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                supervisor.bind(task_group)
                task_group.start_soon(drive)
                with anyio.fail_after(2):
                    while supervisor._execution_for_parent(parent_run_id) is None:
                        await anyio.sleep(0)
                interrupted = await supervisor.interrupt(
                    parent_run_id,
                    manager,
                )
                with anyio.fail_after(3):
                    while resolution is None:
                        await anyio.sleep(0)
                await manager.shutdown()
                task_group.cancel_scope.cancel()
            state = await runtime.run_state(parent_run_id)
            invocation = state.open_batch.invocations[0]
            events = await runtime.events(parent_run_id)
            completion = next(
                event
                for event in reversed(events.events)
                if event.type == "tool.invocation_completed"
            )
            return interrupted, resolution, invocation, completion.tool_status

        interrupted, resolution, invocation, tool_status = anyio.run(scenario)

        self.assertTrue(interrupted)
        assert resolution is not None
        self.assertEqual(resolution["status"], "resolved")
        self.assertEqual(resolution["outcome"], "failed")
        self.assertEqual(invocation.status.value, "failed")
        self.assertEqual(tool_status, "workflow_interrupted")


class _PausableWorkflowModel(_WorkflowModel):
    def __init__(self) -> None:
        super().__init__(
            script="""
const first = await agent("first", "child:first", {maxTurns: 3});
const second = await agent("second", "child:second", {maxTurns: 2});
return {first: first.answer, second: second.answer};
"""
        )
        self.first_started = anyio.Event()
        self.release_first = anyio.Event()
        self.second_started = anyio.Event()

    async def stream(self, messages, tools, config, runtime=None):
        latest_prompt = next(
            (
                message.content
                for message in reversed(messages)
                if message.role == InferenceRole.USER
                and isinstance(message.content, str)
            ),
            "",
        )
        if latest_prompt == "child:first":
            tool_result = next(
                (
                    message
                    for message in messages
                    if message.role == InferenceRole.TOOL_RESULT
                    and message.tool_name == "read_file"
                ),
                None,
            )
            if tool_result is None:
                self.first_started.set()
                await self.release_first.wait()
                yield InferenceGenerationCompleted(
                    generation_id=f"generation-{config.run_id}",
                    seq=1,
                    run_id=config.run_id,
                    message=InferenceMessage(
                        role=InferenceRole.ASSISTANT,
                        tool_calls=[
                            ToolCall(
                                tool_call_id=f"read-{config.run_id}",
                                name="read_file",
                                arguments={
                                    "path": "CONTEXT.md",
                                    "limit": 1,
                                },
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
                    content="answer:first",
                ),
            )
            return
        if latest_prompt == "child:second":
            self.second_started.set()
            yield InferenceGenerationCompleted(
                generation_id=f"generation-{config.run_id}",
                seq=1,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="answer:second",
                ),
            )
            return
        async for event in super().stream(messages, tools, config, runtime):
            yield event


class WorkflowPauseTests(unittest.TestCase):
    def test_pause_stops_before_scheduling_the_next_agent_call(self) -> None:
        async def scenario():
            model = _PausableWorkflowModel()
            config = WorkflowConfig(
                max_concurrency=1,
                max_calls=2,
                max_agent_turns=3,
                deadline_s=10,
            )
            provider = WorkflowToolProvider(config)
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[provider],
            )
            provider.bind(runtime)
            parent_run_id = "run_workflow_pause"
            async with runtime.start("run a workflow", run_id=parent_run_id) as session:
                await session.result()
            approval = (await runtime.pending_approvals(parent_run_id))[0]
            await runtime.approve(approval.id, actor="test:user")
            async with runtime.resume(parent_run_id) as session:
                await session.result()

            supervisor = WorkflowSupervisor(
                runtime,
                provider,
                config=config,
            )
            manager = LiveRunManager(runtime)
            first_resolution: dict | None = None

            async def drive():
                nonlocal first_resolution
                first_resolution = await supervisor.resolve(
                    parent_run_id,
                    "workflow-call-1",
                    manager,
                )

            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                supervisor.bind(task_group)
                task_group.start_soon(drive)
                await model.first_started.wait()
                paused = await supervisor.request_pause(
                    parent_run_id,
                    manager,
                )
                model.release_first.set()
                first_run_id = supervisor._agent_run_id(
                    parent_run_id,
                    "workflow-call-1",
                    "first",
                )
                with anyio.fail_after(3):
                    while await runtime.status(first_run_id) != RunStatus.PAUSED:
                        await anyio.sleep(0)
                second_started_while_paused = model.second_started.is_set()
                resumed = await supervisor.resolve(
                    parent_run_id,
                    "workflow-call-1",
                    manager,
                )
                with anyio.fail_after(3):
                    while first_resolution is None:
                        await anyio.sleep(0)
                await manager.shutdown()
                task_group.cancel_scope.cancel()
            return (
                paused,
                second_started_while_paused,
                resumed,
                first_resolution,
            )

        (
            paused,
            second_started_while_paused,
            resumed,
            first_resolution,
        ) = anyio.run(scenario)

        self.assertTrue(paused)
        self.assertFalse(second_started_while_paused)
        self.assertEqual(resumed["outcome"], "succeeded")
        self.assertEqual(first_resolution, resumed)


class WorkflowHTTPTests(unittest.TestCase):
    def test_endpoint_uses_durable_snapshot_and_exposes_keyed_child_tree(
        self,
    ) -> None:
        async def prepare():
            model = _WorkflowModel()
            config = WorkflowConfig(
                max_concurrency=2,
                max_calls=4,
                deadline_s=10,
            )
            provider = WorkflowToolProvider(config)
            catalog = ForegroundDelegateCatalog(
                ForegroundDelegateConfig(),
                passthrough_policy_cap_digests=frozenset(
                    {config.policy_cap_digest}
                ),
            )
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_providers=[provider],
                tool_names_for_run=catalog,
            )
            provider.bind(runtime)
            catalog.bind(runtime)
            parent_run_id = "run_workflow_http"
            async with runtime.start("run a workflow", run_id=parent_run_id) as session:
                await session.result()
            approval = (await runtime.pending_approvals(parent_run_id))[0]
            await runtime.approve(approval.id, actor="test:user")
            async with runtime.resume(parent_run_id) as session:
                await session.result()
            return (
                runtime,
                WorkflowSupervisor(
                    runtime,
                    provider,
                    config=config,
                ),
                parent_run_id,
            )

        runtime, supervisor, parent_run_id = anyio.run(prepare)
        app = create_app(runtime, workflow_supervisor=supervisor)

        with TestClient(app) as client:
            response = client.post(
                "/workflow",
                json={
                    "runId": parent_run_id,
                    "toolCallId": "workflow-call-1",
                    "script": "return 'forged';",
                    "args": {"forged": True},
                    "result": "forged",
                },
            )
            threads = client.get("/threads").json()["threads"]

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "succeeded")
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["threadId"], parent_run_id)
        self.assertEqual(
            {child["childKey"] for child in threads[0]["children"]},
            {"review:0", "review:1"},
        )
        events = anyio.run(runtime.events, parent_run_id)
        completed = next(
            event
            for event in reversed(events.events)
            if event.type == "tool.invocation_completed"
        )
        observation = json.loads(completed.observation)
        self.assertIn("answer:child:one", observation["result"])
        self.assertNotEqual(observation["result"], "forged")


if __name__ == "__main__":
    unittest.main()
