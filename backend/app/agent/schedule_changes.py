"""Detection of course changes in emails and update of the planning.

Pipeline for each new email (``ScheduleWatcher.scan``):

1. de-duplication: already-processed UID, same Message-ID or same content
   (forwarded copies) are skipped;
2. cheap pre-filter on vocabulary (cost control only — it never decides);
3. LLM analysis (``ScheduleAnalyzer``) with the user's real planning as context:
   is it really a planning change, confirmed or only proposed, forwarded,
   which group is concerned, which event, new values, evidence quote;
4. deterministic safeguards (``_decide``): the change is applied only if it is
   confirmed, concerns the user, targets exactly one existing future event
   that matches the email, is not already applied and not contradicted by a
   newer email. Otherwise it is stored as ``needs_confirmation`` (with a
   pending action the user confirms from the UI) or ``ignored``;
5. application through the unchanged ``CalendarService``, re-read to verify,
   with a before/after snapshot so it can be explained and reverted;
6. reconciliation: an ICS synchronisation re-imports the official timetable and
   would undo (or duplicate) applied changes, so they are re-applied.

The calendar data model has no "status" column: a cancelled course stays in
the planning with a ``[ANNULÉ]`` title prefix and a note in its description.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.models import Event
from app.services import CalendarService

from .mail_reader import EmailDetail, MailError, MailReader, MailSearch
from .store import AgentStore

logger = logging.getLogger(__name__)

CANCELLED_PREFIX = "[ANNULÉ] "
NOTE_PREFIX = "[INSIA]"
AUTO_APPLY_CONFIDENCE = 0.75
START_TOLERANCE = dt.timedelta(minutes=20)
DEFAULT_NEW_SLOT_DURATION = dt.timedelta(hours=2)
MAX_EMAIL_AGE = dt.timedelta(days=45)

CHANGE_TYPES = [
    "cancellation", "reschedule", "time_change", "room_change", "teacher_change",
    "replacement", "extra_session", "modality_change",
]
CHANGE_LABELS = {
    "cancellation": "Cours annulé",
    "reschedule": "Cours déplacé / reporté",
    "time_change": "Horaire modifié",
    "room_change": "Changement de salle",
    "teacher_change": "Changement d'enseignant",
    "replacement": "Cours remplacé",
    "extra_session": "Cours exceptionnel ajouté",
    "modality_change": "Changement de modalité",
}
STATUSES = {
    "applied": "appliqué au planning",
    "needs_confirmation": "en attente de ta confirmation",
    "ignored": "ignoré",
    "already_up_to_date": "déjà à jour",
    "superseded": "remplacé par un email plus récent",
    "reverted": "annulé (retour à l'état précédent)",
    "dismissed": "rejeté par l'utilisateur",
    "failed": "échec de l'application",
}

_VOCABULARY = re.compile(
    r"\b(cours|cm|td|tp|amphi\w*|salle|seances?|annul\w*|report\w*|deplac\w*|decal\w*|horaires?|"
    r"distanciel|presentiel|hybride|visio\w*|teams|zoom|en ligne|remplac\w*|rattrapage|"
    r"enseignant\w*|professeur\w*|creneau\w*|emploi du temps|edt|planning)\b"
)
_MARKETING = re.compile(r"hellowork|jobteaser|linkedin|newsletter|promo|marketing|spartoo|\[news\]", re.I)
_FORWARD = re.compile(r"^\s*(tr|fw|fwd)\s*:|message transf[ée]r[ée]|forwarded message|-----\s*original", re.I | re.M)


def _ascii(value: str) -> str:
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()


def looks_like_schedule_email(subject: str, sender: str, text: str) -> bool:
    if _MARKETING.search(f"{subject} {sender}"):
        return False
    return bool(_VOCABULARY.search(_ascii(f"{subject}\n{text[:4000]}")))


def content_hash(subject: str, text: str) -> str:
    cleaned_subject = re.sub(r"^\s*((re|tr|fw|fwd)\s*:\s*)+", "", subject, flags=re.I)
    body = re.sub(r"\s+", " ", _ascii(text))[:3000]
    return hashlib.sha256(f"{_ascii(cleaned_subject)}|{body}".encode()).hexdigest()


def _parse_dt(value: str | None, tz: ZoneInfo) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def _decorate(row: dict[str, Any]) -> dict[str, Any]:
    row["label"] = CHANGE_LABELS.get(row["change_type"], row["change_type"])
    row["status_label"] = STATUSES.get(row["status"], row["status"])
    proposed = row.get("proposed") or {}
    if isinstance(proposed, str):
        try:
            proposed = json.loads(proposed)
        except ValueError:
            proposed = {}
    # New slot announced by the email (shown so the user can add it to the planning).
    row["new_slot"] = (
        {"start_at": proposed.get("new_start"), "end_at": proposed.get("new_end"), "location": proposed.get("new_location") or ""}
        if proposed.get("new_start") else None
    )
    return row


def _event_dict(event: Event) -> dict[str, Any]:
    return {
        "id": event.id, "uid": event.uid, "source_key": event.source_key, "course": event.course,
        "subject": event.subject, "title": event.title, "start_at": event.start_at.isoformat(),
        "end_at": event.end_at.isoformat(), "location": event.location, "description": event.description,
    }


# --------------------------------------------------------------- analysis


@dataclass(slots=True)
class ProposedChange:
    change_type: str
    course_name: str = ""
    target_event_ids: list[int] = field(default_factory=list)
    original_start: str | None = None
    new_start: str | None = None
    new_end: str | None = None
    new_location: str | None = None
    new_teacher: str | None = None
    new_modality: str | None = None
    replacement_course: str | None = None
    online_link: str | None = None
    confidence: float = 0.0
    evidence: str = ""
    ambiguity: str | None = None
    notes: str | None = None


@dataclass(slots=True)
class EmailAnalysis:
    is_schedule_change: bool
    announcement_status: str = "unclear"  # confirmed | proposal | question | informational | unclear
    is_forwarded: bool = False
    audience: str = ""
    concerns_user: str = "unknown"  # yes | no | unknown
    concerns_user_reason: str = ""
    contradictions: str | None = None
    changes: list[ProposedChange] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EmailAnalysis:
        changes = [
            ProposedChange(**{k: v for k, v in item.items() if k in ProposedChange.__slots__})
            for item in data.get("changes") or []
            if item.get("change_type") in CHANGE_TYPES
        ]
        return cls(
            is_schedule_change=bool(data.get("is_schedule_change")),
            announcement_status=str(data.get("announcement_status") or "unclear"),
            is_forwarded=bool(data.get("is_forwarded")),
            audience=str(data.get("audience") or ""),
            concerns_user=str(data.get("concerns_user") or "unknown"),
            concerns_user_reason=str(data.get("concerns_user_reason") or ""),
            contradictions=data.get("contradictions"),
            changes=changes,
        )


class Analyzer(Protocol):
    async def analyze(
        self, email: EmailDetail, events: Sequence[Event], context: dict[str, Any]
    ) -> EmailAnalysis: ...


_NULLABLE_STRING = {"type": ["string", "null"]}
ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "is_schedule_change", "announcement_status", "is_forwarded", "audience",
        "concerns_user", "concerns_user_reason", "contradictions", "changes",
    ],
    "properties": {
        "is_schedule_change": {"type": "boolean"},
        "announcement_status": {"type": "string", "enum": ["confirmed", "proposal", "question", "informational", "unclear"]},
        "is_forwarded": {"type": "boolean"},
        "audience": {"type": "string"},
        "concerns_user": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "concerns_user_reason": {"type": "string"},
        "contradictions": _NULLABLE_STRING,
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "change_type", "course_name", "target_event_ids", "original_start", "new_start",
                    "new_end", "new_location", "new_teacher", "new_modality", "replacement_course",
                    "online_link", "confidence", "evidence", "ambiguity", "notes",
                ],
                "properties": {
                    "change_type": {"type": "string", "enum": CHANGE_TYPES},
                    "course_name": {"type": "string"},
                    "target_event_ids": {"type": "array", "items": {"type": "integer"}},
                    "original_start": _NULLABLE_STRING,
                    "new_start": _NULLABLE_STRING,
                    "new_end": _NULLABLE_STRING,
                    "new_location": _NULLABLE_STRING,
                    "new_teacher": _NULLABLE_STRING,
                    "new_modality": {"type": ["string", "null"], "enum": ["presentiel", "distanciel", "hybride", None]},
                    "replacement_course": _NULLABLE_STRING,
                    "online_link": _NULLABLE_STRING,
                    "confidence": {"type": "number"},
                    "evidence": {"type": "string"},
                    "ambiguity": _NULLABLE_STRING,
                    "notes": _NULLABLE_STRING,
                },
            },
        },
    },
}

ANALYZER_INSTRUCTIONS = """Tu analyses UN email reçu par un·e étudiant·e de l'INSA Lyon pour détecter
des changements d'emploi du temps. Réponds uniquement avec le JSON demandé.

