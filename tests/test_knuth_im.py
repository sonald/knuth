from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.types import RunStatus
from knuth_runtime.skills import SkillReminderMiddleware
from knuth_im import build_runtime


def _tool_names(tools: list[dict]) -> set[str]:
    return {
        tool.get("function", {}).get("name")
        for tool in tools
        if isinstance(tool, dict)
    }


class _ScriptedClient:
    model = "scripted"

    def __init__(self, path: Path) -> None:
        self.path = path
        self.calls = 0

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        message = (
            InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="write-call",
                        name="write_file",
                        arguments={"path": str(self.path), "content": "written"},
                    )
                ],
            )
            if self.calls == 1
            else InferenceMessage(role=InferenceRole.ASSISTANT, content="done")
        )
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{self.calls}",
            seq=1,
            run_id=config.run_id,
            message=message,
        )


class KnuthIMRuntimeFactoryTests(unittest.TestCase):
    def test_auto_mode_only_approves_file_writes_inside_workspace(self) -> None:
        env = {
            "KNUTH_API_KEY": "test-key",
            "KNUTH_BASE_URL": "https://example.invalid/v1",
            "KNUTH_MODEL": "test-model",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            inside = workspace / "inside.txt"
            outside = root / "outside.txt"

            with patch.dict(os.environ, env, clear=True):
                with patch(
                    "knuth_im.runtime_factory.LiteLLMInferenceClient",
                    return_value=_ScriptedClient(Path("inside.txt")),
                ):
                    inside_runtime = build_runtime(
                        db_path=root / "inside.db",
                        permission_mode="auto",
                        workspace=workspace,
                    )
                with patch(
                    "knuth_im.runtime_factory.LiteLLMInferenceClient",
                    return_value=_ScriptedClient(outside),
                ):
                    outside_runtime = build_runtime(
                        db_path=root / "outside.db",
                        permission_mode="auto",
                        workspace=workspace,
                    )

            previous_cwd = Path.cwd()
            try:
                os.chdir(workspace)
                inside_result = anyio.run(inside_runtime.run_once, "write inside")
                outside_result = anyio.run(outside_runtime.run_once, "write outside")
            finally:
                os.chdir(previous_cwd)
            inside_content = inside.read_text(encoding="utf-8")
            outside_exists = outside.exists()

        self.assertEqual(inside_result.status, RunStatus.SUCCEEDED)
        self.assertEqual(outside_result.status, RunStatus.WAITING_APPROVAL)
        self.assertEqual(inside_content, "written")
        self.assertFalse(outside_exists)

    def test_build_runtime_exposes_cli_tools(self) -> None:
        env = {
            "KNUTH_API_KEY": "test-key",
            "KNUTH_BASE_URL": "https://example.invalid/v1",
            "KNUTH_MODEL": "test-model",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, env, clear=True):
                runtime = build_runtime(db_path=Path(temp_dir, "knuth-im.db"))

                async def scenario():
                    return await runtime.tools()

                names = _tool_names(anyio.run(scenario))

        self.assertIn("read_file", names)
        self.assertIn("glob", names)
        self.assertIn("grep", names)
        self.assertIn("shell", names)

    def test_build_runtime_accepts_chatgpt_model_without_api_key(self) -> None:
        env = {"KNUTH_MODEL": "chatgpt/gpt-5.3-codex"}
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, env, clear=True):
                runtime = build_runtime(db_path=Path(temp_dir, "knuth-im.db"))

                async def scenario():
                    return await runtime.tools()

                names = _tool_names(anyio.run(scenario))

        self.assertIn("read_file", names)

    def test_build_runtime_uses_cli_skill_environment_config(self) -> None:
        env = {
            "KNUTH_API_KEY": "test-key",
            "KNUTH_BASE_URL": "https://example.invalid/v1",
            "KNUTH_MODEL": "test-model",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            skill_dir = root / "skills" / "im-skill"
            skill_dir.mkdir(parents=True)
            skill_dir.joinpath("SKILL.md").write_text(
                "\n".join(
                    [
                        "---",
                        "name: im-skill",
                        "description: Skill visible to the IM host.",
                        "---",
                        "",
                        "Use this skill from knuth-im.",
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {**env, "KNUTH_SKILL_ROOTS": str(root / "skills")},
                clear=True,
            ):
                runtime = build_runtime(db_path=root / "knuth-im.db")

            middlewares = runtime._services.message_middleware_runner.middlewares
            reminder = next(
                item
                for item in middlewares
                if isinstance(item, SkillReminderMiddleware)
            )
            names = [
                skill.info.metadata.name
                for skill in reminder._manager.list_skills()
            ]

        self.assertEqual(names, ["im-skill", "rlm"])


if __name__ == "__main__":
    unittest.main()
