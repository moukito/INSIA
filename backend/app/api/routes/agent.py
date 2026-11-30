from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict

from app.agent import (
    AgentStore,
    AgentToolRegistry,
    MailReader,
    create_agent_registry,
    mail_reader_from_environment,
)
from app.ai import ToolContext, ToolError
from app.api.routes.calendar import get_service, get_settings, owner_id
from app.config import Settings
from app.services import CalendarService

router = APIRouter(prefix="/agent", tags=["agent"])


@lru_cache(maxsize=4)
def _store(database_url: str) -> AgentStore:
    return AgentStore(database_url)


def get_agent_store(settings: Annotated[Settings, Depends(get_settings)]) -> AgentStore:
    return _store(settings.database_url)


def get_mail_reader() -> MailReader:
    return mail_reader_from_environment()


def get_schedule_analyzer(settings: Annotated[Settings, Depends(get_settings)]):
    from app.agent.service import schedule_analyzer_from_settings

    return schedule_analyzer_from_settings(settings)


def get_task_analyzer(settings: Annotated[Settings, Depends(get_settings)]):
    from app.agent.service import task_analyzer_from_settings

    return task_analyzer_from_settings(settings)


def get_agent_registry(
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[AgentStore, Depends(get_agent_store)],
    mail: Annotated[MailReader, Depends(get_mail_reader)],
    calendar: Annotated[CalendarService, Depends(get_service)],
    analyzer: Annotated[Any, Depends(get_schedule_analyzer)],
    task_analyzer: Annotated[Any, Depends(get_task_analyzer)],
) -> AgentToolRegistry:
    from app.agent.service import student_profile_from_environment

    return create_agent_registry(
        store, mail, calendar, settings.timezone,
        analyzer=analyzer, task_analyzer=task_analyzer, profile=student_profile_from_environment(),
    )


Owner = Annotated[int, Depends(owner_id)]
Store = Annotated[AgentStore, Depends(get_agent_store)]
Registry = Annotated[AgentToolRegistry, Depends(get_agent_registry)]


def _http_error(error: ToolError) -> HTTPException:
    codes = {"not_found": 404, "permission_denied": 403, "forbidden": 403, "conflict": 409}
    if error.code.startswith("mail_"):
        status_code = 502
    else:
        status_code = codes.get(error.code, 422)
    return HTTPException(status_code=status_code, detail={"code": error.code, "message": str(error)})


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = {}


# ------------------------------------------------------------------ tools


@router.get("/tools")
def list_tools(_: Owner, registry: Registry) -> list[dict[str, Any]]:
    levels = registry.levels_overview()
    return [{**tool, "level": levels.get(tool["name"])} for tool in registry.definitions()]


@router.post("/tools/{tool_name}")
async def execute_tool(tool_name: str, payload: ToolCall, owner: Owner, registry: Registry) -> Any:
    try:
        return await registry.execute(tool_name, payload.arguments, ToolContext(owner_id=owner))
    except ToolError as error:
        raise _http_error(error) from error


# ---------------------------------------------------- confirmations & log


@router.get("/actions/pending")
def pending_actions(owner: Owner, store: Store) -> list[dict[str, Any]]:
    return store.pending(owner)


@router.post("/actions/{action_id}/confirm")
async def confirm_action(action_id: str, owner: Owner, store: Store, registry: Registry) -> dict[str, Any]:
    pending = store.resolve_pending(owner, action_id, "confirmed")
    if pending is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Action introuvable, expirée ou déjà traitée."})
    try:
        result = await registry.execute_confirmed(pending, ToolContext(owner_id=owner))
    except ToolError as error:
        store.resolve_pending(owner, action_id, "failed")
        raise _http_error(error) from error
    return {"executed": True, "summary": pending["summary"], "result": result}


@router.post("/actions/{action_id}/cancel")
def cancel_action(action_id: str, owner: Owner, store: Store) -> dict[str, Any]:
    pending = store.resolve_pending(owner, action_id, "cancelled")
    if pending is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Action introuvable ou déjà traitée."})
    store.log_action(owner, pending["tool"], pending["arguments"], "cancelled", pending["summary"])
    return {"cancelled": True, "summary": pending["summary"]}


@router.get("/history")
def history(owner: Owner, store: Store, limit: int = 50) -> list[dict[str, Any]]:
    return store.history(owner, max(1, min(limit, 500)))


# ------------------------------------------------ dashboard REST helpers


async def _tool(registry: AgentToolRegistry, owner: int, name: str, arguments: dict[str, Any]) -> Any:
    try:
        return await registry.execute(name, arguments, ToolContext(owner_id=owner))
    except ToolError as error:
        raise _http_error(error) from error


_MODULE_PATHS = {"tasks": "tasks", "association-events": "association_events"}


@router.get("/emails/overlay")
def email_overlay(owner: Owner, store: Store) -> dict[str, Any]:
    """INSIA metadata for the email list (categories, priority, archive, trash)."""
    categories = store.categories(owner)
    meta = store.email_meta(owner)
    return {
        "categories": categories,
        "emails": {
            str(uid): {
                key: row[key]
                for key in ("category_slug", "priority", "labels", "status", "needs_reply", "is_spam", "kind", "summary", "deleted_at")
            }
            for uid, row in meta.items()
        },
    }


class SeenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[int] | None = None