Règles :
- is_schedule_change=true seulement si l'email annonce réellement une modification d'un cours
  (annulation, déplacement/report, horaire, salle, enseignant, remplacement, séance exceptionnelle,
  modalité présentiel/distanciel/hybride). Une simple date ou heure dans un email ne suffit pas.
- announcement_status : "confirmed" seulement si la modification est actée ; "proposal" pour un sondage
  ou une proposition (« seriez-vous disponibles… ? »), "question", "informational" (rappel sans changement).
- is_forwarded : email transféré (TR:, Fwd:, « message transféré »).
- audience : groupes, classes, promotions, formations visés (ex. « 3TC groupe B »).
- concerns_user : compare l'audience et la matière avec le planning de l'étudiant fourni. "no" si l'email
  vise clairement un autre groupe/formation ; "unknown" si on ne peut pas savoir.
- Pour chaque changement, target_event_ids = id des événements du planning concernés (0, 1 ou plusieurs),
  choisis en vérifiant matière, date, heure, salle et enseignant. Ne devine pas : si plusieurs cours
  correspondent ou aucun, mets-les tous (ou aucun) et explique dans ambiguity.
- original_start : début du créneau d'origine (ISO-8601 avec fuseau) s'il est connu.
- new_start / new_end : nouveau créneau (ISO-8601 avec fuseau Europe/Paris). Pour un changement d'horaire
  seul, garde la même date. Pour un report sans nouvelle date, laisse null et explique dans ambiguity.
