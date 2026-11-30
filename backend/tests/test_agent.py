"""Tests for the INSIA management agent.

They need a PostgreSQL database: set TEST_DATABASE_URL (e.g. the ``insia_test``
database of the docker-compose stack). The mailbox is a fake in-memory reader;
the real INSA mailbox is never touched by the tests.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import random
from contextlib import closing
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pytest

from app.agent import AgentStore, PermissionPolicy, create_agent_registry
from app.agent.mail_reader import Address, Attachment, EmailDetail, EmailSummary, MailSearch
from app.agent.service import AgentAssistant
from app.ai import ToolContext, ToolError
from app.config import Settings
from app.services import CalendarService

from .test_calendar import InMemoryEventRepository

DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL not set")
TZ = ZoneInfo("Europe/Paris")
AGENT_TABLES = [
    "agent_schedule_changes", "agent_processed_emails", "agent_mail_cursor",
    "agent_email_tasks", "agent_task_processed_emails", "agent_task_cursor",
    "agent_tasks", "agent_association_events", "agent_email_categories", "agent_email_meta",
    "agent_email_drafts", "agent_action_log", "agent_pending_actions",
]


# ------------------------------------------------------------ fake mailbox


def _mail(uid, subject, sender, body, *, days_ago=1, answered=False, unread=True, message_id=None, attachments=()):
    date = (dt.datetime.now(TZ) - dt.timedelta(days=days_ago)).isoformat()
    return EmailDetail(
        uid=uid, subject=subject, sender=Address(sender.split("@")[0], sender),
        to=[Address("Moi", "moi@insa-lyon.fr")], cc=[], date=date, unread=unread,
        answered=answered, flagged=False, size=len(body), message_id=message_id or f"<{uid}@test>",
        in_reply_to="", text=body, attachments=list(attachments), references=[],
    )


MAILBOX = [
    _mail(101, "Offre de stage développeur backend", "rh@entreprise.fr", "Nous recrutons un stagiaire Python pour 6 mois."),
    _mail(102, "Réunion projet P2I jeudi", "prof.dupont@insa-lyon.fr", "Merci de confirmer votre présence à la réunion.", attachments=[Attachment("ordre-du-jour.pdf", "application/pdf", 2048)]),
    _mail(103, "Re: Réunion projet P2I jeudi", "camarade@insa-lyon.fr", "Je serai là.", days_ago=0),
    _mail(104, "-50% sur tous nos produits !!!", "promo@noreply-shop.com", "Achetez maintenant, offre limitée."),
    _mail(105, "Soirée du BDE vendredi", "bde@insa-lyon.fr", "Grande soirée d'intégration au foyer."),
    _mail(106, "Soirée du BDE vendredi", "bde@insa-lyon.fr", "Grande soirée d'intégration au foyer.", message_id="<105@test>"),
    _mail(107, "Inscription examens avant demain", "scolarite@insa-lyon.fr", "Date limite demain 18h.", answered=True),
]


class FakeMail:
    configured = True

    def __init__(self, emails=MAILBOX):
        self.emails = {e.uid: e for e in emails}

    @staticmethod
    def _summary(detail: EmailDetail) -> EmailSummary:
        return EmailSummary(**{name: getattr(detail, name) for name in EmailSummary.__slots__})

    async def mailbox_status(self):
        return {
            "total": len(self.emails),
            "unread": sum(e.unread for e in self.emails.values()),
            "unanswered": sum(not e.answered for e in self.emails.values()),
        }

    async def recent(self, limit):
        return [self._summary(e) for e in sorted(self.emails.values(), key=lambda e: -e.uid)[:limit]]

    async def search(self, c: MailSearch):
        out = []
        for e in sorted(self.emails.values(), key=lambda e: -e.uid):
            if c.text and c.text.lower() not in f"{e.subject} {e.text}".lower():
                continue
            if c.sender and c.sender.lower() not in e.sender.address.lower():
                continue
            if c.subject and c.subject.lower() not in e.subject.lower():
                continue
            if c.unanswered_only and e.answered:
                continue
            if c.unread_only and not e.unread:
                continue
            out.append(self._summary(e))
        return out[: c.limit]

    async def read(self, uids, max_chars):
        return [self.emails[u] for u in uids if u in self.emails]

    async def headers(self, uids):
        return [self._summary(self.emails[u]) for u in uids if u in self.emails]


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def store() -> AgentStore:
    return AgentStore(DATABASE_URL)


@pytest.fixture
def owner(store: AgentStore):
    owner_id = random.randint(10**8, 10**9)
    yield owner_id
    with closing(store._connect()) as connection:  # noqa: SLF001
        for table in AGENT_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE owner_id = %s", (owner_id,))
        connection.commit()


@pytest.fixture
def calendar() -> CalendarService:
    return CalendarService(InMemoryEventRepository())


def make_registry(store, calendar, policy=None):
    return create_agent_registry(store, FakeMail(), calendar, TZ, policy or PermissionPolicy())


@pytest.fixture
def registry(store, calendar):
    return make_registry(store, calendar)


@pytest.fixture
def call(registry, owner):
    async def _call(tool_name, /, **arguments):
        return await registry.execute(tool_name, arguments, ToolContext(owner_id=owner))
    return _call


def fields(**values) -> str:
    return json.dumps(values)


# ------------------------------------------------------ individual tools


EXPECTED_TOOLS = {
    "search_global", "read_dashboard", "navigate_interface", "read_module", "read_details",
    "create_item", "update_item", "delete_item", "restore_item", "list_categories",
    "manage_categories", "classify_emails", "search_emails", "read_email", "archive_email",
    "send_email", "analyze_data", "get_statistics", "manage_permissions", "get_action_history",
    "calendar_list_events", "calendar_get_event", "calendar_create_event", "calendar_update_event",
    "calendar_delete_event", "calendar_import_ics", "calendar_sync",
    "scan_schedule_changes", "list_schedule_changes", "explain_schedule_change", "get_course_status",
    "apply_schedule_change", "revert_schedule_change", "dismiss_schedule_change",
    "scan_email_tasks", "list_email_tasks", "create_task_from_email", "dismiss_email_task",
}


def test_registry_exposes_all_tools_with_strict_schemas(registry):
    definitions = registry.definitions()
    assert {d["name"] for d in definitions} == EXPECTED_TOOLS
    for definition in definitions:
        assert definition["strict"] is True
        assert "$defs" not in json.dumps(definition["parameters"])
        assert "owner_id" not in definition["parameters"].get("properties", {})


@pytest.mark.asyncio
async def test_tasks_crud_trash_and_restore(call):
    created = (await call("create_item", module="tasks", fields_json=fields(title="Rendre TP", priority="Urgent", course="Réseaux")))["created"]
    task_id = created["id"]
    assert created["priority"] == "Urgent"

    updated = (await call("update_item", module="tasks", id=task_id, fields_json=fields(done=True)))["updated"]
    assert updated["done"] is True

    listing = await call("read_module", module="tasks", filter=None, include_deleted=None, limit=None)
    assert [t["id"] for t in listing["items"]] == [task_id]
    details = await call("read_details", module="tasks", id=task_id)
    assert details["item"]["title"] == "Rendre TP"

    deleted = await call("delete_item", module="tasks", ids=[task_id], permanent=None)
    assert deleted["moved_to_trash"] == [task_id]
    trash = await call("read_module", module="trash", filter=None, include_deleted=None, limit=None)
    assert [t["id"] for t in trash["trash"]["tasks"]] == [task_id]

    restored = await call("restore_item", module="tasks", ids=[task_id])
    assert restored["restored"] == [task_id]


@pytest.mark.asyncio
async def test_invalid_fields_are_rejected(call):
    with pytest.raises(ToolError) as error:
        await call("create_item", module="tasks", fields_json=fields(priority="Urgent"))
    assert "title" in str(error.value)
    with pytest.raises(ToolError):
        await call("create_item", module="tasks", fields_json=fields(title="x", priority="Énorme"))
    with pytest.raises(ToolError):
        await call("create_item", module="tasks", fields_json="pas du json")


@pytest.mark.asyncio
async def test_association_events_crud(call):
    created = (await call("create_item", module="association_events", fields_json=fields(
        title="Soirée BDE", association="BDE", event_date="2030-01-10", category="Soirée", source_email_uid=105,
    )))["created"]
    assert created["event_date"] == "2030-01-10"
    updated = (await call("update_item", module="association_events", id=created["id"], fields_json=fields(in_planning=True)))["updated"]
    assert updated["in_planning"] is True


@pytest.mark.asyncio
async def test_permanent_delete_requires_user_confirmation(registry, call, owner, store):
    task_id = (await call("create_item", module="tasks", fields_json=fields(title="À purger")))["created"]["id"]
    pending = await call("delete_item", module="tasks", ids=[task_id], permanent=True)
    assert pending["status"] == "confirmation_required" and pending["executed"] is False
    assert store.get_row("agent_tasks", owner, task_id) is not None  # nothing done yet
    assert registry.run.confirmations[0]["id"] == pending["confirmation_id"]

    action = store.resolve_pending(owner, pending["confirmation_id"], "confirmed")
    result = await registry.execute_confirmed(action, ToolContext(owner_id=owner))
    assert result["deleted_permanently"] == [task_id]
    assert store.get_row("agent_tasks", owner, task_id) is None
    assert store.resolve_pending(owner, pending["confirmation_id"], "confirmed") is None  # single use


@pytest.mark.asyncio
async def test_bulk_delete_over_threshold_requires_confirmation(call):
    ids = [(await call("create_item", module="tasks", fields_json=fields(title=f"t{i}")))["created"]["id"] for i in range(21)]
    result = await call("delete_item", module="tasks", ids=ids, permanent=None)
    assert result["status"] == "confirmation_required"


@pytest.mark.asyncio
async def test_categories_tree_create_update_delete_restore(call):
    tree = (await call("list_categories"))["categories"]
    assert {c["slug"] for c in tree} >= {"stage", "departement", "association", "urgence", "cours", "autre"}

    sub = (await call("manage_categories", operation="create", slug=None, name="Factures", parent_slug="autre",
                      color="amber", description=None, reassign_to=None))["created"]
    assert sub["slug"] == "autre-factures" and sub["parent_slug"] == "autre"
    with pytest.raises(ToolError):
        await call("manage_categories", operation="create", slug=None, name="Factures", parent_slug="autre",
                   color=None, description=None, reassign_to=None)

    await call("classify_emails", assignments=[{"uid": 104, "category_slug": "autre-factures"}])
    renamed = (await call("manage_categories", operation="update", slug="autre-factures", name="Factures & reçus",
                          parent_slug=None, color=None, description=None, reassign_to=None))["updated"]
    assert renamed["name"] == "Factures & reçus"

    deleted = await call("manage_categories", operation="delete", slug="autre-factures", name=None,
                         parent_slug=None, color=None, description=None, reassign_to=None)
    assert deleted["emails_reassigned_to"] == "autre" and deleted["emails_moved"] == 1
    restored = await call("manage_categories", operation="restore", slug="autre-factures", name=None,
                          parent_slug=None, color=None, description=None, reassign_to=None)
    assert restored["restored"] == "autre-factures"

    with pytest.raises(ToolError) as error:
        await call("manage_categories", operation="delete", slug="stage", name=None, parent_slug=None,
                   color=None, description=None, reassign_to=None)
    assert error.value.code == "forbidden"


@pytest.mark.asyncio
async def test_search_and_read_emails(call):
    found = await call("search_emails", query="réunion", sender=None, subject=None, since=None, before=None,
                       unread_only=None, unanswered_only=None, flagged_only=None, category_slug=None,
                       unclassified_only=None, priority=None, label=None, needs_reply=None, status=None, limit=None)
    assert {e["uid"] for e in found["emails"]} == {102, 103}

    read = await call("read_email", uids=[102], max_chars=None, include_thread=True)
    email = read["emails"][0]
    assert email["text"].startswith("Merci de confirmer")
    assert email["attachments"][0]["filename"] == "ordre-du-jour.pdf"
    assert {t["uid"] for t in read["thread"]} == {102, 103}

    with pytest.raises(ToolError):
        await call("read_email", uids=[999], max_chars=None, include_thread=None)


def _search(**overrides):
    base = dict(query=None, sender=None, subject=None, since=None, before=None, unread_only=None,
                unanswered_only=None, flagged_only=None, category_slug=None, unclassified_only=None,
                priority=None, label=None, needs_reply=None, status=None, limit=None)
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_classify_filter_archive_trash_restore_emails(call):
    await call("manage_categories", operation="create", slug=None, name="Projet P2I", parent_slug="cours",
               color=None, description=None, reassign_to=None)
    result = await call("classify_emails", assignments=[
        {"uid": 102, "category_slug": "cours-projet-p2i", "priority": "haute", "needs_reply": True, "add_labels": ["projet"]},
        {"uid": 104, "category_slug": "autre", "is_spam": True, "kind": "commercial"},
        {"uid": 999, "category_slug": "cours"},
        {"uid": 101, "category_slug": "inexistante"},
    ])
    assert result["updated"] == 2 and len(result["errors"]) == 2

    in_cours = await call("search_emails", **_search(category_slug="cours"))
    assert [e["uid"] for e in in_cours["emails"]] == [102]  # sub-category included
    assert in_cours["emails"][0]["root_category"] == "cours"
    assert (await call("search_emails", **_search(needs_reply=True)))["emails"][0]["uid"] == 102
    unclassified = {e["uid"] for e in (await call("search_emails", **_search(unclassified_only=True)))["emails"]}
    assert 102 not in unclassified and 101 in unclassified

    await call("archive_email", uids=[102], archive=None)
    assert 102 not in {e["uid"] for e in (await call("search_emails", **_search()))["emails"]}
    assert [e["uid"] for e in (await call("search_emails", **_search(status="archived")))["emails"]] == [102]

    await call("delete_item", module="emails", ids=[104], permanent=None)
    assert [e["uid"] for e in (await call("search_emails", **_search(status="trash")))["emails"]] == [104]
    await call("restore_item", module="emails", ids=[104, 102])
    inbox = {e["uid"] for e in (await call("search_emails", **_search()))["emails"]}
    assert {102, 104} <= inbox

    meta = await call("update_item", module="emails", id=101, fields_json=fields(priority="urgente", labels=["stage"]))
    assert meta["emails"][0]["priority"] == "urgente"


@pytest.mark.asyncio
async def test_send_email_only_creates_a_draft(call):
    result = await call("send_email", to_address="prof.dupont@insa-lyon.fr", subject="Re: Réunion",
                        body="Je serai présente.", cc_address=None, in_reply_to_uid=102)
    assert result["sent"] is False
    drafts = await call("read_module", module="email_drafts", filter=None, include_deleted=None, limit=None)
    assert drafts["items"][0]["in_reply_to_uid"] == 102


@pytest.mark.asyncio
async def test_search_global_dashboard_statistics(call, calendar, owner):
    now = dt.datetime.now(TZ)
    calendar.create_event(owner, {"title": "Réunion P2I", "start_at": now + dt.timedelta(hours=1), "end_at": now + dt.timedelta(hours=2), "description": "", "location": ""})
    await call("create_item", module="tasks", fields_json=fields(title="Préparer réunion P2I"))

    found = await call("search_global", query="réunion", limit=None)
    assert found["tasks"] and found["calendar_events"] and found["emails"]

    dashboard = await call("read_dashboard")
    assert dashboard["emails"]["mailbox"]["total"] == len(MAILBOX)
    assert dashboard["tasks"]["pending"][0]["title"] == "Préparer réunion P2I"

    stats = await call("get_statistics", module=None)
    assert stats["tasks"]["total"] == 1 and stats["calendar_events"]["next_7_days"] == 1


@pytest.mark.asyncio
async def test_analyses(call):
    await call("create_item", module="tasks", fields_json=fields(title="Sans détails"))
    await call("create_item", module="tasks", fields_json=fields(title="Sans détails", priority="Urgent", done=True))

    missing = await call("analyze_data", analysis="missing_information")
    assert any(i["module"] == "tasks" and "instructions" in i["missing"] for i in missing["issues"])
    issues = (await call("analyze_data", analysis="inconsistencies"))["issues"]
    assert any("Doublon" in i["issue"] for i in issues) and any("Urgent" in i["issue"] for i in issues)

    duplicates = await call("analyze_data", analysis="email_duplicates")
    assert [sorted(e["uid"] for e in g) for g in duplicates["exact_duplicates"]] == [[105, 106]]

    unanswered = await call("analyze_data", analysis="unanswered_emails")
    uids = {e["uid"] for e in unanswered["likely_need_reply"]}
    assert 104 not in uids and 107 not in uids and 102 in uids  # no noreply, no answered

    for analysis in ("overview", "pending_items", "upcoming_deadlines"):
        assert await call("analyze_data", analysis=analysis)


@pytest.mark.asyncio
async def test_navigation_permissions_and_history(registry, call, store, calendar, owner):
    nav = await call("navigate_interface", module="emails", item_id=102)
    assert nav["url"] == "/?view=emails&email=102"
    assert registry.run.navigation == {"url": "/?view=emails&email=102", "label": "Mes emails"}

    perms = await call("manage_permissions", tool_name="calendar_delete_event")
    assert perms["tool"]["requires_confirmation"] is True

    read_only = make_registry(store, calendar, PermissionPolicy(allow_write=False))
    with pytest.raises(ToolError) as error:
        await read_only.execute("create_item", {"module": "tasks", "fields_json": fields(title="x")}, ToolContext(owner_id=owner))
    assert error.value.code == "permission_denied"

    outcomes = [h["outcome"] for h in (await call("get_action_history", limit=None))["history"]]
    assert "refused" in outcomes


@pytest.mark.asyncio
async def test_calendar_tools_are_reused_and_delete_is_confirmed(registry, call, calendar, owner, store):
    now = dt.datetime.now(TZ)
    event = await call("calendar_create_event", title="Révision", start_at=(now + dt.timedelta(days=1)).isoformat(),
                       end_at=(now + dt.timedelta(days=1, hours=1)).isoformat(), description="", location="")
    pending = await call("calendar_delete_event", event_id=event["id"])
    assert pending["status"] == "confirmation_required"
    assert calendar.get_event(owner, event["id"]) is not None
    action = store.resolve_pending(owner, pending["confirmation_id"], "confirmed")
    assert (await registry.execute_confirmed(action, ToolContext(owner_id=owner)))["deleted"] is True
    assert calendar.get_event(owner, event["id"]) is None


@pytest.mark.asyncio
async def test_owner_isolation(store, calendar, call, owner):
    await call("create_item", module="tasks", fields_json=fields(title="Privée"))
    other = make_registry(store, calendar)
    other_owner = owner + 1
    try:
        listing = await other.execute("read_module", {"module": "tasks", "filter": None, "include_deleted": None, "limit": None}, ToolContext(owner_id=other_owner))
        assert listing["items"] == []
    finally:
        with closing(store._connect()) as connection:  # noqa: SLF001
            for table in AGENT_TABLES:
                connection.execute(f"DELETE FROM {table} WHERE owner_id = %s", (other_owner,))
            connection.commit()


# ------------------------------------------------------- full scenarios


@dataclass
class FunctionCall:
    name: str
    arguments: str
    call_id: str
    type: str = "function_call"


@dataclass
class FakeResponse:
    output: list
    output_text: str = ""


class ScriptedModel:
    """Plays a fixed sequence of tool calls, checking each tool output."""

    def __init__(self, steps, final_text):
        self.steps = list(steps)
        self.final_text = final_text
        self.outputs: list[dict] = []
        self.tool_names: list[list[str]] = []

    @property
    def responses(self):
        return self

    async def create(self, **kwargs):
        self.tool_names.append([t["name"] for t in kwargs["tools"]])
        for item in kwargs["input"]:
            if isinstance(item, dict) and item.get("type") == "function_call_output":
                self.outputs.append(json.loads(item["output"]))
        # keep only outputs of the last round
        if not self.steps:
            return FakeResponse(output=[], output_text=self.final_text)
        calls = self.steps.pop(0)
        return FakeResponse(output=[
            FunctionCall(name=name, arguments=json.dumps(args), call_id=f"c{len(self.steps)}-{i}")
            for i, (name, args) in enumerate(calls)
        ])


def _agent(model, registry):
    settings = Settings.from_environment()
    object.__setattr__(settings, "assistant_max_rounds", 25)
    return AgentAssistant(model, registry, settings)


@pytest.mark.asyncio
async def test_scenario_organise_mailbox(registry, owner, store):
    model = ScriptedModel(
        [
            [("list_categories", {})],
            [("search_emails", _search(unclassified_only=True, limit=50))],
            [("read_email", {"uids": [102, 104], "max_chars": None, "include_thread": None})],
            [("manage_categories", {"operation": "create", "slug": None, "name": "Projet P2I", "parent_slug": "cours", "color": None, "description": None, "reassign_to": None})],
            [("classify_emails", {"assignments": [
                {"uid": 101, "category_slug": "stage", "priority": "haute", "kind": "professionnel"},
                {"uid": 102, "category_slug": "cours-projet-p2i", "needs_reply": True, "priority": "haute"},
                {"uid": 103, "category_slug": "cours-projet-p2i"},
                {"uid": 104, "category_slug": "autre", "is_spam": True, "kind": "commercial"},
                {"uid": 105, "category_slug": "association"},
                {"uid": 106, "category_slug": "association"},
                {"uid": 107, "category_slug": "urgence", "priority": "urgente"},
            ]})],
            [("get_statistics", {"module": "emails"})],
        ],
        "J'ai classé 7 emails et créé la sous-catégorie Projet P2I.",
    )
    result = await _agent(model, registry).chat([{"role": "user", "content": "Organise toute ma boîte mail"}], ToolContext(owner_id=owner))
    assert result.text.startswith("J'ai classé 7 emails")
    assert "error" not in json.dumps(model.outputs[-1])
    stats = store.email_meta_stats(owner)
    assert stats["classified"] == 7 and stats["spam"] == 1 and stats["needs_reply"] == 1
    assert stats["by_category"]["cours-projet-p2i"] == 2


@pytest.mark.asyncio
async def test_scenario_multi_module_with_confirmation_and_failure(registry, owner, store):
    model = ScriptedModel(
        [
            [("analyze_data", {"analysis": "email_duplicates"})],
            [("delete_item", {"module": "emails", "ids": [106], "permanent": None}),
             ("create_item", {"module": "association_events", "fields_json": fields(title="Soirée BDE", source_email_uid=105, category="Soirée")}),
             ("create_item", {"module": "tasks", "fields_json": fields(title="Confirmer présence réunion P2I", priority="Urgent")})],
            [("delete_item", {"module": "tasks", "ids": [1], "permanent": True}),
             ("read_details", {"module": "tasks", "id": 999999})],
        ],
        "Doublon mis à la corbeille, événement et tâche créés. Suppression définitive en attente de ta confirmation.",
    )
    agent = _agent(model, registry)
    await agent.chat([{"role": "user", "content": "Supprime les doublons et prépare la soirée BDE"}], ToolContext(owner_id=owner))
    statuses = {e["uid"]: e["status"] for e in store.emails_by_status(owner, "trash")}
    assert statuses == {106: "trash"}
    assert store.list_rows("agent_association_events", owner)[0]["source_email_uid"] == 105
    last = model.outputs[-2:]
    assert last[0]["status"] == "confirmation_required"
    assert "error" in last[1]  # the failure is reported to the model, not hidden
    assert len(registry.run.confirmations) == 1
    outcomes = {h["outcome"] for h in store.history(owner)}
    assert {"success", "pending_confirmation", "error"} <= outcomes


def test_http_endpoints_confirm_cancel_and_chat(store, owner):
    from fastapi.testclient import TestClient

    from app.api.routes.agent import get_agent_store, get_mail_reader
    from app.api.routes.assistant import get_assistant
    from app.api.routes.calendar import get_repository
    from app.main import app

    repository = InMemoryEventRepository()
    app.dependency_overrides[get_agent_store] = lambda: store
    app.dependency_overrides[get_mail_reader] = lambda: FakeMail()
    app.dependency_overrides[get_repository] = lambda: repository
    client = TestClient(app)
    headers = {"X-Owner-ID": str(owner)}
    try:
        tools = client.get("/api/agent/tools", headers=headers).json()
        assert {t["name"] for t in tools} == EXPECTED_TOOLS

        task = client.post("/api/agent/tasks", headers=headers, json={"title": "Via REST"}).json()
        assert client.patch(f"/api/agent/tasks/{task['id']}", headers=headers, json={"done": True}).json()["done"] is True
        assert client.delete(f"/api/agent/tasks/{task['id']}", headers=headers).status_code == 204
        assert client.post(f"/api/agent/tasks/{task['id']}/restore", headers=headers).status_code == 200

        pending = client.post("/api/agent/tools/delete_item", headers=headers,
                              json={"arguments": {"module": "tasks", "ids": [task["id"]], "permanent": True}}).json()
        assert [p["id"] for p in client.get("/api/agent/actions/pending", headers=headers).json()] == [pending["confirmation_id"]]
        assert client.post(f"/api/agent/actions/{pending['confirmation_id']}/cancel", headers=headers).json()["cancelled"]
        assert client.post(f"/api/agent/actions/{pending['confirmation_id']}/confirm", headers=headers).status_code == 404
        assert client.get("/api/agent/tasks", headers=headers).json()[0]["id"] == task["id"]

        pending = client.post("/api/agent/tools/delete_item", headers=headers,
                              json={"arguments": {"module": "tasks", "ids": [task["id"]], "permanent": True}}).json()
        confirmed = client.post(f"/api/agent/actions/{pending['confirmation_id']}/confirm", headers=headers).json()
        assert confirmed["executed"] and confirmed["result"]["deleted_permanently"] == [task["id"]]
        assert client.get("/api/agent/tasks", headers=headers).json() == []

        overlay = client.get("/api/agent/emails/overlay", headers=headers).json()
        assert len(overlay["categories"]) == 6

        other = {"X-Owner-ID": str(owner + 7)}
        assert client.post(f"/api/agent/actions/{pending['confirmation_id']}/confirm", headers=other).status_code == 404

        model = ScriptedModel(
            [[("navigate_interface", {"module": "tasks", "item_id": None}),
              ("delete_item", {"module": "calendar_events", "ids": [1], "permanent": None})]],
            "Voici la page des tâches ; la suppression attend ta confirmation.",
        )

        def assistant_override():
            from app.api.routes.agent import get_agent_registry  # noqa: F401
            registry = create_agent_registry(store, FakeMail(), CalendarService(repository), TZ, PermissionPolicy())
            return _agent(model, registry)

        app.dependency_overrides[get_assistant] = assistant_override
        response = client.post("/api/ai/chat", headers=headers, json={"message": "Ouvre mes tâches et supprime l'événement 1"}).json()
        assert response["navigation"] == {"url": "/?view=tasks", "label": "Mes tâches"}
        assert response["confirmations"][0]["tool"] == "delete_item"
        assert response["tool_calls"] == ["navigate_interface", "delete_item"]
    finally:
        app.dependency_overrides.clear()
