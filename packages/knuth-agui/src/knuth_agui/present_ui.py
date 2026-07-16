"""Fixed manifest for the safe declarative ``present_ui`` client tool."""

from __future__ import annotations

from knuth_toold import ToolEffect, ToolManifest, ToolRisk

_COMPONENT_LIMIT = 24
_SCALAR_SCHEMA = {
    "oneOf": [
        {"type": "string", "maxLength": 1000},
        {"type": "number"},
        {"type": "boolean"},
        {"type": "null"},
    ]
}
_COMPONENT_SCHEMAS = [
    {
        "type": "object",
        "properties": {
            "type": {"const": "text"},
            "text": {"type": "string", "maxLength": 4000},
        },
        "required": ["type", "text"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "markdown"},
            "markdown": {"type": "string", "maxLength": 8000},
        },
        "required": ["type", "markdown"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "card"},
            "title": {"type": "string", "maxLength": 200},
            "body": {"type": "string", "maxLength": 8000},
            "body_format": {"enum": ["text", "markdown"]},
            "tone": {"enum": ["neutral", "info", "success", "warning"]},
        },
        "required": ["type", "title"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "table"},
            "columns": {
                "type": "array",
                "minItems": 1,
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "pattern": "^[A-Za-z_][A-Za-z0-9_]{0,63}$",
                        },
                        "label": {"type": "string", "maxLength": 100},
                    },
                    "required": ["key", "label"],
                    "additionalProperties": False,
                },
            },
            "rows": {
                "type": "array",
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "maxProperties": 8,
                    "additionalProperties": _SCALAR_SCHEMA,
                },
            },
        },
        "required": ["type", "columns", "rows"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "form"},
            "form_id": {
                "type": "string",
                "pattern": "^[A-Za-z_][A-Za-z0-9_-]{0,63}$",
            },
            "title": {"type": "string", "maxLength": 200},
            "fields": {
                "type": "array",
                "minItems": 1,
                "maxItems": 16,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "pattern": "^[A-Za-z_][A-Za-z0-9_-]{0,63}$",
                        },
                        "label": {"type": "string", "maxLength": 120},
                        "input": {
                            "enum": ["text", "textarea", "select", "checkbox"]
                        },
                        "required": {"type": "boolean"},
                        "placeholder": {"type": "string", "maxLength": 200},
                        "options": {
                            "type": "array",
                            "maxItems": 20,
                            "items": {"type": "string", "maxLength": 120},
                        },
                    },
                    "required": ["name", "label", "input"],
                    "additionalProperties": False,
                },
            },
            "submit_label": {"type": "string", "maxLength": 80},
        },
        "required": ["type", "form_id", "fields"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "action"},
            "action_id": {
                "type": "string",
                "pattern": "^[A-Za-z_][A-Za-z0-9_-]{0,63}$",
            },
            "label": {"type": "string", "maxLength": 80},
            "style": {"enum": ["primary", "secondary"]},
        },
        "required": ["type", "action_id", "label"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {
            "type": {"const": "artifact"},
            "artifact_id": {
                "type": "string",
                "pattern": "^art_[A-Za-z0-9_-]{1,80}$",
            },
            "label": {"type": "string", "maxLength": 120},
        },
        "required": ["type", "artifact_id"],
        "additionalProperties": False,
    },
]
_PARAMETERS = {
    "type": "object",
    "properties": {
        "schema_version": {"const": 1},
        "title": {"type": "string", "maxLength": 200},
        "components": {
            "type": "array",
            "minItems": 1,
            "maxItems": _COMPONENT_LIMIT,
            "items": {"oneOf": _COMPONENT_SCHEMAS},
            "contains": {
                "type": "object",
                "properties": {"type": {"enum": ["form", "action"]}},
                "required": ["type"],
            },
        },
    },
    "required": ["schema_version", "components"],
    "additionalProperties": False,
}


def present_ui_manifest() -> ToolManifest:
    return ToolManifest(
        name="present_ui",
        description=(
            "Present a safe declarative UI when the user must submit a form "
            "or choose an action. Use schema_version 1. Components may include "
            "supporting text, markdown, cards, tables, and current-run artifact "
            "references. Actions only return structured input; they cannot "
            "directly perform shell, network, or filesystem side effects."
        ),
        parameters=_PARAMETERS,
        effect=ToolEffect.READ,
        risk=ToolRisk.LOW,
        max_arguments_bytes=65_536,
    )