- extra_session : séance supplémentaire ou rattrapage (target_event_ids vide, new_start/new_end requis).
- replacement : replacement_course = matière qui remplace.
- evidence : courte citation exacte de l'email qui justifie le changement.
- ambiguity : UNIQUEMENT un doute qui empêche d'appliquer CE changement (quel cours est visé, jour/heure
  incohérents avec le planning, nouvelle valeur manquante). Sinon null.
- notes : remarques utiles qui n'empêchent pas d'appliquer ce changement (ex. « rattrapage à venir,
  date non communiquée » pour une annulation). Sinon null.
- confidence entre 0 et 1. contradictions : décris les informations contradictoires éventuelles.
"""


class OpenAIScheduleAnalyzer:
    def __init__(self, client: Any, model: str) -> None:
        self.client = client
        self.model = model

    async def analyze(self, email: EmailDetail, events: Sequence[Event], context: dict[str, Any]) -> EmailAnalysis:
        planning = "\n".join(
            f"id={e.id} | {e.start_at.isoformat()} → {e.end_at.strftime('%H:%M')} | {e.title} | matière={e.course} "
            f"| salle={e.location or '?'} | {e.description[:100].replace(chr(10), ' ')}"
            for e in events
        ) or "(planning vide)"
        recipients = ", ".join(a.address for a in [*email.to, *email.cc][:15])
        prompt = (
            f"Maintenant : {context['now']} (fuseau {context['timezone']}).\n"
            f"Profil étudiant : {context.get('profile') or 'inconnu'}\n"
            f"Matières du planning : {', '.join(context.get('courses') or []) or 'aucune'}\n\n"
            f"PLANNING (événements à venir) :\n{planning}\n\n"
            f"EMAIL\nDe : {email.sender.name} <{email.sender.address}>\nÀ/Cc : {recipients}\n"
            f"Date : {email.date}\nObjet : {email.subject}\n\n{email.text[:6000]}"
        )
        response = await self.client.responses.create(
            model=self.model,
            instructions=ANALYZER_INSTRUCTIONS,
            input=[{"role": "user", "content": prompt}],
            text={"format": {"type": "json_schema", "name": "schedule_analysis", "schema": ANALYSIS_SCHEMA, "strict": True}},
        )
        return EmailAnalysis.from_dict(json.loads(getattr(response, "output_text", "") or "{}"))


# ---------------------------------------------------------------- watcher


@dataclass(slots=True)
class Decision:
    status: str
    explanation: str
    event: Event | None = None
    candidates: list[Event] = field(default_factory=list)


class ScheduleWatcher:
    def __init__(
        self,
        store: AgentStore,
        mail: MailReader,
        calendar: CalendarService,
        analyzer: Analyzer | None,
        timezone: ZoneInfo,
        *,
        profile: str = "",
        clock=None,
    ) -> None:
        self.store = store
        self.mail = mail
        self.calendar = calendar
        self.analyzer = analyzer
        self.tz = timezone
        self.profile = profile
        self.clock = clock or (lambda: dt.datetime.now(timezone))

    # -- records ----------------------------------------------------------

    def changes(
        self, owner: int, *, status: str | None = None, change_type: str | None = None,
        since: dt.datetime | None = None, until: dt.datetime | None = None,
        unseen_only: bool = False, event_id: int | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        conditions, params = ["owner_id = %s"], [owner]
        if status:
            conditions.append("status = %s"); params.append(status)
        if change_type:
            conditions.append("change_type = %s"); params.append(change_type)
        if since:
            conditions.append("COALESCE(course_start, created_at) >= %s"); params.append(since)
        if until:
            conditions.append("COALESCE(course_start, created_at) < %s"); params.append(until)
        if unseen_only:
            conditions.append("seen_at IS NULL")
        if event_id:
            conditions.append("event_id = %s"); params.append(event_id)
        rows = self.store.query(
            f"SELECT * FROM agent_schedule_changes WHERE {' AND '.join(conditions)} ORDER BY created_at DESC LIMIT %s",
            (*params, limit),
        )
        return [_decorate(row) for row in rows]

    def change(self, owner: int, change_id: int) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM agent_schedule_changes WHERE owner_id = %s AND id = %s", (owner, change_id))
        if not rows:
            return None
        return _decorate(rows[0])

    def mark_seen(self, owner: int, ids: Sequence[int] | None = None) -> int:
        if ids:
            rows = self.store.query(
                "UPDATE agent_schedule_changes SET seen_at = now() WHERE owner_id = %s AND id = ANY(%s) AND seen_at IS NULL RETURNING id",
                (owner, list(ids)),
            )
        else:
            rows = self.store.query(
                "UPDATE agent_schedule_changes SET seen_at = now() WHERE owner_id = %s AND seen_at IS NULL "
                "AND status <> 'needs_confirmation' RETURNING id",
                (owner,),
            )
        return len(rows)

    def _set_status(self, owner: int, change_id: int, status: str, explanation: str | None = None, **extra: Any) -> dict[str, Any]:
        assignments = ["status = %s", "updated_at = now()", "seen_at = NULL"]
        params: list[Any] = [status]
        if explanation is not None:
            assignments.append("explanation = %s"); params.append(explanation)
        for key, value in extra.items():
            assignments.append(f"{key} = %s")
            params.append(json.dumps(value, default=str) if key in {"before", "after", "candidates"} else value)
        rows = self.store.query(
            f"UPDATE agent_schedule_changes SET {', '.join(assignments)} WHERE owner_id = %s AND id = %s RETURNING *",
            (*params, owner, change_id),
        )
        return _decorate(rows[0])

    def _record(self, owner: int, email: EmailDetail, change: ProposedChange, decision: Decision, analysis: EmailAnalysis) -> dict[str, Any]:
        target = decision.event
        course_start = target.start_at if target else _parse_dt(change.new_start or change.original_start, self.tz)
        rows = self.store.query(
            "INSERT INTO agent_schedule_changes (owner_id, email_uid, email_message_id, email_subject, email_from, email_date, "
            "change_type, status, confidence, course_name, course_start, event_id, event_uid, candidates, proposed, evidence, explanation) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (
                owner, email.uid, email.message_id, email.subject, email.sender.address, _parse_dt(email.date, self.tz),
                change.change_type, decision.status, float(change.confidence or 0), change.course_name or (target.course if target else ""),
                course_start, target.id if target else None, target.uid if target else None,
                json.dumps([_event_dict(e) for e in decision.candidates], default=str),
                json.dumps({**{k: getattr(change, k) for k in ProposedChange.__slots__},
                            "announcement_status": analysis.announcement_status, "audience": analysis.audience,
                            "is_forwarded": analysis.is_forwarded, "concerns_user": analysis.concerns_user,
                            "concerns_user_reason": analysis.concerns_user_reason, "contradictions": analysis.contradictions}, default=str),
                change.evidence[:1000], decision.explanation,
            ),
        )
        return _decorate(rows[0])

    # -- decision rules --------------------------------------------------

    def _decide(self, owner: int, email: EmailDetail, analysis: EmailAnalysis, change: ProposedChange) -> Decision:
        now = self.clock()
        if analysis.announcement_status in {"proposal", "question"}:
            return Decision("ignored", "Simple proposition / question : rien n'est modifié tant que ce n'est pas confirmé.")
        if analysis.announcement_status != "confirmed":
            return Decision("needs_confirmation", "L'email ne confirme pas clairement le changement.")
        if analysis.concerns_user == "no":
            return Decision("ignored", f"Ne concerne pas ton groupe/formation : {analysis.concerns_user_reason or analysis.audience}")

        events = {e.id: e for e in self.calendar.list_events(owner, now - dt.timedelta(days=1), now + dt.timedelta(days=120))}
        candidates = [events[i] for i in dict.fromkeys(change.target_event_ids) if i in events]

        if change.change_type == "extra_session":
            start, end = _parse_dt(change.new_start, self.tz), _parse_dt(change.new_end, self.tz)
            if not start or not end or end <= start:
                return Decision("needs_confirmation", "Séance exceptionnelle sans créneau complet (début et fin).")
            if start < now:
                return Decision("ignored", "Séance exceptionnelle déjà passée.")
            name = _ascii(change.course_name)
            for event in events.values():
                overlaps = event.start_at < end and start < event.end_at
                if overlaps and name and (name in _ascii(f"{event.title} {event.course}") or _ascii(event.course) in name):
                    return Decision("already_up_to_date", "Ce cours existe déjà dans le planning à ce créneau.", event)
        else:
            if not candidates:
                return Decision("needs_confirmation", change.ambiguity or "Aucun cours du planning ne correspond à cet email.")
            if len(candidates) > 1:
                return Decision("needs_confirmation", change.ambiguity or "Plusieurs cours correspondent : lequel est concerné ?", None, candidates)
            target = candidates[0]
            if target.start_at < now:
                return Decision("ignored", "Le cours concerné est déjà passé.", target)
            original = _parse_dt(change.original_start, self.tz)
            if original and abs(original - target.start_at) > START_TOLERANCE:
                return Decision("needs_confirmation", "L'horaire cité dans l'email ne correspond pas au cours trouvé.", target, candidates)
            newer = self.store.query(
                "SELECT id, email_date FROM agent_schedule_changes WHERE owner_id = %s AND event_uid = %s "
                "AND status = 'applied' AND email_date > %s",
                (owner, target.uid, _parse_dt(email.date, self.tz) or now),
            )
            if newer:
                return Decision("superseded", "Un email plus récent a déjà modifié ce cours.", target)
            if self._already_applied(target, change):
                return Decision("already_up_to_date", "Le planning contient déjà cette modification.", target)
            if change.change_type in {"reschedule", "time_change"} and not _parse_dt(change.new_start, self.tz):
                return Decision("needs_confirmation", change.ambiguity or "Report annoncé sans nouvelle date.", target)

        if analysis.concerns_user == "unknown":
            return Decision("needs_confirmation", f"Impossible de vérifier que ton groupe est concerné ({analysis.audience or 'audience non précisée'}).", candidates[0] if candidates else None, candidates)
        if analysis.contradictions:
            return Decision("needs_confirmation", f"Informations contradictoires : {analysis.contradictions}", candidates[0] if candidates else None, candidates)
        if change.ambiguity:
            return Decision("needs_confirmation", change.ambiguity, candidates[0] if candidates else None, candidates)
        if float(change.confidence or 0) < AUTO_APPLY_CONFIDENCE:
            return Decision("needs_confirmation", f"Confiance insuffisante ({change.confidence:.0%}).", candidates[0] if candidates else None, candidates)
        return Decision("applied", "Changement confirmé, appliqué automatiquement.", candidates[0] if candidates else None, candidates)

    def _new_values(self, target: Event | None, change: ProposedChange, email_subject: str, email_from: str) -> dict[str, Any]:
        stamp = self.clock().strftime("%d/%m/%Y %H:%M")
        note = f"{NOTE_PREFIX} {stamp} — {CHANGE_LABELS[change.change_type]} d'après l'email « {email_subject} » ({email_from})."
        if change.evidence:
            note += f"\n« {change.evidence[:300]} »"
        if change.notes:
            note += f"\nRemarque : {change.notes[:300]}"
        if change.change_type == "extra_session":
            start, end = _parse_dt(change.new_start, self.tz), _parse_dt(change.new_end, self.tz)
            if start is None:
                raise ValueError("l'email n'indique pas la date et l'heure de la séance")
            if end is None or end <= start:
                end = start + DEFAULT_NEW_SLOT_DURATION  # end time not given in the email
            return {
                "title": change.course_name or "Cours exceptionnel", "course": change.course_name or "Cours exceptionnel",
                "subject": "extra", "start_at": start, "end_at": end, "location": change.new_location or "",
                "description": "\n".join(filter(None, [note, f"Enseignant : {change.new_teacher}" if change.new_teacher else "", change.online_link or ""])),
            }
        assert target is not None
        values: dict[str, Any] = {}
        description = f"{target.description}\n\n{note}".strip()
        if change.change_type == "cancellation":
            if not target.title.startswith(CANCELLED_PREFIX):
                values["title"] = CANCELLED_PREFIX + target.title
        elif change.change_type in {"reschedule", "time_change"}:
            start = _parse_dt(change.new_start, self.tz)
            end = _parse_dt(change.new_end, self.tz) or (start + (target.end_at - target.start_at) if start else None)
            values.update(start_at=start, end_at=end)
            if change.new_location:
                values["location"] = change.new_location
        elif change.change_type == "room_change":
            values["location"] = change.new_location or target.location
        elif change.change_type == "teacher_change":
            description = re.sub(r"(?m)^Enseignant : .*$", "", target.description).strip()
            description = f"{description}\nEnseignant : {change.new_teacher}\n\n{note}".strip()
        elif change.change_type == "modality_change":
            modality = {"distanciel": "Distanciel", "hybride": "Hybride", "presentiel": "Présentiel"}.get(change.new_modality or "", "")
            if change.new_modality == "distanciel":
                values["location"] = f"Distanciel{' — ' + change.online_link if change.online_link else ''}"
            elif change.new_modality == "hybride":
                values["location"] = f"Hybride — {change.new_location or target.location}"
            elif change.new_location:
                values["location"] = change.new_location
            description = f"{description}\nModalité : {modality}{(' — ' + change.online_link) if change.online_link else ''}"
        elif change.change_type == "replacement":
            replacement = change.replacement_course or change.course_name
            values["title"] = f"{replacement} (remplace {target.title})"
            if change.new_location:
                values["location"] = change.new_location
        values["description"] = description[:5000]
        return values

    def _already_applied(self, target: Event, change: ProposedChange) -> bool:
        if change.change_type == "cancellation":
            return target.title.startswith(CANCELLED_PREFIX)
        if change.change_type == "room_change":
            return bool(change.new_location) and _ascii(change.new_location) == _ascii(target.location)
        if change.change_type in {"reschedule", "time_change"}:
            new_start = _parse_dt(change.new_start, self.tz)
            return new_start is not None and abs(new_start - target.start_at) < dt.timedelta(minutes=1)
        if change.change_type == "teacher_change" and change.new_teacher:
            return f"Enseignant : {change.new_teacher}" in target.description
        return False

    # -- apply / revert / reconcile -------------------------------------

    def _apply(self, owner: int, record: dict[str, Any]) -> dict[str, Any]:
        proposed = record["proposed"]
        change = ProposedChange(**{k: proposed.get(k) for k in ProposedChange.__slots__ if k in proposed})
        change.target_event_ids = change.target_event_ids or []
        try:
            if change.change_type == "extra_session":
                values = self._new_values(None, change, record["email_subject"], record["email_from"])
                created = self.calendar.create_event(owner, values)
                return self._set_status(owner, record["id"], "applied", None, event_id=created.id, event_uid=created.uid,
                                        before=None, after=_event_dict(created), applied_at=self.clock())
            target = self.calendar.get_event(owner, record["event_id"]) if record.get("event_id") else None
            if target is None:
                return self._set_status(owner, record["id"], "failed", "Le cours visé n'existe plus dans le planning.")
            values = self._new_values(target, change, record["email_subject"], record["email_from"])
            updated = self.calendar.update_event(owner, target.id, values)
            if updated is None:
                return self._set_status(owner, record["id"], "failed", "La mise à jour du planning a échoué.")
            # Verification: re-read and compare every written field.
            check = self.calendar.get_event(owner, target.id)
            mismatched = [k for k, v in values.items() if check is None or getattr(check, k) != v]
            if mismatched:
                return self._set_status(owner, record["id"], "failed", f"Vérification échouée sur : {', '.join(mismatched)}")
            superseded = self.store.query(
                "UPDATE agent_schedule_changes SET status = 'superseded', updated_at = now() WHERE owner_id = %s "
                "AND event_uid = %s AND status = 'applied' AND id <> %s AND change_type = %s RETURNING id",
                (owner, target.uid, record["id"], change.change_type),
            )
            explanation = record["explanation"] + (f" (remplace la modification n°{superseded[0]['id']})" if superseded else "")
            return self._set_status(owner, record["id"], "applied", explanation, before=_event_dict(target),
                                    after=_event_dict(check), applied_at=self.clock())
        except (ValueError, TypeError) as error:
            return self._set_status(owner, record["id"], "failed", f"Impossible d'appliquer : {error}")

    def apply_change(self, owner: int, change_id: int, event_id: int | None = None) -> dict[str, Any]:
        record = self.change(owner, change_id)
        if record is None:
            raise LookupError("Changement introuvable.")
        if record["status"] not in {"needs_confirmation", "dismissed", "failed", "reverted"}:
            raise ValueError(f"Ce changement est déjà « {STATUSES.get(record['status'], record['status'])} ».")
        if event_id is not None:
            event = self.calendar.get_event(owner, event_id)
            if event is None:
                raise LookupError("Cours introuvable.")
            record = self._set_status(owner, change_id, record["status"], None, event_id=event.id, event_uid=event.uid)
        if record["change_type"] != "extra_session" and not record.get("event_id"):
            if not record.get("new_slot"):
                raise ValueError("Indique le cours concerné (event_id) : plusieurs ou aucun cours ne correspondent.")
            result = self._add_new_slot(owner, record)
        else:
            result = self._apply(owner, {**record, "explanation": "Appliqué après confirmation de l'utilisateur."})
        if record.get("pending_action_id") and result["status"] == "applied":
            self.store.resolve_pending(owner, record["pending_action_id"], "confirmed")
        return result

    def _add_new_slot(self, owner: int, record: dict[str, Any]) -> dict[str, Any]:
        """No existing course matches: add the new slot announced by the email to the planning."""
        proposed = record["proposed"] or {}
        start = _parse_dt(proposed.get("new_start"), self.tz)
        if start is None:
            raise ValueError("L'email n'indique pas de nouveau créneau à ajouter.")
        end = _parse_dt(proposed.get("new_end"), self.tz)
        if end is None or end <= start:
            end = start + DEFAULT_NEW_SLOT_DURATION
        name = proposed.get("replacement_course") or record.get("course_name") or "Cours"
        stamp = self.clock().strftime("%d/%m/%Y %H:%M")
        label = CHANGE_LABELS.get(record["change_type"], "Changement")
        note = f"{NOTE_PREFIX} {stamp} — {label} : créneau ajouté d'après l'email « {record['email_subject']} » ({record['email_from']})."
        if record.get("evidence"):
            note += f"\n« {record['evidence'][:300]} »"
        if proposed.get("new_teacher"):
            note += f"\nEnseignant : {proposed['new_teacher']}"
        if proposed.get("online_link"):
            note += f"\n{proposed['online_link']}"
        location = proposed.get("new_location") or ("Distanciel" if proposed.get("new_modality") == "distanciel" else "")
        try:
            created = self.calendar.create_event(owner, {
                "title": name, "course": name, "subject": "extra", "start_at": start, "end_at": end,
                "location": location, "description": note[:5000],
            })
        except (ValueError, TypeError) as error:
            return self._set_status(owner, record["id"], "failed", f"Impossible d'ajouter le créneau : {error}")
        return self._set_status(owner, record["id"], "applied", "Nouveau créneau ajouté au planning après confirmation de l'utilisateur.",
                                event_id=created.id, event_uid=created.uid, before=None, after=_event_dict(created),
                                applied_at=self.clock())

    def revert_change(self, owner: int, change_id: int) -> dict[str, Any]:
        record = self.change(owner, change_id)
        if record is None:
            raise LookupError("Changement introuvable.")
        if record["status"] != "applied":
            raise ValueError("Seul un changement appliqué peut être annulé.")
        if record["change_type"] == "extra_session" or not record.get("before"):
            # The course was created from the email: removing it restores the planning.
            if record.get("event_id"):
                self.calendar.delete_event(owner, record["event_id"])
        else:
            before = record["before"] or {}
            values = {
                "title": before.get("title"), "location": before.get("location", ""), "description": before.get("description", ""),
                "start_at": dt.datetime.fromisoformat(before["start_at"]), "end_at": dt.datetime.fromisoformat(before["end_at"]),
            }
            if self.calendar.update_event(owner, record["event_id"], values) is None:
                raise LookupError("Le cours n'existe plus dans le planning.")
        return self._set_status(owner, change_id, "reverted", "Modification annulée à la demande de l'utilisateur ; planning restauré.")

    def dismiss_change(self, owner: int, change_id: int) -> dict[str, Any]:
        record = self.change(owner, change_id)
        if record is None:
            raise LookupError("Changement introuvable.")
        if record["status"] != "needs_confirmation":
            raise ValueError("Seul un changement en attente peut être rejeté.")
        if record.get("pending_action_id"):
            self.store.resolve_pending(owner, record["pending_action_id"], "cancelled")
        return self._set_status(owner, change_id, "dismissed", "Rejeté par l'utilisateur.")

    def reconcile(self, owner: int) -> dict[str, int]:
        """Re-apply changes undone or duplicated by an ICS synchronisation."""
        now = self.clock()
        events = self.calendar.list_events(owner, now - dt.timedelta(days=1), now + dt.timedelta(days=180))
        by_uid: dict[str, list[Event]] = {}
        for event in events:
            by_uid.setdefault(event.uid, []).append(event)
        reapplied = duplicates = 0
        for record in self.changes(owner, status="applied", limit=500):
            if record["change_type"] == "extra_session" or not record.get("before") or not record.get("after") or not record.get("event_uid"):
                continue
            after, before = record["after"], record["before"] or {}
            same_uid = by_uid.get(record["event_uid"], [])
            moved = before.get("start_at") != after.get("start_at")
            if moved:
                for event in same_uid:
                    if event.start_at.isoformat() == before.get("start_at") and event.id != record["event_id"]:
                        self.calendar.delete_event(owner, event.id)  # old slot re-imported by the sync
                        duplicates += 1
            current = next((e for e in same_uid if e.id == record["event_id"]), None)
            if current is None:
                continue
            # Only undo a revert made by the sync (fields back to their "before"
            # value) — never overwrite an edit the user made afterwards.
            reverted = {
                k: after[k] for k in ("title", "location", "description")
                if k in after and after[k] != before.get(k) and getattr(current, k) == before.get(k)
            }
            if reverted:
                self.calendar.update_event(owner, current.id, reverted)
                reapplied += 1
        return {"reapplied": reapplied, "duplicates_removed": duplicates}

    # -- scanning --------------------------------------------------------

    def _processed(self, owner: int, uid: int, message_id: str, digest: str) -> str | None:
        rows = self.store.query(
            "SELECT outcome FROM agent_processed_emails WHERE owner_id = %s AND (uid = %s "
            "OR (message_id <> '' AND message_id = %s) OR content_hash = %s) LIMIT 1",
            (owner, uid, message_id, digest),
        )
        return rows[0]["outcome"] if rows else None

    def _mark_processed(self, owner: int, email: EmailDetail, digest: str, outcome: str) -> None:
        self.store.query(
            "INSERT INTO agent_processed_emails (owner_id, uid, message_id, content_hash, outcome) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (owner_id, uid) DO UPDATE SET outcome = EXCLUDED.outcome, processed_at = now()",
            (owner, email.uid, email.message_id, digest, outcome),
        )

    def _cursor(self, owner: int) -> int:
        rows = self.store.query("SELECT last_uid FROM agent_mail_cursor WHERE owner_id = %s", (owner,))
        return int(rows[0]["last_uid"]) if rows else 0

    async def _start_cursor(self, owner: int) -> int:
        """Cursor of the last analysed email. On the very first scan it is set to
        the newest email already in the mailbox, so only emails that arrive from
        now on are analysed — never the existing mailbox."""
        rows = self.store.query("SELECT last_uid FROM agent_mail_cursor WHERE owner_id = %s", (owner,))
        if rows:
            return int(rows[0]["last_uid"])
        latest = await self.mail.search(MailSearch(limit=1))
        baseline = max((s.uid for s in latest), default=0)
        self._set_cursor(owner, baseline)
        return baseline

    def _set_cursor(self, owner: int, uid: int) -> None:
        self.store.query(
            "INSERT INTO agent_mail_cursor (owner_id, last_uid) VALUES (%s, %s) "
            "ON CONFLICT (owner_id) DO UPDATE SET last_uid = GREATEST(agent_mail_cursor.last_uid, EXCLUDED.last_uid), updated_at = now()",
            (owner, uid),
        )

    async def process_email(self, owner: int, email: EmailDetail) -> list[dict[str, Any]]:
        digest = content_hash(email.subject, email.text)
        if self._processed(owner, email.uid, email.message_id, digest):
            return []
        if not looks_like_schedule_email(email.subject, email.sender.address, email.text):
            self._mark_processed(owner, email, digest, "not_schedule")
            return []
        email_date = _parse_dt(email.date, self.tz)
        if email_date and self.clock() - email_date > MAX_EMAIL_AGE:
            self._mark_processed(owner, email, digest, "too_old")
            return []
        if self.analyzer is None:
            raise RuntimeError("Aucun analyseur IA configuré (OPENAI_API_KEY).")
        now = self.clock()
        events = self.calendar.list_events(owner, now - dt.timedelta(days=1), now + dt.timedelta(days=45))
        context = {
            "now": now.isoformat(), "timezone": str(self.tz), "profile": self.profile,
            "courses": sorted({e.course for e in events if e.source_key != "manual"}),
        }
        analysis = await self.analyzer.analyze(email, events, context)
        if not analysis.is_schedule_change or not analysis.changes:
            self._mark_processed(owner, email, digest, "no_change")
            return []
        if _FORWARD.search(f"{email.subject}\n{email.text[:2000]}"):
            analysis.is_forwarded = True
        records = []
        for change in analysis.changes:
            decision = self._decide(owner, email, analysis, change)
            record = self._record(owner, email, change, decision, analysis)
            if decision.status == "applied":
                record = self._apply(owner, record)
            elif decision.status == "needs_confirmation":
                summary = f"{CHANGE_LABELS[change.change_type]} — {change.course_name or 'cours'} : {decision.explanation}"
                pending = self.store.create_pending(owner, "apply_schedule_change", {"change_id": record["id"], "event_id": None}, summary)
                record = self._set_status(owner, record["id"], "needs_confirmation", None, pending_action_id=pending["id"])
            records.append(record)
        self._mark_processed(owner, email, digest, "changes:" + ",".join(r["status"] for r in records))
        return records

    def has_course_planning(self, owner: int) -> bool:
        now = self.clock()
        return any(
            e.source_key != "manual"
            for e in self.calendar.list_events(owner, now - dt.timedelta(days=1), now + dt.timedelta(days=60))
        )

    async def scan(self, owner: int, *, days: int = 14, limit: int = 60) -> dict[str, Any]:
        try:
            cursor = await self._start_cursor(owner)
        except MailError as error:
            return {"error": str(error)}
        if not self.has_course_planning(owner):
            # Without imported courses nothing can be matched: keep the emails
            # unprocessed so they are analysed once the timetable is imported.
            return {
                "skipped": True, "emails_examined": 0, "changes_detected": 0, "by_status": {}, "changes": [],
                "errors": [], "reconciliation": {"reapplied": 0, "duplicates_removed": 0},
                "message": "Planning vide : importe ton emploi du temps (ICS) pour que les changements de cours puissent être appliqués.",
            }
        since = (self.clock() - dt.timedelta(days=days)).date()
        try:
            summaries = await self.mail.search(MailSearch(since=since, limit=300))
        except MailError as error:
            return {"error": str(error)}
        new = sorted((s for s in summaries if s.uid > cursor), key=lambda s: s.uid)[:limit]
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        highest = cursor
        for start in range(0, len(new), 10):
            batch = new[start:start + 10]
            details = await self.mail.read([s.uid for s in batch], 8000)
            for email in sorted(details, key=lambda d: d.uid):
                try:
                    results.extend(await self.process_email(owner, email))
                    highest = max(highest, email.uid)
                except Exception as error:  # keep scanning; never pretend success
                    logger.exception("Schedule analysis failed for email %s", email.uid)
                    errors.append(f"email {email.uid} : {type(error).__name__}: {error}")
                    break
            if errors:
                break
        if highest > cursor:
            self._set_cursor(owner, highest)
        reconciled = self.reconcile(owner)
        by_status: dict[str, int] = {}
        for record in results:
            by_status[record["status"]] = by_status.get(record["status"], 0) + 1
        self.store.log_action(owner, "scan_schedule_changes", {"days": days}, "error" if errors else "success",
                              f"{len(new)} email(s) examinés, {len(results)} changement(s) {by_status}")
        return {
            "emails_examined": len(new), "changes_detected": len(results), "by_status": by_status,
            "changes": results, "reconciliation": reconciled, "errors": errors,
        }
