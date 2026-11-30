"""Course-change detection: decision rules, application, reconciliation, tools.

Uses the TEST_DATABASE_URL database and a scripted analyzer (no OpenAI call).
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from app.agent import PermissionPolicy, create_agent_registry
from app.agent.schedule_changes import (
    CANCELLED_PREFIX, EmailAnalysis, ProposedChange, ScheduleWatcher, looks_like_schedule_email,
)
from app.ai import ToolContext
from app.models import Event
from app.services import CalendarService

from .test_agent import DATABASE_URL, TZ, FakeMail, _mail, owner, store  # noqa: F401 - fixtures
from .test_calendar import InMemoryEventRepository

pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL not set")

NOW = dt.datetime(2026, 12, 1, 9, 0, tzinfo=TZ)  # Tuesday


@pytest.fixture(autouse=True)
def watch_started_before_test_emails(store, owner):
    """The test emails "arrive" after the watch was activated (cursor at 0)."""
    store.query("INSERT INTO agent_mail_cursor (owner_id, last_uid) VALUES (%s, 0) ON CONFLICT DO NOTHING", (owner,))


def at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


class ScriptedAnalyzer:
    def __init__(self, analyses: dict[int, EmailAnalysis]) -> None:
        self.analyses = analyses
        self.calls: list[int] = []

    async def analyze(self, email, events, context):
        self.calls.append(email.uid)
        return self.analyses[email.uid]


def confirmed(*changes: ProposedChange, concerns="yes", status="confirmed", contradictions=None) -> EmailAnalysis:
    return EmailAnalysis(
        is_schedule_change=True, announcement_status=status, concerns_user=concerns,
        audience="5TC", contradictions=contradictions, changes=list(changes),
    )


@pytest.fixture
def planning(owner):
    repository = InMemoryEventRepository()
    calendar = CalendarService(repository)

    def course(uid, title, start, end, location="Amphi Émilie du Châtelet", course_name=None):
        event = Event(None, owner, uid, "tc-net", course_name or title, "CM", title, start, end, location, "Enseignant : M. Martin")
        return repository.get(owner, repository.add(event))

    events = {
        "reseaux": course("ics-reseaux", "Réseaux", at(2, 8), at(2, 10)),
        "reseaux_td_a": course("ics-td-a", "TD Signal", at(3, 14), at(3, 16), "Salle 101", "Signal"),
        "reseaux_td_b": course("ics-td-b", "TD Signal", at(3, 16), at(3, 18), "Salle 102", "Signal"),
        "maths": course("ics-maths", "Mathématiques", at(4, 10), at(4, 12)),
        "past": course("ics-past", "Probabilités", at(1, 7), at(1, 8)),
    }
    return repository, calendar, events


def watcher_for(store, calendar, emails, analyses):
    analyzer = ScriptedAnalyzer(analyses)
    watcher = ScheduleWatcher(store, FakeMail(emails), calendar, analyzer, TZ, clock=lambda: NOW)
    return watcher, analyzer


def mail(uid, subject, body, **kwargs):
    email = _mail(uid, subject, "secretariat-tc@insa-lyon.fr", body, **kwargs)
    email.date = (NOW - dt.timedelta(hours=2)).isoformat()
    return email


# ------------------------------------------------------------------ rules


def test_prefilter_only_skips_obvious_non_schedule_mail():
    assert looks_like_schedule_email("Annulation du CM de réseaux", "prof@insa-lyon.fr", "")
    assert looks_like_schedule_email("Info", "x@insa-lyon.fr", "La séance de TD aura lieu en distanciel")
    assert not looks_like_schedule_email("[NEWS] 10 offres", "hellowork@x.fr", "cours de cuisine")
    assert not looks_like_schedule_email("Facture", "edf@x.fr", "Votre facture est disponible")


@pytest.mark.asyncio
async def test_cancellation_is_applied_traced_and_never_duplicated(store, owner, planning):
    _, calendar, events = planning
    target = events["reseaux"]
    emails = [
        mail(1, "Annulation CM Réseaux mercredi", "Le CM de réseaux de mercredi 8h est annulé."),
        mail(2, "TR: Annulation CM Réseaux mercredi", "Le CM de réseaux de mercredi 8h est annulé.", message_id="<other@x>"),
        mail(3, "Annulation CM Réseaux mercredi", "Le CM de réseaux de mercredi 8h est annulé.", message_id="<1@test>"),
    ]
    change = ProposedChange("cancellation", "Réseaux", [target.id], at(2, 8).isoformat(), confidence=0.95, evidence="est annulé")
    watcher, analyzer = watcher_for(store, calendar, emails, {1: confirmed(change)})

    result = await watcher.scan(owner)
    assert result["by_status"] == {"applied": 1}
    assert analyzer.calls == [1]  # forwarded copy (same body) and same Message-ID are skipped
    updated = calendar.get_event(owner, target.id)
    assert updated.title == CANCELLED_PREFIX + "Réseaux"
    assert "[INSIA]" in updated.description and "Enseignant : M. Martin" in updated.description
    record = watcher.changes(owner)[0]
    assert record["before"]["title"] == "Réseaux" and record["after"]["title"].startswith(CANCELLED_PREFIX)

    assert (await watcher.scan(owner))["emails_examined"] == 0  # cursor: nothing processed twice


@pytest.mark.asyncio
async def test_proposals_other_groups_low_confidence_and_past_courses(store, owner, planning):
    _, calendar, events = planning
    emails = [mail(i, f"Cours {i}", "Le cours de réseaux est déplacé") for i in (11, 12, 13, 14)]
    move = lambda conf=0.95: ProposedChange("time_change", "Réseaux", [events["reseaux"].id], new_start=at(2, 10).isoformat(), new_end=at(2, 12).isoformat(), confidence=conf)  # noqa: E731
    analyses = {
        11: confirmed(move(), status="proposal"),
        12: confirmed(move(), concerns="no"),
        13: confirmed(move(conf=0.4)),
        14: confirmed(ProposedChange("cancellation", "Probabilités", [events["past"].id], confidence=0.99)),
    }
    watcher, _ = watcher_for(store, calendar, emails, analyses)
    await watcher.scan(owner)
    statuses = {r["email_uid"]: r["status"] for r in watcher.changes(owner)}
    assert statuses == {11: "ignored", 12: "ignored", 13: "needs_confirmation", 14: "ignored"}
    assert calendar.get_event(owner, events["reseaux"].id).start_at == at(2, 8)  # untouched


@pytest.mark.asyncio
async def test_ambiguous_match_waits_for_user_choice_then_applies(store, owner, planning):
    _, calendar, events = planning
    a, b = events["reseaux_td_a"], events["reseaux_td_b"]
    change = ProposedChange("room_change", "TD Signal", [a.id, b.id], new_location="Salle 205", confidence=0.9,
                            ambiguity="Deux groupes de TD le même jour")
    watcher, _ = watcher_for(store, calendar, [mail(21, "Changement de salle TD", "TD de signal en salle 205")], {21: confirmed(change)})
    record = (await watcher.scan(owner))["changes"][0]
    assert record["status"] == "needs_confirmation" and len(record["candidates"]) == 2
    assert record["pending_action_id"] in {p["id"] for p in store.pending(owner)}
    assert calendar.get_event(owner, a.id).location == "Salle 101"

    applied = watcher.apply_change(owner, record["id"], event_id=b.id)
    assert applied["status"] == "applied"
    assert calendar.get_event(owner, b.id).location == "Salle 205"
    assert calendar.get_event(owner, a.id).location == "Salle 101"


@pytest.mark.asyncio
async def test_time_change_keeps_other_fields_and_room_change_only_location(store, owner, planning):
    _, calendar, events = planning
    maths, reseaux = events["maths"], events["reseaux"]
    analyses = {
        31: confirmed(ProposedChange("time_change", "Mathématiques", [maths.id], at(4, 10).isoformat(), at(4, 13).isoformat(), at(4, 15).isoformat(), confidence=0.9)),
        32: confirmed(ProposedChange("room_change", "Réseaux", [reseaux.id], new_location="Amphi Gaston Berger", confidence=0.9)),
    }
    watcher, _ = watcher_for(store, calendar, [mail(31, "Horaire maths", "cours de maths décalé à 13h"), mail(32, "Salle réseaux", "le cours de réseaux change de salle")], analyses)
    await watcher.scan(owner)
    m = calendar.get_event(owner, maths.id)
    assert (m.start_at, m.end_at, m.title, m.location) == (at(4, 13), at(4, 15), "Mathématiques", maths.location)
    r = calendar.get_event(owner, reseaux.id)
    assert (r.location, r.start_at, r.title) == ("Amphi Gaston Berger", reseaux.start_at, "Réseaux")


@pytest.mark.asyncio
async def test_reschedule_then_ics_sync_duplicate_is_removed_and_revert_restores(store, owner, planning):
    repository, calendar, events = planning
    maths = events["maths"]
    change = ProposedChange("reschedule", "Mathématiques", [maths.id], at(4, 10).isoformat(), at(9, 10).isoformat(), None, confidence=0.9)
    watcher, _ = watcher_for(store, calendar, [mail(41, "Report cours de maths", "Le cours est reporté au mercredi 9")], {41: confirmed(change)})
    record = (await watcher.scan(owner))["changes"][0]
    moved = calendar.get_event(owner, maths.id)
    assert moved.start_at == at(9, 10) and moved.end_at == at(9, 12)  # duration kept

    # The ICS sync re-imports the old slot (same UID, original start).
    repository.add(Event(None, owner, "ics-maths", "tc-net", "Mathématiques", "CM", "Mathématiques", at(4, 10), at(4, 12), "Amphi", ""))
    assert watcher.reconcile(owner) == {"reapplied": 0, "duplicates_removed": 1}
    assert [e.start_at for e in calendar.list_events(owner, None, None) if e.uid == "ics-maths"] == [at(9, 10)]

    reverted = watcher.revert_change(owner, record["id"])
    assert reverted["status"] == "reverted"
    assert calendar.get_event(owner, maths.id).start_at == at(4, 10)


@pytest.mark.asyncio
async def test_reconcile_reapplies_sync_revert_but_not_user_edit(store, owner, planning):
    _, calendar, events = planning
    reseaux = events["reseaux"]
    change = ProposedChange("room_change", "Réseaux", [reseaux.id], new_location="Salle 300", confidence=0.9)
    watcher, _ = watcher_for(store, calendar, [mail(51, "Salle réseaux", "cours de réseaux en salle 300")], {51: confirmed(change)})
    await watcher.scan(owner)
    calendar.update_event(owner, reseaux.id, {"location": reseaux.location, "description": reseaux.description})  # sync revert
    assert watcher.reconcile(owner)["reapplied"] == 1
    assert calendar.get_event(owner, reseaux.id).location == "Salle 300"
    calendar.update_event(owner, reseaux.id, {"location": "Salle choisie par moi"})  # user edit
    watcher.reconcile(owner)
    assert calendar.get_event(owner, reseaux.id).location == "Salle choisie par moi"


@pytest.mark.asyncio
async def test_extra_session_created_once(store, owner, planning):
    _, calendar, _ = planning
    extra = lambda: ProposedChange("extra_session", "Mathématiques", [], None, at(5, 14).isoformat(), at(5, 16).isoformat(), "Salle 12", confidence=0.9)  # noqa: E731
    emails = [mail(61, "Séance de rattrapage maths", "rattrapage vendredi 14h"), mail(62, "Rappel : rattrapage de maths vendredi", "N'oubliez pas le rattrapage vendredi 14h-16h salle 12")]
    watcher, _ = watcher_for(store, calendar, emails, {61: confirmed(extra()), 62: confirmed(extra())})
    await watcher.scan(owner)
    assert {r["email_uid"]: r["status"] for r in watcher.changes(owner)} == {61: "applied", 62: "already_up_to_date"}
    assert sum(1 for e in calendar.list_events(owner, None, None) if e.title == "Mathématiques" and e.start_at == at(5, 14)) == 1


@pytest.mark.asyncio
async def test_newer_email_wins_over_older_contradicting_one(store, owner, planning):
    _, calendar, events = planning
    reseaux = events["reseaux"]
    newer = mail(71, "Réseaux : salle 400", "finalement salle 400")
    older = mail(72, "Réseaux : salle 200", "cours de réseaux en salle 200")
    older.date = (NOW - dt.timedelta(days=2)).isoformat()  # older email, processed after
    watcher, _ = watcher_for(store, calendar, [newer, older], {
        71: confirmed(ProposedChange("room_change", "Réseaux", [reseaux.id], new_location="Salle 400", confidence=0.9)),
        72: confirmed(ProposedChange("room_change", "Réseaux", [reseaux.id], new_location="Salle 200", confidence=0.9)),
    })
    await watcher.scan(owner)
    assert {r["email_uid"]: r["status"] for r in watcher.changes(owner)} == {71: "applied", 72: "superseded"}
    assert calendar.get_event(owner, reseaux.id).location == "Salle 400"


@pytest.mark.asyncio
async def test_contradictions_and_unknown_group_need_confirmation(store, owner, planning):
    _, calendar, events = planning
    move = ProposedChange("room_change", "Réseaux", [events["reseaux"].id], new_location="Salle 9", confidence=0.95)
    watcher, _ = watcher_for(store, calendar, [mail(81, "Salle", "cours de réseaux salle 9 ou 10 ?"), mail(82, "Salle", "cours en salle 9 pour certains groupes")], {
        81: confirmed(move, contradictions="salle 9 puis salle 10"),
        82: confirmed(move, concerns="unknown"),
    })
    await watcher.scan(owner)
    assert {r["status"] for r in watcher.changes(owner)} == {"needs_confirmation"}


@pytest.mark.asyncio
async def test_empty_planning_keeps_emails_for_later(store, owner):
    calendar = CalendarService(InMemoryEventRepository())
    watcher, analyzer = watcher_for(store, calendar, [mail(95, "Annulation CM", "Le CM est annulé")], {})
    result = await watcher.scan(owner)
    assert result["skipped"] is True and analyzer.calls == []
    assert watcher._cursor(owner) == 0  # noqa: SLF001 - nothing consumed


@pytest.mark.asyncio
async def test_non_schedule_email_is_not_sent_to_the_model(store, owner, planning):
    _, calendar, _ = planning
    watcher, analyzer = watcher_for(store, calendar, [mail(91, "Votre facture", "Montant : 42 €")], {})
    await watcher.scan(owner)
    assert analyzer.calls == []


# ------------------------------------------------------- chatbot & API


@pytest.mark.asyncio
async def test_agent_tools_status_explain_list_and_confirm(store, owner, planning):
    _, calendar, events = planning
    reseaux, maths = events["reseaux"], events["maths"]
    emails = [mail(101, "Annulation réseaux", "Le CM de réseaux est annulé"), mail(102, "Maths : salle ?", "maths salle 8")]
    analyzer = ScriptedAnalyzer({
        101: confirmed(ProposedChange("cancellation", "Réseaux", [reseaux.id], confidence=0.95, evidence="est annulé")),
        102: confirmed(ProposedChange("room_change", "Mathématiques", [maths.id], new_location="Salle 8", confidence=0.5)),
    })
    registry = create_agent_registry(store, FakeMail(emails), calendar, TZ, PermissionPolicy(), analyzer=analyzer)
    registry.watcher.clock = lambda: NOW
    ctx = ToolContext(owner_id=owner)

    scan = await registry.execute("scan_schedule_changes", {"days": None}, ctx)
    assert scan["by_status"] == {"applied": 1, "needs_confirmation": 1}

    status = await registry.execute("get_course_status", {"date": "2026-12-02"}, ctx)
    assert status["courses"][0]["cancelled"] is True
    assert status["courses"][0]["changes"][0]["evidence"] == "est annulé"

    cancelled = await registry.execute("list_schedule_changes", {"status": None, "change_type": "cancellation", "since": "2026-11-30", "until": "2026-12-07", "unseen_only": None, "limit": None}, ctx)
    assert cancelled["count"] == 1
    explained = await registry.execute("explain_schedule_change", {"change_id": None, "event_id": reseaux.id}, ctx)
    assert explained["changes"][0]["email_subject"] == "Annulation réseaux"

    pending_change = next(c for c in registry.watcher.changes(owner) if c["status"] == "needs_confirmation")
    asked = await registry.execute("apply_schedule_change", {"change_id": pending_change["id"], "event_id": None}, ctx)
    assert asked["status"] == "confirmation_required"  # the model cannot apply it alone
    action = store.resolve_pending(owner, pending_change["pending_action_id"], "confirmed")
    done = await registry.execute_confirmed(action, ctx)
    assert done["applied"] is True and calendar.get_event(owner, maths.id).location == "Salle 8"


def test_notification_endpoints(store, owner, planning):
    from fastapi.testclient import TestClient

    from app.api.routes.agent import get_agent_store, get_mail_reader, get_schedule_analyzer
    from app.api.routes.calendar import get_repository
    from app.main import app

    repository, _, events = planning
    emails = [mail(111, "Annulation réseaux", "Le CM de réseaux est annulé")]
    analyzer = ScriptedAnalyzer({111: confirmed(ProposedChange("cancellation", "Réseaux", [events["reseaux"].id], confidence=0.95))})
    app.dependency_overrides[get_agent_store] = lambda: store
    app.dependency_overrides[get_mail_reader] = lambda: FakeMail(emails)
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_schedule_analyzer] = lambda: analyzer
    client = TestClient(app)
    headers = {"X-Owner-ID": str(owner)}
    try:
        scan = client.post("/api/agent/schedule-changes/scan", headers=headers).json()
        assert scan["changes_detected"] in (0, 1)  # real clock: depends on the date of the run
        unseen = client.get("/api/agent/schedule-changes?unseen=true", headers=headers).json()
        assert all(c["seen_at"] is None for c in unseen)
        marked = client.post("/api/agent/schedule-changes/seen", headers=headers, json={"ids": [c["id"] for c in unseen]}).json()
        assert marked["marked"] == len(unseen)
        assert client.get("/api/agent/schedule-changes?unseen=true", headers=headers).json() == []
        assert client.post("/api/agent/schedule-changes/999999/dismiss", headers=headers).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_analysis_schema_is_strict():
    from app.agent.schedule_changes import ANALYSIS_SCHEMA

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ANALYSIS_SCHEMA)
    assert json.dumps(ANALYSIS_SCHEMA)


@pytest.mark.asyncio
async def test_first_scan_ignores_existing_mailbox_and_only_reads_new_emails(store, owner, planning):
    _, calendar, events = planning
    store.query("DELETE FROM agent_mail_cursor WHERE owner_id = %s", (owner,))  # watch never started
    change = ProposedChange("cancellation", "Réseaux", [events["reseaux"].id], at(2, 8).isoformat(), confidence=0.95)
    old = mail(61, "Annulation CM Réseaux", "Le CM de réseaux est annulé.")
    watcher, analyzer = watcher_for(store, calendar, [old], {61: confirmed(change), 62: confirmed(change)})

    first = await watcher.scan(owner)
    assert first["emails_examined"] == 0 and analyzer.calls == []  # existing mailbox not analysed
    assert watcher._cursor(owner) == 61  # noqa: SLF001

    watcher.mail.emails[62] = mail(62, "Annulation CM Réseaux", "Le CM de réseaux de mercredi est annulé.")  # arrives
    assert (await watcher.scan(owner))["emails_examined"] == 1 and analyzer.calls == [62]


@pytest.mark.asyncio
async def test_apply_adds_the_new_slot_when_no_course_matches_then_revert_removes_it(store, owner, planning):
    _, calendar, _ = planning
    change = ProposedChange("reschedule", "Anglais", [], None, at(10, 14).isoformat(), at(10, 16).isoformat(),
                            new_location="Salle 12", confidence=0.9)
    watcher, _ = watcher_for(store, calendar, [mail(71, "Cours d'anglais déplacé", "Le cours d'anglais aura lieu jeudi 10 à 14h")], {71: confirmed(change)})
    record = (await watcher.scan(owner))["changes"][0]
    assert record["status"] == "needs_confirmation" and record["new_slot"]["start_at"] == at(10, 14).isoformat()
    before = len(calendar.list_events(owner, None, None))

    applied = watcher.apply_change(owner, record["id"])
    assert applied["status"] == "applied"
    added = calendar.get_event(owner, applied["event_id"])
    assert (added.title, added.start_at, added.end_at, added.location) == ("Anglais", at(10, 14), at(10, 16), "Salle 12")
    assert len(calendar.list_events(owner, None, None)) == before + 1
    assert record["pending_action_id"] not in {p["id"] for p in store.pending(owner)}
    assert watcher.reconcile(owner) == {"reapplied": 0, "duplicates_removed": 0}

    watcher.revert_change(owner, record["id"])
    assert calendar.get_event(owner, applied["event_id"]) is None


@pytest.mark.asyncio
async def test_extra_session_without_end_time_is_added_with_default_duration(store, owner, planning):
    _, calendar, _ = planning
    change = ProposedChange("extra_session", "RUST", [], None, at(4, 8).isoformat(), None, new_location="TD E", confidence=0.88)
    watcher, _ = watcher_for(store, calendar, [mail(72, "Cours de Rust ajouté", "Le cours de Rust a été ajouté vendredi à 8h")], {72: confirmed(change)})
    record = (await watcher.scan(owner))["changes"][0]
    assert record["status"] == "needs_confirmation"
    applied = watcher.apply_change(owner, record["id"])
    assert applied["status"] == "applied"
    added = calendar.get_event(owner, applied["event_id"])
    assert (added.start_at, added.end_at, added.location) == (at(4, 8), at(4, 10), "TD E")
