from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import anyio

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.invocations import ToolInvocation, args_hash_for
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.runs import is_child_run_id
from knuth.core.skills import SkillSource
from knuth.core.tools import ToolResultStatus
from knuth.core.types import RunStatus
from knuth_agui.live import LiveRunManager
from knuth_im.delegate import (
    ForegroundDelegateCatalog,
    ForegroundDelegateConfig,
    ForegroundDelegateSupervisor,
    ForegroundDelegateToolProvider,
)
from knuth_llmd import InferenceConfig
from knuth_runtime import (
    FilesystemArtifactStore,
    MemoryRunLedger,
    RegexSecretRedactor,
    build_memory_runtime,
)
from knuth_runtime.rlm import RLMToolProvider
from knuth_toold import ToolRuntimeContext


def _invocation(name: str, args: dict, *, run_id: str = "run-rlm") -> ToolInvocation:
    return ToolInvocation(
        tool_call_id=f"call-{name}",
        run_id=run_id,
        batch_id="batch-1",
        step_id="step-1",
        tool_name=name,
        args=args,
        args_hash=args_hash_for(args),
    )


class _RLMModel:
    model = "rlm-test"

    def __init__(self) -> None:
        self.child_prompt: str | None = None

    async def stream(self, messages, tools, config, runtime=None):
        if is_child_run_id(config.run_id):
            prompt = next(
                message.content
                for message in reversed(messages)
                if message.role == InferenceRole.USER
                and isinstance(message.content, str)
                and "Analyze this bounded excerpt" in message.content
            )
            self.child_prompt = prompt
            yield self._completed(
                config.run_id,
                InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="The target fact is 42.",
                ),
            )
            return

        results = {
            message.tool_name: message
            for message in messages
            if message.role == InferenceRole.TOOL_RESULT
        }
        if "skill" not in results:
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="skill-rlm",
                        name="skill",
                        arguments={"skill_name": "rlm", "args": "find target fact"},
                    )
                ],
            )
        elif "rlm_capture" not in results:
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="capture-context",
                        name="rlm_capture",
                        arguments={},
                    )
                ],
            )
        elif "rlm_query" not in results:
            capture = json.loads(str(results["rlm_capture"].content))
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="query-context",
                        name="rlm_query",
                        arguments={
                            "artifact_id": capture["artifact_id"],
                            "mode": "search",
                            "query": "target fact",
                            "max_matches": 4,
                        },
                    )
                ],
            )
        elif "delegate" not in results:
            excerpt = str(results["rlm_query"].content)
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="delegate-excerpt",
                        name="delegate",
                        arguments={
                            "prompt": (
                                "Analyze this bounded excerpt and answer the question.\n"
                                f"{excerpt}"
                            )
                        },
                    )
                ],
            )
        else:
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content=f"RLM synthesis: {results['delegate'].content}",
            )
        yield self._completed(config.run_id, message)

    @staticmethod
    def _completed(run_id: str, message: InferenceMessage):
        return InferenceGenerationCompleted(
            generation_id=f"generation-{run_id}",
            seq=1,
            run_id=run_id,
            message=message,
        )


