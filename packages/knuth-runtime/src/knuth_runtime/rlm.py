from __future__ import annotations

import hashlib
import json
from typing import Any

from knuth.core.invocations import ToolEffect, ToolInvocation, ToolRisk
from knuth.core.runtime_events import UserMessage
from knuth.core.tools import ToolResult
from knuth_runtime.artifacts import FilesystemArtifactStore
from knuth_runtime.ledger import RunLedger
from knuth_toold.base import ToolManifest, ToolRuntimeContext
from knuth_toold.cache import ToolCacheDescriptor

_RLM_ARTIFACT_KIND = "rlm_context"
_MAX_CAPTURE_BYTES = 4 * 1024 * 1024
_MAX_QUERY_BYTES = 12 * 1024
_MAX_SEARCH_QUERY_CHARS = 256
_MAX_MATCHES = 20
_MAX_MATCH_LINE_BYTES = 1024


class RLMToolProvider:
    """Bounded long-context artifact tools used by the built-in RLM skill."""

    name = "rlm"
    _BINDING_REVISION = "knuth-rlm-tools:v1"

    def __init__(
        self,
        ledger: RunLedger,
        artifact_store: FilesystemArtifactStore,
    ) -> None:
        self._ledger = ledger
        self._artifact_store = artifact_store

    async def list_tools(self) -> list[ToolManifest]:
        return [
            ToolManifest(
                name="rlm_capture",
                description=(
                    "Capture the current Run's latest real user message as a "
                    "run-scoped RLM text artifact. Takes no arguments and returns "
                    "artifact_id, sha256, byte size, and source event sequence."
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                risk=ToolRisk.LOW,
                effect=ToolEffect.LOCAL_WRITE,
                max_arguments_bytes=2,
            ),
            ToolManifest(
                name="rlm_query",
                description=(
                    "Read a bounded byte slice or search literal text inside an "
                    "RLM artifact created in this same Run. Returned content is "
                    "capped at 12KiB."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "artifact_id": {"type": "string", "minLength": 1},
                        "mode": {
                            "type": "string",
                            "enum": ["slice", "search"],
                        },
                        "offset_bytes": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                        },
                        "max_bytes": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_QUERY_BYTES,
                            "default": 8192,
                        },
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": _MAX_SEARCH_QUERY_CHARS,
                        },
                        "case_sensitive": {
                            "type": "boolean",
                            "default": False,
                        },
                        "max_matches": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_MATCHES,
                            "default": 8,
                        },
                    },
                    "required": ["artifact_id", "mode"],
                    "additionalProperties": False,
                    "allOf": [
                        {
                            "if": {
                                "properties": {"mode": {"const": "search"}},
                                "required": ["mode"],
                            },
                            "then": {"required": ["query"]},
                        }
                    ],
                },
                cacheable=True,
                risk=ToolRisk.LOW,
                effect=ToolEffect.PURE,
                max_arguments_bytes=2048,
            ),
        ]

    def binding_revision(self, _run_id: str, _tool_name: str) -> str:
        return self._BINDING_REVISION

    async def cache_descriptor(
        self,
        invocation: ToolInvocation,
    ) -> ToolCacheDescriptor | None:
        if invocation.tool_name != "rlm_query":
            return None
        artifact_id = invocation.args.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id:
            return None
        try:
            artifact, _ = await self._validated_artifact(
                invocation.run_id,
                artifact_id,
            )
        except (KeyError, FileNotFoundError, ValueError):
            return None
        return ToolCacheDescriptor(
            scope=f"run:{invocation.run_id}",
            dependency_fingerprint=f"sha256:{artifact.sha256}",
        )

    async def call_tool(
        self,
        invocation: ToolInvocation,
        ctx: ToolRuntimeContext,
    ) -> ToolResult:
        if invocation.tool_name == "rlm_capture":
            return await self._capture(invocation, ctx)
        if invocation.tool_name == "rlm_query":
            return await self._query(invocation)
        return ToolResult.from_error(
            "unknown_rlm_tool",
            f"RLMToolProvider cannot execute tool: {invocation.tool_name}",
        )

    async def _capture(
        self,
        invocation: ToolInvocation,
        ctx: ToolRuntimeContext,
    ) -> ToolResult:
        if ctx.artifacts is None:
            return ToolResult.from_error(
                "artifact_sink_unavailable",
                "rlm_capture requires a run-scoped artifact sink",
            )
        events = await self._ledger.list_events(invocation.run_id)
        source = next(
            (
                event
                for event in reversed(events)
                if isinstance(event, UserMessage)
            ),
            None,
        )
        if source is None:
            return ToolResult.from_error(
                "user_message_not_found",
                "The current Run has no durable user message to capture.",
            )
        payload_bytes = len(source.content.encode("utf-8"))
        if payload_bytes > _MAX_CAPTURE_BYTES:
            return ToolResult.from_error(
                "rlm_context_too_large",
                f"User message is {payload_bytes} bytes; limit is {_MAX_CAPTURE_BYTES}.",
            )
        artifact = await ctx.artifacts.put(
            source.content,
            kind=_RLM_ARTIFACT_KIND,
            ext=".txt",
        )
        return ToolResult.success(
            content=json.dumps(
                {
                    "artifact_id": artifact.id,
                    "sha256": artifact.sha256,
                    "bytes": artifact.bytes,
                    "source_event_seq": source.seq,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            artifacts=[artifact.id],
        )

    async def _query(self, invocation: ToolInvocation) -> ToolResult:
        artifact_id = invocation.args.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id:
            return ToolResult.from_error(
                "invalid_artifact_id",
                "artifact_id must be a non-empty string",
            )
        try:
            artifact, data = await self._validated_artifact(
                invocation.run_id,
                artifact_id,
            )
        except (KeyError, FileNotFoundError, ValueError):
            return ToolResult.from_error(
                "invalid_rlm_artifact",
                "artifact_id must name a committed RLM artifact in the current Run",
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ToolResult.from_error(
                "invalid_rlm_artifact",
                "RLM artifacts must contain UTF-8 text",
            )

        mode = invocation.args.get("mode")
        if mode == "slice":
            return self._slice(artifact.sha256, data, invocation.args)
        if mode == "search":
            return self._search(artifact.sha256, text, invocation.args)
        return ToolResult.from_error(
            "invalid_rlm_query_mode",
            "mode must be slice or search",
        )

    async def _validated_artifact(
        self,
        run_id: str,
        artifact_id: str,
    ):
        artifact = await self._artifact_store.describe(
            run_id,
            artifact_id,
            require_committed=True,
        )
        if artifact.kind != _RLM_ARTIFACT_KIND or artifact.bytes > _MAX_CAPTURE_BYTES:
            raise ValueError("not a bounded RLM artifact")
        data = await self._artifact_store.read_bytes(run_id, artifact_id)
        if (
            len(data) != artifact.bytes
            or hashlib.sha256(data).hexdigest() != artifact.sha256
        ):
            raise ValueError("artifact bytes do not match metadata")
        return artifact, data

    @staticmethod
    def _slice(
        sha256: str,
        data: bytes,
        args: dict[str, Any],
    ) -> ToolResult:
        offset = int(args.get("offset_bytes") or 0)
        max_bytes = min(
            int(args.get("max_bytes") or 8192),
            _MAX_QUERY_BYTES,
        )
        selected = data[offset : offset + max_bytes]
        end = offset + len(selected)
        header = (
            f"RLM slice sha256={sha256} bytes={offset}:{end}/{len(data)} "
            f"truncated={str(end < len(data)).lower()}"
        )
        body = selected.decode("utf-8", errors="replace")
        return ToolResult.success(
            content=_truncate_utf8(f"{header}\n{body}", _MAX_QUERY_BYTES)
        )

    @staticmethod
    def _search(
        sha256: str,
        text: str,
        args: dict[str, Any],
    ) -> ToolResult:
        query = args.get("query")
        if not isinstance(query, str) or not query:
            return ToolResult.from_error(
                "invalid_rlm_search_query",
                "query must be a non-empty string in search mode",
            )
        if len(query) > _MAX_SEARCH_QUERY_CHARS:
            return ToolResult.from_error(
                "invalid_rlm_search_query",
                f"query must be at most {_MAX_SEARCH_QUERY_CHARS} characters",
            )
        case_sensitive = bool(args.get("case_sensitive", False))
        max_matches = min(
            int(args.get("max_matches") or 8),
            _MAX_MATCHES,
        )
        needle = query if case_sensitive else query.casefold()
        matches: list[str] = []
        total = 0
        for line_number, line in enumerate(text.splitlines(), start=1):
            candidate = line if case_sensitive else line.casefold()
            if needle not in candidate:
                continue
            total += 1
            if len(matches) >= max_matches:
                continue
            rendered = f"{line_number}: {line}"
            matches.append(_truncate_utf8(rendered, _MAX_MATCH_LINE_BYTES))
        header = (
            f"RLM search sha256={sha256} query={query!r} matches={total} "
            f"returned={len(matches)} truncated={str(total > len(matches)).lower()}"
        )
        content = "\n".join([header, *matches])
        return ToolResult.success(
            content=_truncate_utf8(content, _MAX_QUERY_BYTES)
        )


def _truncate_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    marker = "\n[truncated]"
    room = max_bytes - len(marker.encode("utf-8"))
    return encoded[: max(0, room)].decode("utf-8", errors="ignore") + marker


__all__ = ["RLMToolProvider"]
