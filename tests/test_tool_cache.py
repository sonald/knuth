from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import anyio

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.invocations import (
    ToolEffect,
    ToolInvocation,
    args_hash_for,
)
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.tools import ToolResult
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_runtime import build_memory_runtime, build_sqlite_runtime
from knuth_runtime import FilesystemArtifactStore, MemoryRunLedger, RegexSecretRedactor
from knuth_runtime.cache import SQLiteToolResultCache
from knuth_runtime.rlm import RLMToolProvider
from knuth_toold import ToolBroker, ToolRegistry
from knuth_toold.cache import MemoryToolResultCache


class _RepeatedRLMQueryModel:
    model = "tool-cache-test"

    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = artifact_id

    async def stream(self, messages, tools, config, runtime=None):
        results = [
            message
            for message in messages
            if message.role == InferenceRole.TOOL_RESULT
            and message.tool_name == "rlm_query"
        ]
        if not results:
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="query-one",
                        name="rlm_query",
                        index=0,
                        arguments={
                            "artifact_id": self.artifact_id,
                            "mode": "search",
                            "query": "needle",
                        },
                    ),
                    ToolCall(
                        tool_call_id="query-two",
                        name="rlm_query",
                        index=1,
                        arguments={
                            "query": "needle",
                            "mode": "search",
                            "artifact_id": self.artifact_id,
                        },
                    ),
                ],
            )
        else:
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content="cache complete",
            )
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{config.run_id}",
            seq=1,
            run_id=config.run_id,
            message=message,
        )


class _CountingRLMProvider(RLMToolProvider):
    def __init__(self, ledger, artifact_store) -> None:
        super().__init__(ledger, artifact_store)
        self.calls = 0

    async def call_tool(self, invocation, ctx):
        self.calls += 1
        return await super().call_tool(invocation, ctx)


