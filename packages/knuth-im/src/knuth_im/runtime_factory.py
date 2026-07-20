"""Build the knuth-im ``AgentRuntime`` from host-level configuration."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from knuth_cli.config import load_agent_config_from_env
from knuth_cli.prompts import build_cli_message_middlewares, build_cli_system_sections
from knuth_cli.runtime import workspace_edit_auto_classifier
from knuth_cli.tools import create_cli_tool_provider
from knuth_llmd import InferenceConfig, LiteLLMInferenceClient
from knuth_runtime import (
    AgentRuntime,
    PolicyEngine,
    SkillRuntimeConfig,
    build_sqlite_runtime,
)
from knuth_toold import ToolProvider
from knuth_toold.broker import ToolNamesForRun


def load_dotenv(path: str | Path = ".env") -> None:
    """Small repo-local ``.env`` loader; existing process environment wins."""
    env_path = Path(path)
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def build_runtime(
    db_path: str | Path | None = None,
    *,
    tool_providers: Iterable[ToolProvider] = (),
    tool_names_for_run: ToolNamesForRun | None = None,
    permission_mode: str = "manual",
    workspace: str | Path | None = None,
) -> AgentRuntime:
    config = load_agent_config_from_env()
    auto_classifier = None
    if permission_mode == "auto":
        if workspace is None:
            raise ValueError("Auto Mode requires an explicit host workspace")
        auto_classifier = workspace_edit_auto_classifier(workspace)

    return build_sqlite_runtime(
        inference_client=LiteLLMInferenceClient(
            model=config.model,
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=config.timeout,
        ),
        inference_config=InferenceConfig(
            timeout_s=config.timeout,
            provider_options=config.provider_options or {},
        ),
        db_path=db_path or Path("~/.knuth/knuth-im.db"),
        section_providers=build_cli_system_sections(config.system_prompt),
        message_middlewares=build_cli_message_middlewares(),
        tool_providers=[create_cli_tool_provider(), *tool_providers],
        tool_names_for_run=tool_names_for_run,
        policy_engine=PolicyEngine(
            permission_mode=permission_mode,
            auto_classifier=auto_classifier,
        ),
        include_default_tools=True,
        skill_config=SkillRuntimeConfig(
            roots=config.skill_roots or [],
            hot_reload=config.skill_hot_reload,
            hot_reload_debounce_ms=config.skill_hot_reload_debounce_ms,
        ),
    )
