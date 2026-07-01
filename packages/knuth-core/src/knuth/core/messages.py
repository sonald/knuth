from __future__ import annotations

import json
from enum import StrEnum
from typing import Any

from pydantic import AliasChoices, Field

from knuth.core.types import KnuthModel


class InferenceRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL_RESULT = "tool_result"


class SystemSectionSource(StrEnum):
    """Closed, strongly-typed set of contributors to the system preamble."""

    BASE = "base"
    USER = "user"
    SKILL = "skill"


class SystemSection(KnuthModel):
    """An extensible fragment composed into the ``SystemPreamble``."""

    source: SystemSectionSource
    text: str


class ImageRef(KnuthModel):
    """A user-supplied image attached to a user message.

    Durable form carries only ``artifact_id`` — the raw bytes live in the
    artifact store, never in the ledger (same large-payload rule as tool
    stdout). ``data`` is the base64 payload, hydrated from the artifact store
    at context-build time so the model-facing view can carry it; it is ``None``
    in stored events and in the inspection APIs.
    """

    artifact_id: str
    media_type: str
    filename: str | None = None
    data: str | None = None


class UserImageInput(KnuthModel):
    """Raw image input at the entry seam, before it has been stored.

    The session stores each via the artifact store and replaces it with an
    ``ImageRef`` (artifact_id populated) on the durable ``UserMessageDraft``.
    """

    data: bytes
    media_type: str
    filename: str | None = None


# Supported image media types and the file extension used when storing their
# raw bytes in the artifact store. Single source of truth for both the entry
# seam (CLI input validation) and the session (artifact put_bytes ext).
IMAGE_EXT_BY_MEDIA_TYPE: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def ext_for_image_media_type(media_type: str) -> str:
    """Return the artifact file extension for ``media_type``, or raise.

    Both the storage path and the entry-seam validation share this mapping so a
    new supported type only needs to be added in one place.
    """
    ext = IMAGE_EXT_BY_MEDIA_TYPE.get(media_type.lower())
    if ext is None:
        raise ValueError(f"unsupported image media_type: {media_type}")
    return ext


class ToolCall(KnuthModel):
    tool_call_id: str | None = Field(
        default=None, validation_alias=AliasChoices("tool_call_id", "id")
    )
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    arguments_json: str | None = None
    index: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def effective_id(self) -> str:
        """Provider tool-call id, or the positional fallback when the provider
        omitted one. Every consumer must share this fallback, or planned-batch
        ids stop matching the model.completed tool calls."""
        return self.tool_call_id or f"call_{self.index}"

    def arguments_as_json(self) -> str:
        if self.arguments_json is not None:
            return self.arguments_json
        return json.dumps(self.arguments)


class InferenceMessage(KnuthModel):
    role: InferenceRole
    content: str | None = None
    images: list[ImageRef] = Field(default_factory=list)
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    name: str | None = None

    def resolved_images(self) -> list[ImageRef]:
        """Images whose base64 payload has been hydrated for the model view."""
        return [image for image in self.images if image.data]

    def to_litellm_message(self) -> dict[str, Any]:
        if self.role == InferenceRole.TOOL_RESULT:
            message: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": self.tool_call_id,
                "content": self.content or "",
            }
            if self.tool_name is not None:
                message["name"] = self.tool_name
            return message

        message: dict[str, Any] = {
            "role": self.role.value,
        }
        resolved = self.resolved_images()
        if self.role == InferenceRole.USER and resolved:
            # OpenAI-compatible multimodal content; LiteLLM translates the
            # data URL into the native image block for Anthropic and others.
            parts: list[dict[str, Any]] = []
            if self.content:
                parts.append({"type": "text", "text": self.content})
            for image in resolved:
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{image.media_type};base64,{image.data}"
                        },
                    }
                )
            message["content"] = parts
        else:
            message["content"] = self.content or ""
        if self.name is not None:
            message["name"] = self.name
        if self.role == InferenceRole.ASSISTANT and self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.arguments_as_json(),
                    },
                }
                for call in self.tool_calls
            ]
        return message