class ToolCacheTests(unittest.TestCase):
    def test_second_pure_rlm_query_records_a_normal_cache_hit_completion(self) -> None:
        async def scenario(root: Path):
            run_id = "run_tool_cache"
            runtime = build_memory_runtime(
                inference_client=None,
                inference_config=InferenceConfig(),
                artifact_root=root,
            )
            artifact = await runtime._services.artifact_store.put(
                run_id,
                "noise\nneedle is here\nmore noise",
                kind="rlm_context",
                ext=".txt",
            )
            await runtime._services.artifact_store.mark_committed(
                run_id,
                [artifact.id],
            )
            runtime._services.inference_client = _RepeatedRLMQueryModel(artifact.id)
            async with runtime.start("query twice", run_id=run_id) as session:
                result = await session.result()
            state = await runtime.run_state(run_id)
            events = await runtime.events(run_id, limit=100)
            return result, state, events.events

        with tempfile.TemporaryDirectory() as temp_dir:
            result, state, events = anyio.run(scenario, Path(temp_dir))

        self.assertEqual(result.status, RunStatus.SUCCEEDED)
        completed = [
            event
            for event in events
            if event.type == "tool.invocation_completed"
            and event.tool_name == "rlm_query"
        ]
        self.assertEqual(
            [event.tool_status for event in completed],
            ["success", "cache_hit"],
        )
        invocations = sorted(
            state.open_batch.invocations if state.open_batch else (),
            key=lambda item: item.index,
        )
        self.assertEqual(invocations, [])

    def test_cache_key_includes_policy_scope_and_corrupt_dependency_is_a_miss(self) -> None:
        async def scenario(root: Path):
            run_id = "run-cache-key"
            store = FilesystemArtifactStore(root, redactor=RegexSecretRedactor())
            artifact = await store.put(
                run_id,
                "needle",
                kind="rlm_context",
                ext=".txt",
            )
            await store.mark_committed(run_id, [artifact.id])
            provider = _CountingRLMProvider(MemoryRunLedger(), store)
            registry = ToolRegistry()
            registry.add_provider(provider)
            broker = ToolBroker(
                registry,
                result_cache=MemoryToolResultCache(),
            )
            binding = (await registry.snapshot(run_id)).get("rlm_query")
            args = {
                "artifact_id": artifact.id,
                "mode": "search",
                "query": "needle",
            }

            def invocation(tool_call_id: str, policy_digest: str) -> ToolInvocation:
                return ToolInvocation(
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                    batch_id="batch-1",
                    step_id="step-1",
                    tool_name="rlm_query",
                    args=args,
                    args_hash=args_hash_for(args),
                    binding_digest=binding.digest,
                    policy_digest=policy_digest,
                    effect=ToolEffect.PURE,
                )

            first = await broker.execute(
                invocation("call-one", "policy-one"),
                binding,
            )
            second = await broker.execute(
                invocation("call-two", "policy-one"),
                binding,
            )
            changed_policy = await broker.execute(
                invocation("call-three", "policy-two"),
                binding,
            )
            Path(artifact.path).write_text("tampered", encoding="utf-8")
            corrupt = await broker.execute(
                invocation("call-four", "policy-two"),
                binding,
            )
            return provider.calls, first, second, changed_policy, corrupt

        with tempfile.TemporaryDirectory() as temp_dir:
            calls, first, second, changed_policy, corrupt = anyio.run(
                scenario,
                Path(temp_dir),
            )

        self.assertEqual(calls, 3)
        self.assertIsNone(first.tool_status)
        self.assertEqual(second.tool_status, "cache_hit")
        self.assertIsNone(changed_policy.tool_status)
        self.assertNotEqual(corrupt.tool_status, "cache_hit")
        self.assertFalse(corrupt.result.ok if corrupt.result else True)

    def test_memory_cache_is_bounded_and_returns_independent_results(self) -> None:
        async def scenario():
            cache = MemoryToolResultCache(max_entries=2)
            await cache.put("key-one", ToolResult.success(content="one"))
            await cache.put("key-two", ToolResult.success(content="two"))
            first = await cache.get("key-one")
            assert first is not None
            first.content = "mutated"
            await cache.put("key-three", ToolResult.success(content="three"))
            return (
                await cache.get("key-one"),
                await cache.get("key-two"),
                await cache.get("key-three"),
            )

        first, second, third = anyio.run(scenario)
        self.assertEqual(first.content if first else None, "one")
        self.assertIsNone(second)
        self.assertEqual(third.content if third else None, "three")

    def test_sqlite_cache_survives_restart_and_corruption_becomes_a_miss(self) -> None:
        async def scenario(path: Path):
            cache = SQLiteToolResultCache(path, max_entries=4)
            await cache.put("a" * 64, ToolResult.success(content="persisted"))
            restarted = SQLiteToolResultCache(path, max_entries=4)
            restored = await restarted.get("a" * 64)
            with sqlite3.connect(path) as conn:
                conn.execute(
                    "update tool_result_cache set result_json = ? where cache_key = ?",
                    ("not-json", "a" * 64),
                )
            corrupted = await restarted.get("a" * 64)
            with sqlite3.connect(path) as conn:
                remaining = conn.execute(
                    "select count(*) from tool_result_cache where cache_key = ?",
                    ("a" * 64,),
                ).fetchone()[0]
            return restored, corrupted, remaining

        with tempfile.TemporaryDirectory() as temp_dir:
            restored, corrupted, remaining = anyio.run(
                scenario,
                Path(temp_dir, "cache.db"),
            )

        self.assertEqual(restored.content if restored else None, "persisted")
        self.assertIsNone(corrupted)
        self.assertEqual(remaining, 0)

    def test_sqlite_runtime_wires_the_persistent_cache_to_the_ledger_database(
        self,
    ) -> None:
        async def scenario(path: Path):
            first = build_sqlite_runtime(
                inference_client=None,
                inference_config=InferenceConfig(),
                db_path=path,
            )
            cache = first._services.tool_broker.result_cache
            assert cache is not None
            await cache.put("b" * 64, ToolResult.success(content="wired"))
            restarted = build_sqlite_runtime(
                inference_client=None,
                inference_config=InferenceConfig(),
                db_path=path,
            )
            restarted_cache = restarted._services.tool_broker.result_cache
            assert restarted_cache is not None
            return restarted_cache, await restarted_cache.get("b" * 64)

        with tempfile.TemporaryDirectory() as temp_dir:
            cache, result = anyio.run(
                scenario,
                Path(temp_dir, "knuth.db"),
            )

        self.assertIsInstance(cache, SQLiteToolResultCache)
        self.assertEqual(result.content if result else None, "wired")


if __name__ == "__main__":
    unittest.main()
