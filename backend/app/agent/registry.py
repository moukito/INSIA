"""Tool registry with permissions, confirmations and an action history.

Every tool has a level:

* ``read``      – executed directly;
* ``write``     – executed directly when ``AGENT_ALLOW_WRITE`` is true (default);
* ``sensitive`` – never executed by the model: a pending action is stored and
  the user must confirm it from the UI (``POST /api/agent/actions/{id}/confirm``).
  The model cannot confirm on the user's behalf.

All calls (success, error, refusal, pending) are written to the action log.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from app.ai.tools import ToolContext, ToolError, ToolHandler, ToolRegistry

from .store import AgentStore

READ, WRITE, SENSITIVE = "read", "write", "sensitive"
LevelRule = str | Callable[[Mapping[str, Any]], str]
SummaryRule = Callable[[Mapping[str, Any]], str]


def _env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "oui", "on"}


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    allow_read: bool = True
    allow_write: bool = True
    allow_sensitive: bool = True  # still requires an explicit confirmation

    @classmethod
    def from_environment(cls) -> PermissionPolicy:
        return cls(
            allow_read=True,
            allow_write=_env_flag("AGENT_ALLOW_WRITE", True),
            allow_sensitive=_env_flag("AGENT_ALLOW_SENSITIVE", True),
        )

    def allows(self, level: str) -> bool:
        return {
            READ: self.allow_read,
            WRITE: self.allow_write,
            SENSITIVE: self.allow_write and self.allow_sensitive,
        }[level]

    def as_dict(self) -> dict[str, Any]:
        return {
            "lecture": self.allow_read,
            "creation_modification": self.allow_write,
            "actions_sensibles": (
                "autorisées après confirmation explicite de l'utilisateur"
                if self.allows(SENSITIVE)
                else "désactivées"
            ),
        }


@dataclass(slots=True)
class AgentRun:
    """Side information collected during one chat request."""

    confirmations: list[dict[str, Any]] = field(default_factory=list)
    navigation: dict[str, str] | None = None


class AgentToolRegistry(ToolRegistry):
    def __init__(self, store: AgentStore, policy: PermissionPolicy, run: AgentRun | None = None) -> None:
        super().__init__()
        self.store = store
        self.policy = policy
        self.run = run or AgentRun()
        self._levels: dict[str, LevelRule] = {}
        self._summaries: dict[str, SummaryRule] = {}

    def add(
        self,
        name: str,
        description: str,
        input_model: type[BaseModel],
        handler: ToolHandler,
        *,
        level: LevelRule,
        summary: SummaryRule | None = None,
    ) -> None:
        self.register(name, description, input_model, handler)
        self._levels[name] = level
        if summary:
            self._summaries[name] = summary

    def adopt(
        self,
        other: ToolRegistry,
        levels: Mapping[str, LevelRule],
        summaries: Mapping[str, SummaryRule] | None = None,
    ) -> None:
        """Expose the tools of another registry (e.g. the calendar) unchanged."""
        for name, definition in other._definitions.items():  # noqa: SLF001
            if name not in levels:
                raise ValueError(f"No permission level declared for tool {name}")
            self._definitions[name] = definition
            self._levels[name] = levels[name]
        self._summaries.update(summaries or {})

    def level(self, name: str, arguments: Mapping[str, Any]) -> str:
        rule = self._levels.get(name, SENSITIVE)
        return rule(arguments) if callable(rule) else rule

    def levels_overview(self) -> dict[str, str]:
        overview = {}
        for name, rule in self._levels.items():
            overview[name] = rule if isinstance(rule, str) else "write / sensitive selon les arguments"
        return overview

    def _summary(self, name: str, arguments: Mapping[str, Any]) -> str:
        rule = self._summaries.get(name)
        if rule:
            try:
                return rule(arguments)
            except Exception:
                pass
        return f"{name} {dict(arguments)}"

    async def execute(self, name: str, arguments: Mapping[str, Any], context: ToolContext) -> Any:
        if name not in self._definitions:
            raise ToolError(f"Unsupported tool: {name}", code="unknown_tool")
        args = dict(arguments)
        level = self.level(name, args)
        if not self.policy.allows(level):
            self.store.log_action(context.owner_id, name, args, "refused", f"niveau {level} non autorisé")
            raise ToolError(
                f"Action refusée : les actions de niveau « {level} » ne sont pas autorisées.",
                code="permission_denied",
            )
        if level == SENSITIVE:
            summary = self._summary(name, args)
            pending = self.store.create_pending(context.owner_id, name, args, summary)
            confirmation = {"id": pending["id"], "tool": name, "summary": summary}
            self.run.confirmations.append(confirmation)
            self.store.log_action(context.owner_id, name, args, "pending_confirmation", summary)
            return {
                "status": "confirmation_required",
                "executed": False,
                "confirmation_id": pending["id"],
                "summary": summary,
                "message": (
                    "Action NON effectuée. Elle attend la confirmation explicite de l'utilisateur "
                    "via le bouton « Confirmer » affiché dans l'assistant."
                ),
            }
        return await self._run(name, args, context)

    async def _run(self, name: str, args: dict[str, Any], context: ToolContext) -> Any:
        try:
            result = await super().execute(name, args, context)
        except ToolError as error:
            self.store.log_action(context.owner_id, name, args, "error", str(error))
            raise
        except Exception as error:  # unexpected failure: never report success
            self.store.log_action(context.owner_id, name, args, "error", f"{type(error).__name__}: {error}")
            raise ToolError(f"Échec de l'outil {name} : {error}", code="tool_failed") from error
        if self.level(name, args) != READ:
            self.store.log_action(context.owner_id, name, args, "success")
        return result

    async def execute_confirmed(self, pending: Mapping[str, Any], context: ToolContext) -> Any:
        """Run a pending sensitive action after the user confirmed it."""
        return await self._run(str(pending["tool"]), dict(pending["arguments"]), context)
