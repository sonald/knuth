from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping

from knuth_llmd import InferenceConfig, LiteLLMInferenceClient
from knuth_runtime import AgentRuntime, SkillRuntimeConfig, build_sqlite_runtime
from knuth_runtime.debug import DEFAULT_DEBUG_SINK_DIR

from knuth_cli.config import load_config
from knuth_cli.prompts import build_cli_message_middlewares, build_cli_system_sections
from knuth_cli.tools import create_cli_tool_provider


_OTEL_EXPORTER_LOGGER = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter"
)
_OTEL_NOISE_PREFIXES = (
    "Failed to export span batch",
    "Transient error ",
    "Shutdown in progress, aborting retry.",
    "Exporter already shutdown",
)


class _TelemetryExporterNoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith(_OTEL_NOISE_PREFIXES)


_TELEMETRY_EXPORTER_NOISE_FILTER = _TelemetryExporterNoiseFilter()


def _configure_cli_telemetry(
    provider_options: Mapping[str, Any] | None,
) -> None:
    options = provider_options or {}
    callbacks = {
        str(callback)
        for key in ("callbacks", "success_callback", "failure_callback")
        for callback in options.get(key, ())
    }
    if "langfuse_otel" not in callbacks:
        return
    os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "1")
    logging.getLogger(_OTEL_EXPORTER_LOGGER).addFilter(
        _TELEMETRY_EXPORTER_NOISE_FILTER
    )


async def build_runtime(
    *,
    config_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    db_path: Path | str | None = None,
    enable_plugins: bool = False,
    debug: bool = False,
) -> AgentRuntime:
    config = await load_config(config_path, environ)
    _configure_cli_telemetry(config.provider_options)
    if config.chatgpt_token_dir:
        os.environ["CHATGPT_TOKEN_DIR"] = config.chatgpt_token_dir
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
        db_path=db_path,
        section_providers=build_cli_system_sections(config.system_prompt),
        message_middlewares=build_cli_message_middlewares(),
        tool_providers=[create_cli_tool_provider()],
        include_default_tools=True,
        enable_plugins=enable_plugins,
        debug_sink_dir=DEFAULT_DEBUG_SINK_DIR if debug else None,
        skill_config=SkillRuntimeConfig(
            roots=config.skill_roots or [],
            hot_reload=config.skill_hot_reload,
            hot_reload_debounce_ms=config.skill_hot_reload_debounce_ms,
        ),
    )