@router.get("/schedule-changes")
def schedule_changes(owner: Owner, registry: Registry, unseen: bool = False, limit: int = 30) -> list[dict[str, Any]]:
    """Notifications: changes of courses detected in emails."""
    return registry.watcher.changes(owner, unseen_only=unseen, limit=max(1, min(limit, 200)))  # type: ignore[attr-defined]


@router.post("/schedule-changes/seen")
def schedule_changes_seen(payload: SeenRequest, owner: Owner, registry: Registry) -> dict[str, int]:
    return {"marked": registry.watcher.mark_seen(owner, payload.ids)}  # type: ignore[attr-defined]


@router.post("/schedule-changes/scan")
async def schedule_changes_scan(owner: Owner, registry: Registry) -> Any:
    return await _tool(registry, owner, "scan_schedule_changes", {"days": None})


class ApplyChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: int | None = None


@router.post("/schedule-changes/{change_id}/apply")
def schedule_change_apply(change_id: int, owner: Owner, registry: Registry, payload: ApplyChangeRequest | None = None) -> Any:
    """Bouton « Appliquer » : le clic de l'utilisateur vaut confirmation.

    Modifie le cours concerné (``event_id`` quand plusieurs cours étaient
    possibles) ; si aucun cours ne correspond, ajoute au planning le nouveau
    créneau annoncé par l'email."""
    watcher = registry.watcher  # type: ignore[attr-defined]
    event_id = payload.event_id if payload else None
    try:
        record = watcher.apply_change(owner, change_id, event_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": str(error)}) from error
    watcher.store.log_action(owner, "apply_schedule_change", {"change_id": change_id, "event_id": event_id},
                             "success" if record["status"] == "applied" else "error", record.get("explanation") or "")
    if record["status"] != "applied":
        raise HTTPException(status_code=409, detail={"code": "apply_failed", "message": record.get("explanation") or "Échec."})
    return {"applied": True, "change": record}


@router.post("/schedule-changes/{change_id}/{action}")
async def schedule_change_action(change_id: int, action: str, owner: Owner, registry: Registry) -> Any:
    tools = {"dismiss": "dismiss_schedule_change", "revert": "revert_schedule_change"}
    if action not in tools:
        raise HTTPException(status_code=404, detail="Action inconnue")
    return await _tool(registry, owner, tools[action], {"change_id": change_id})


@router.get("/email-tasks")
def email_tasks(owner: Owner, registry: Registry, unseen: bool = False, limit: int = 30) -> list[dict[str, Any]]:
    """Notifications: tasks detected in emails."""
    return registry.task_watcher.detections(owner, unseen_only=unseen, limit=max(1, min(limit, 200)))  # type: ignore[attr-defined]


@router.post("/email-tasks/seen")
def email_tasks_seen(payload: SeenRequest, owner: Owner, registry: Registry) -> dict[str, int]:
    return {"marked": registry.task_watcher.mark_seen(owner, payload.ids)}  # type: ignore[attr-defined]


@router.post("/email-tasks/scan")
async def email_tasks_scan(owner: Owner, registry: Registry) -> Any:
    return await _tool(registry, owner, "scan_email_tasks", {"days": None})


@router.post("/email-tasks/{detection_id}/dismiss")
async def email_task_dismiss(detection_id: int, owner: Owner, registry: Registry) -> Any:
    return await _tool(registry, owner, "dismiss_email_task", {"detection_id": detection_id})


@router.get("/{module}")
async def list_items(module: str, owner: Owner, registry: Registry) -> list[dict[str, Any]]:
    name = _MODULE_PATHS.get(module)
    if name is None:
        raise HTTPException(status_code=404, detail="Module inconnu")
    result = await _tool(registry, owner, "read_module", {"module": name, "filter": None, "include_deleted": None, "limit": 200})
    return result["items"]


@router.post("/{module}", status_code=status.HTTP_201_CREATED)
async def create_item(module: str, payload: dict[str, Any], owner: Owner, registry: Registry) -> dict[str, Any]:
    import json

    name = _MODULE_PATHS.get(module)
    if name is None:
        raise HTTPException(status_code=404, detail="Module inconnu")
    result = await _tool(registry, owner, "create_item", {"module": name, "fields_json": json.dumps(payload)})
    return result["created"]


@router.patch("/{module}/{item_id}")
async def update_item(module: str, item_id: int, payload: dict[str, Any], owner: Owner, registry: Registry) -> dict[str, Any]:
    import json

    name = _MODULE_PATHS.get(module)
    if name is None:
        raise HTTPException(status_code=404, detail="Module inconnu")
    result = await _tool(registry, owner, "update_item", {"module": name, "id": item_id, "fields_json": json.dumps(payload)})
    return result["updated"]


@router.delete("/{module}/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(module: str, item_id: int, owner: Owner, registry: Registry) -> Response:
    name = _MODULE_PATHS.get(module)
    if name is None:
        raise HTTPException(status_code=404, detail="Module inconnu")
    result = await _tool(registry, owner, "delete_item", {"module": name, "ids": [item_id], "permanent": None})
    if not result.get("moved_to_trash"):
        raise HTTPException(status_code=404, detail="Élément introuvable")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{module}/{item_id}/restore")
async def restore_item(module: str, item_id: int, owner: Owner, registry: Registry) -> dict[str, Any]:
    name = _MODULE_PATHS.get(module)
    if name is None:
        raise HTTPException(status_code=404, detail="Module inconnu")
    result = await _tool(registry, owner, "restore_item", {"module": name, "ids": [item_id]})
    if not result["restored"]:
        raise HTTPException(status_code=404, detail="Rien à restaurer")
    return result