class RLMTests(unittest.TestCase):
    def test_builtin_rlm_skill_queries_long_context_then_delegates_excerpt(self) -> None:
        async def scenario(root: Path):
            config = ForegroundDelegateConfig(
                max_depth=1,
                max_children_per_root=2,
                max_turns=4,
            )
            catalog = ForegroundDelegateCatalog(config)
            model = _RLMModel()
            runtime = build_memory_runtime(
                inference_client=model,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                artifact_root=root,
                tool_providers=[ForegroundDelegateToolProvider()],
                tool_names_for_run=catalog,
            )
            catalog.bind(runtime)
            skills = await runtime.skills()
            prompt = "\n".join(
                [
                    "Find the target fact in this long context.",
                    *(f"noise line {index}" for index in range(800)),
                    "The target fact is 42 and it appears only here.",
                    *(f"tail line {index}" for index in range(800)),
                ]
            )
            run_id = "run_rlm_integration"
            async with runtime.start(prompt, run_id=run_id) as session:
                waiting = await session.result()
            self.assertEqual(waiting.status, RunStatus.WAITING_TOOL_RESULT)

            manager = LiveRunManager(runtime)
            supervisor = ForegroundDelegateSupervisor(runtime, config=config)
            async with anyio.create_task_group() as task_group:
                manager.bind(task_group)
                resolved = await supervisor.resolve(
                    run_id,
                    "delegate-excerpt",
                    manager,
                )
                await manager.shutdown()
                task_group.cancel_scope.cancel()
            async with runtime.resume(run_id) as session:
                final = await session.result()
            events = await runtime.events(run_id, limit=200)
            return skills, model, resolved, final, events.events

        with tempfile.TemporaryDirectory() as temp_dir:
            skills, model, resolved, final, events = anyio.run(
                scenario,
                Path(temp_dir),
            )

        rlm_skills = [
            skill
            for skill in skills
            if skill.metadata.name == "rlm"
        ]
        self.assertEqual(len(rlm_skills), 1)
        self.assertEqual(rlm_skills[0].source, SkillSource.BUILTIN)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(final.status, RunStatus.SUCCEEDED)
        self.assertIn("target fact is 42", final.answer or "")
        self.assertIsNotNone(model.child_prompt)
        assert model.child_prompt is not None
        self.assertIn("target fact", model.child_prompt)
        self.assertLess(len(model.child_prompt.encode("utf-8")), 16 * 1024)

        completed = [
            event
            for event in events
            if event.type == "tool.invocation_completed"
        ]
        capture = next(
            event for event in completed if event.tool_name == "rlm_capture"
        )
        query = next(event for event in completed if event.tool_name == "rlm_query")
        self.assertEqual(len(capture.raw_artifacts), 1)
        self.assertIn("target fact", query.observation)
        self.assertLess(len(query.observation.encode("utf-8")), 16 * 1024)

    def test_rlm_query_rejects_artifacts_not_created_by_rlm_capture(self) -> None:
        async def scenario(root: Path):
            store = FilesystemArtifactStore(root, redactor=RegexSecretRedactor())
            artifact = await store.put(
                "run-rlm",
                "ordinary tool output",
                kind="shell_stdout",
                ext=".txt",
            )
            await store.mark_committed("run-rlm", [artifact.id])
            provider = RLMToolProvider(MemoryRunLedger(), store)
            return await provider.call_tool(
                _invocation(
                    "rlm_query",
                    {
                        "artifact_id": artifact.id,
                        "mode": "slice",
                        "offset_bytes": 0,
                        "max_bytes": 100,
                    },
                ),
                ToolRuntimeContext(
                    run_id="run-rlm",
                    tool_call_id="call-query",
                ),
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            result = anyio.run(scenario, Path(temp_dir))

        self.assertEqual(result.status, ToolResultStatus.ERROR)
        self.assertEqual(result.error.code if result.error else None, "invalid_rlm_artifact")

    def test_rlm_slice_keeps_the_entire_observation_within_12_kib(self) -> None:
        async def scenario(root: Path):
            store = FilesystemArtifactStore(root, redactor=RegexSecretRedactor())
            artifact = await store.put(
                "run-rlm",
                "界" * 20000,
                kind="rlm_context",
                ext=".txt",
            )
            await store.mark_committed("run-rlm", [artifact.id])
            provider = RLMToolProvider(MemoryRunLedger(), store)
            return await provider.call_tool(
                _invocation(
                    "rlm_query",
                    {
                        "artifact_id": artifact.id,
                        "mode": "slice",
                        "offset_bytes": 0,
                        "max_bytes": 12 * 1024,
                    },
                ),
                ToolRuntimeContext(
                    run_id="run-rlm",
                    tool_call_id="call-query",
                ),
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            result = anyio.run(scenario, Path(temp_dir))

        self.assertEqual(result.status, ToolResultStatus.SUCCESS)
        self.assertLessEqual(len((result.content or "").encode("utf-8")), 12 * 1024)


if __name__ == "__main__":
    unittest.main()
