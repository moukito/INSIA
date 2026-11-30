"""Automatic task creation from emails: rules, de-duplication, tools, API."""

from __future__ import annotations

import datetime as dt

import pytest

from app.agent import PermissionPolicy, create_agent_registry
from app.agent.email_tasks import EmailTaskWatcher, ProposedTask, TaskAnalysis, looks_like_task_email, similar_titles
from app.ai import ToolContext
from app.services import CalendarService

from .test_agent import DATABASE_URL, TZ, FakeMail, _mail, owner, store  # noqa: F401 - fixtures
from .test_calendar import InMemoryEventRepository

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL not set")

NOW = dt.datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


def due(day, hour=23, minute=59):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ).isoformat()


class ScriptedTasks:
    def __init__(self, analyses):
        self.analyses = analyses
        self.calls = []

    async def analyze(self, email, context):
        self.calls.append(email.uid)
        return self.analyses[email.uid]


def found(*tasks, concerns="yes"):
    return TaskAnalysis(has_tasks=True, concerns_user=concerns, tasks=list(tasks))


@pytest.fixture(autouse=True)
def watch_started_before_test_emails(store, owner):
    """The test emails "arrive" after the watch was activated (cursor at 0)."""
    store.query("INSERT INTO agent_task_cursor (owner_id, last_uid) VALUES (%s, 0) ON CONFLICT DO NOTHING", (owner,))

def task(title, due_at=None, **kwargs):
    values = {"kind": "assignment", "title": title, "instructions": "Déposer le PDF sur Moodle.", "due_at": due_at,
              "priority": "Normal", "course": "Réseaux", "estimated_time": "2h00", "confidence": 0.9, "evidence": "à rendre"}
    values.update(kwargs)
    return ProposedTask(**values)


def mail(uid, subject, body, **kwargs):
    email = _mail(uid, subject, "prof.reseaux@insa-lyon.fr", body, **kwargs)
    email.date = (NOW - dt.timedelta(hours=3)).isoformat()
    return email


def watcher_for(store, emails, analyses):
    analyzer = ScriptedTasks(analyses)
    return EmailTaskWatcher(store, FakeMail(emails), analyzer, TZ, clock=lambda: NOW), analyzer


def test_prefilter_and_title_similarity():
    assert looks_like_task_email("Compte rendu de TP à rendre", "prof@insa-lyon.fr", "")
    assert looks_like_task_email("Info", "scolarite@insa-lyon.fr", "Merci de remplir le formulaire avant vendredi")
    assert not looks_like_task_email("[NEWS] Offres", "hellowork@x.fr", "projet rapport")
    assert not looks_like_task_email("Bonjour", "ami@gmail.com", "On se voit ce soir ?")
    assert similar_titles("Rendre le rapport de TP Réseaux", "Rendre rapport TP réseaux (sockets)")
    assert not similar_titles("Rendre le rapport de TP Réseaux", "S'inscrire aux examens")


@pytest.mark.asyncio
async def test_task_created_with_source_deadline_and_urgency(store, owner):
    emails = [mail(1, "TP Réseaux à rendre", "Le compte rendu est à rendre jeudi 23h59 sur Moodle.")]
    watcher, _ = watcher_for(store, emails, {1: found(task("Rendre le compte rendu de TP Réseaux", due(2)))})
    result = await watcher.scan(owner)
    assert result["by_status"] == {"created": 1}
    created = store.list_rows("agent_tasks", owner)[0]
    assert created["title"] == "Rendre le compte rendu de TP Réseaux"
    assert created["source_email_uid"] == 1
    assert created["priority"] == "Urgent"  # deadline < 48 h
    assert created["due"].startswith("mer. 2 déc.")
    assert "Source : email « TP Réseaux à rendre »" in created["instructions"]
    detection = watcher.detections(owner)[0]
    assert detection["task_id"] == created["id"] and detection["seen_at"] is None


@pytest.mark.asyncio
async def test_no_duplicates_from_reminders_forwards_or_rescans(store, owner):
    body = "Le rapport de projet est à rendre le 10 décembre."
    emails = [
        mail(11, "Rapport de projet", body),
        mail(12, "TR: Rapport de projet", body, message_id="<fwd@x>"),  # forwarded copy: same content
        mail(13, "Rappel : rapport de projet", "Rappel, le rapport est à rendre le 10 décembre !"),  # reminder
    ]
    analyses = {
        11: found(task("Rendre le rapport de projet", due(10))),
        13: found(task("Rendre le rapport du projet", due(10))),
    }
    watcher, analyzer = watcher_for(store, emails, analyses)
    await watcher.scan(owner)
    assert analyzer.calls == [11, 13]
    assert {d["email_uid"]: d["status"] for d in watcher.detections(owner)} == {11: "created", 13: "duplicate"}
    assert len(store.list_rows("agent_tasks", owner)) == 1
    assert (await watcher.scan(owner))["emails_examined"] == 0


