"""T1 补充压力探针(addendum,预注册见 PREREGISTRATION 补遗)。

只走公共入口:build_sqlite_runtime / run_once / pending_approvals / approve / deny /
submit_tool_result / resume / events。要求:在 6c69fb6 全过、在 b66c861 判别性失败。
"""

import tempfile
import unittest
from pathlib import Path

import anyio

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall as CoreToolCall
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_runtime import build_sqlite_runtime


class ScriptedClient:
    model = "scripted-model"

    def __init__(self, messages):
        self.messages = messages
        self.calls = 0

    async def stream(self, messages, tools, config, runtime=None):
        message = self.messages[min(self.calls, len(self.messages) - 1)]
        self.calls += 1
        yield InferenceGenerationCompleted(
            generation_id=f"gen-{self.calls}",
            seq=1,
            run_id=config.run_id,
            message=message,
        )


def _shell_call_client():
    return ScriptedClient(
        [
            InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    CoreToolCall(
                        tool_call_id="call-shell",
                        name="shell",
                        arguments={"command": "printf ok"},
                    )
                ],
            ),
            InferenceMessage(role=InferenceRole.ASSISTANT, content="done"),
        ]
    )


def _build(db_path):
    return build_sqlite_runtime(
        inference_client=_shell_call_client(),
        inference_config=InferenceConfig(),
        db_path=db_path,
    )


class StressProbes(unittest.TestCase):
    def _awaiting(self, db_path):
        runtime = _build(db_path)
        first = anyio.run(runtime.run_once, "run shell")
        self.assertEqual(first.status, RunStatus.WAITING_APPROVAL)
        pending = anyio.run(runtime.pending_approvals, first.run_id)
        self.assertEqual(len(pending), 1)
        return runtime, first.run_id, pending[0].id

    def test_sqlite_same_decision_retry_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, run_id, approval_id = self._awaiting(Path(temp_dir, "k.db"))
            first = anyio.run(runtime.approve, approval_id)
            second = anyio.run(runtime.approve, approval_id)  # 相同决定重试
            self.assertEqual(first.status.value, "approved")
            self.assertEqual(second.status.value, "approved")
            events = anyio.run(runtime.events, run_id)
            self.assertEqual(
                len([e for e in events if e.type == "approval.resolved"]), 1
            )

    def test_fresh_runtime_retry_same_db_is_idempotent_and_conflict_raises(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Path(temp_dir, "k.db")
            runtime, run_id, approval_id = self._awaiting(db)
            anyio.run(runtime.approve, approval_id)
            retry_runtime = _build(db)  # 模拟新进程重试
            second = anyio.run(retry_runtime.approve, approval_id)
            self.assertEqual(second.status.value, "approved")
            with self.assertRaises(Exception):
                anyio.run(retry_runtime.deny, approval_id)  # 不同决定必须冲突
            events = anyio.run(retry_runtime.events, run_id)
            self.assertEqual(
                len([e for e in events if e.type == "approval.resolved"]), 1
            )
            self.assertEqual(
                [e for e in events if e.type == "approval.resolved"][0].resolution,
                "approved",
            )

    def test_tool_result_same_payload_retry_single_completion(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Path(temp_dir, "k.db")
            client = ScriptedClient(
                [
                    InferenceMessage(
                        role=InferenceRole.ASSISTANT,
                        tool_calls=[
                            CoreToolCall(
                                tool_call_id="client-call-1",
                                name="browser_context",
                                arguments={},
                            )
                        ],
                    ),
                    InferenceMessage(role=InferenceRole.ASSISTANT, content="done"),
                ]
            )
            from knuth_agui.client_tools import AGUIClientToolProvider

            provider = AGUIClientToolProvider()
            provider.register_agui_tools(
                [{"name": "browser_context", "description": "client tool"}]
            )
            runtime = build_sqlite_runtime(
                inference_client=client,
                inference_config=InferenceConfig(),
                db_path=db,
                tool_providers=[provider],
            )
            first = anyio.run(runtime.run_once, "ctx?")
            self.assertEqual(first.status, RunStatus.WAITING_TOOL_RESULT)

            async def submit():
                return await runtime.submit_tool_result(
                    first.run_id, "client-call-1", "succeeded", '{"href": "x"}'
                )

            one = anyio.run(submit)
            two = anyio.run(submit)  # 相同 payload 重试必须幂等
            self.assertEqual(one.status.value, two.status.value)
            events = anyio.run(runtime.events, first.run_id)
            self.assertEqual(
                len(
                    [
                        e
                        for e in events
                        if e.type == "tool.invocation_completed"
                        and e.tool_call_id == "client-call-1"
                    ]
                ),
                1,
            )


if __name__ == "__main__":
    unittest.main()
