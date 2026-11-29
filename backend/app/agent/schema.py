"""Pydantic base model for agent tool arguments.

The shared ``ToolRegistry`` turns ``model_json_schema()`` into an OpenAI strict
function schema but does not follow ``$ref``/``$defs``. Nested argument models
would therefore produce invalid strict schemas, so this base inlines every
reference before the registry sees the schema.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            target = defs[ref.removeprefix("#/$defs/")]
            merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
            return _inline_refs(merged, defs)
        return {
            key: _inline_refs(value, defs)
            for key, value in node.items()
            if key != "$defs"
        }
    if isinstance(node, list):
        return [_inline_refs(value, defs) for value in node]
    return node


def _strip_defaults(node: Any) -> Any:
    """Strict mode rejects ``default``; optional fields are already nullable."""
    if isinstance(node, dict):
        return {
            key: _strip_defaults(value)
            for key, value in node.items()
            if key not in {"default", "title"}
        }
    if isinstance(node, list):
        return [_strip_defaults(value) for value in node]
    return node


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        schema = super().model_json_schema(*args, **kwargs)
        defs = schema.get("$defs", {})
        return _strip_defaults(_inline_refs(schema, defs))