@pytest.mark.asyncio
async def test_optional_other_group_past_and_uncertain_cases(store, owner):
    emails = [mail(i, f"Projet {i}", "rapport à rendre") for i in (21, 22, 23, 24, 25, 26)]
    analyses = {
        21: found(task("Participer à l'atelier", due(5), required=False)),
        22: found(task("Rendre le TP", due(5)), concerns="no"),
        23: found(task("Rendre le TP d'hier", due(1, 8))),  # already past at NOW
        24: found(task("Rendre le TP de signal", due(6), confidence=0.4)),
        25: found(task("Remplir le formulaire", due(7)), concerns="unknown"),
        26: found(task("Envoyer le dossier", due(8), ambiguity="Destinataire du dossier non précisé")),
    }
    watcher, _ = watcher_for(store, emails, analyses)
    await watcher.scan(owner)
    statuses = {d["email_uid"]: d["status"] for d in watcher.detections(owner)}
    assert statuses == {21: "ignored", 22: "ignored", 23: "ignored", 24: "needs_confirmation", 25: "needs_confirmation", 26: "needs_confirmation"}
    assert store.list_rows("agent_tasks", owner) == []
    pending_ids = {p["id"] for p in store.pending(owner)}
    assert all(d["pending_action_id"] in pending_ids for d in watcher.detections(owner, status="needs_confirmation"))


@pytest.mark.asyncio
async def test_multiple_tasks_in_one_email_and_non_task_mail(store, owner):
    emails = [
        mail(31, "Inscription et convention de stage", "Inscrivez-vous avant le 5 et déposez la convention signée avant le 12."),
        mail(32, "Photos de la soirée", "Merci à tous pour hier soir !"),
    ]
    analyses = {31: found(task("S'inscrire au stage", due(5), kind="registration"), task("Déposer la convention de stage signée", due(12), kind="signature"))}
    watcher, analyzer = watcher_for(store, emails, analyses)
    await watcher.scan(owner)
    assert analyzer.calls == [31]  # non-task mail never sent to the model
    assert sorted(t["title"] for t in store.list_rows("agent_tasks", owner)) == ["Déposer la convention de stage signée", "S'inscrire au stage"]


@pytest.mark.asyncio
async def test_agent_tools_confirm_and_dismiss(store, owner):
    emails = [mail(41, "TP signal", "TP à rendre"), mail(42, "Formulaire", "formulaire à remplir")]
    analyzer = ScriptedTasks({
        41: found(task("Rendre le TP de signal", due(6), confidence=0.4)),
        42: found(task("Remplir le formulaire de mobilité", due(9)), concerns="unknown"),
    })
    registry = create_agent_registry(store, FakeMail(emails), CalendarService(InMemoryEventRepository()), TZ,
                                     PermissionPolicy(), task_analyzer=analyzer)
    registry.task_watcher.clock = lambda: NOW
    ctx = ToolContext(owner_id=owner)

    scan = await registry.execute("scan_email_tasks", {"days": None}, ctx)
    assert scan["by_status"] == {"needs_confirmation": 2}
    listing = await registry.execute("list_email_tasks", {"status": "needs_confirmation", "unseen_only": None, "limit": None}, ctx)
    first, second = sorted(listing["detections"], key=lambda d: d["email_uid"])

    asked = await registry.execute("create_task_from_email", {"detection_id": first["id"]}, ctx)
    assert asked["status"] == "confirmation_required"  # the model cannot create it alone
    action = store.resolve_pending(owner, first["pending_action_id"], "confirmed")
    result = await registry.execute_confirmed(action, ctx)
    assert result["detection"]["status"] == "created"
    assert store.list_rows("agent_tasks", owner)[0]["title"] == "Rendre le TP de signal"

    dismissed = await registry.execute("dismiss_email_task", {"detection_id": second["id"]}, ctx)
    assert dismissed["detection"]["status"] == "dismissed"
    assert second["pending_action_id"] not in {p["id"] for p in store.pending(owner)}


def test_email_task_endpoints(store, owner):
    from fastapi.testclient import TestClient

    from app.api.routes.agent import get_agent_store, get_mail_reader, get_task_analyzer
    from app.api.routes.calendar import get_repository
    from app.main import app

    emails = [mail(51, "Projet à rendre", "Le rapport est à rendre le 20 décembre.")]
    emails[0].date = dt.datetime.now(TZ).isoformat()
    analyzer = ScriptedTasks({51: found(task("Rendre le rapport", (dt.datetime.now(TZ) + dt.timedelta(days=10)).isoformat()))})
    app.dependency_overrides[get_agent_store] = lambda: store
    app.dependency_overrides[get_mail_reader] = lambda: FakeMail(emails)
    app.dependency_overrides[get_task_analyzer] = lambda: analyzer
    app.dependency_overrides[get_repository] = lambda: InMemoryEventRepository()
    client = TestClient(app)
    headers = {"X-Owner-ID": str(owner)}
    try:
        assert client.post("/api/agent/email-tasks/scan", headers=headers).json()["by_status"] == {"created": 1}
        unseen = client.get("/api/agent/email-tasks?unseen=true", headers=headers).json()
        assert len(unseen) == 1 and unseen[0]["label"] == "Devoir / rendu"
        assert client.get("/api/agent/tasks", headers=headers).json()[0]["source_email_uid"] == 51
        assert client.post("/api/agent/email-tasks/seen", headers=headers, json={"ids": [unseen[0]["id"]]}).json()["marked"] == 1
        assert client.get("/api/agent/email-tasks?unseen=true", headers=headers).json() == []
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_first_scan_only_watches_emails_arriving_afterwards(store, owner):
    store.query("DELETE FROM agent_task_cursor WHERE owner_id = %s", (owner,))
    emails = [mail(81, "TP Réseaux à rendre", "Le compte rendu est à rendre jeudi.")]
    watcher, analyzer = watcher_for(store, emails, {})
    assert (await watcher.scan(owner))["emails_examined"] == 0
    assert watcher._cursor(owner) == 81  # noqa: SLF001
