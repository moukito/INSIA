"""Automatic creation of tasks from emails.

For each new email (``EmailTaskWatcher.scan``):

1. de-duplication: already-processed UID, same Message-ID or same content
   (forwarded copies, identical reminders) are skipped;
2. cheap pre-filter on vocabulary and senders (cost control only);
3. LLM extraction (``TaskAnalyzer``): only things the student must actually
   DO (assignment to hand in, registration, form, document to sign, payment,
   reply expected, preparation for an exam...), with deadline, course,
   priority, instructions and a quote of the email;
4. deterministic safeguards (``_decide``): a task is created automatically
   only if the action is required (not optional/informational), concerns the
   user, is not past and has no existing equivalent (same email, or same
   title with the same deadline). Ambiguous or uncertain cases are stored as
   ``needs_confirmation`` with a pending action the user confirms from the UI;
5. the task is created in ``agent_tasks`` with its source email (UID, subject,
   quote) so it can be explained, and a notification is shown.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .mail_reader import EmailDetail, MailError, MailReader, MailSearch
from .schedule_changes import _ascii, _parse_dt, content_hash
from .store import AgentStore

logger = logging.getLogger(__name__)

AUTO_CREATE_CONFIDENCE = 0.7
MAX_EMAIL_AGE = dt.timedelta(days=30)
KINDS = ["assignment", "registration", "form", "signature", "payment", "reply", "preparation", "document", "other"]
KIND_LABELS = {
    "assignment": "Devoir / rendu", "registration": "Inscription", "form": "Formulaire",
    "signature": "Document à signer", "payment": "Paiement", "reply": "Réponse attendue",
    "preparation": "Préparation", "document": "Document à fournir", "other": "Tâche",
}
STATUSES = {
    "created": "tâche créée",
    "needs_confirmation": "en attente de ta confirmation",
    "ignored": "ignoré",
    "duplicate": "tâche déjà existante",
    "dismissed": "rejeté",
    "failed": "échec",
}

_VOCABULARY = re.compile(
    r"\b(rendre|rendu|a rendre|remettre|deposer|depot|deadline|date limite|avant le|au plus tard|"
    r"moodle|inscri\w*|formulaire|questionnaire|completer|remplir|repondre|reponse|confirmer|valider|"
    r"signer|signature|payer|paiement|devoir|projet|rapport|compte rendu|tp|td|exercices?|preparer|"
    r"candidature|convention|dossier|justificatif|fournir|envoyer|soumettre|livrable|examen|partiel)\b"
)
_AUTOMATED = re.compile(r"hellowork|jobteaser|linkedin|newsletter|marketing|promo|spartoo|\[news\]|no-?reply@.*(shop|store)", re.I)


def looks_like_task_email(subject: str, sender: str, text: str) -> bool:
    if _AUTOMATED.search(f"{subject} {sender}"):
        return False
    return bool(_VOCABULARY.search(_ascii(f"{subject}\n{text[:4000]}")))


def _tokens(value: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", _ascii(value)) if len(t) > 2}


def similar_titles(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.6


@dataclass(slots=True)
class ProposedTask:
    kind: str
    title: str
    instructions: str = ""
    due_at: str | None = None
    due_text: str = ""
    priority: str = "Normal"
    course: str = ""
    estimated_time: str = ""
    required: bool = True
    confidence: float = 0.0
    evidence: str = ""
    ambiguity: str | None = None


@dataclass(slots=True)
class TaskAnalysis:
    has_tasks: bool
    concerns_user: str = "unknown"  # yes | no | unknown
    concerns_user_reason: str = ""
    is_forwarded: bool = False
    tasks: list[ProposedTask] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskAnalysis:
        tasks = [
            ProposedTask(**{k: v for k, v in item.items() if k in ProposedTask.__slots__})
            for item in data.get("tasks") or []
            if item.get("title")
        ]
        return cls(
            has_tasks=bool(data.get("has_tasks")),
            concerns_user=str(data.get("concerns_user") or "unknown"),
            concerns_user_reason=str(data.get("concerns_user_reason") or ""),
            is_forwarded=bool(data.get("is_forwarded")),
            tasks=tasks,
        )


class TaskAnalyzer(Protocol):
    async def analyze(self, email: EmailDetail, context: dict[str, Any]) -> TaskAnalysis: ...


_NULLABLE = {"type": ["string", "null"]}
TASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["has_tasks", "concerns_user", "concerns_user_reason", "is_forwarded", "tasks"],
    "properties": {
        "has_tasks": {"type": "boolean"},
        "concerns_user": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "concerns_user_reason": {"type": "string"},
        "is_forwarded": {"type": "boolean"},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "kind", "title", "instructions", "due_at", "due_text", "priority", "course",
                    "estimated_time", "required", "confidence", "evidence", "ambiguity",
                ],
                "properties": {
                    "kind": {"type": "string", "enum": KINDS},
                    "title": {"type": "string"},
                    "instructions": {"type": "string"},
                    "due_at": _NULLABLE,
                    "due_text": {"type": "string"},
                    "priority": {"type": "string", "enum": ["Urgent", "Normal", "Faible"]},
                    "course": {"type": "string"},
                    "estimated_time": {"type": "string"},
                    "required": {"type": "boolean"},
                    "confidence": {"type": "number"},
                    "evidence": {"type": "string"},
                    "ambiguity": _NULLABLE,
                },
            },
        },
    },
}

TASK_INSTRUCTIONS = """Tu analyses UN email reçu par un·e étudiant·e de l'INSA Lyon pour en extraire les
TÂCHES qu'il ou elle doit réellement accomplir. Réponds uniquement avec le JSON demandé.

Règles :
- Une tâche = une action concrète attendue de l'étudiant : rendre un devoir/TP/rapport, s'inscrire,
  remplir un formulaire, signer/fournir un document, payer, répondre à une demande, préparer un examen
  ou une soutenance annoncés. Pas de tâche pour une newsletter, une publicité, une offre d'emploi
  générique, une simple information, un événement facultatif ou une action déjà faite.
- required=false si l'action est facultative (« si vous le souhaitez », « pour ceux qui… »).
- concerns_user : "no" si l'email vise clairement un autre groupe/formation que le profil fourni ;
  "unknown" si on ne peut pas savoir.
- title : court et actionnable, à l'infinitif (« Rendre le rapport de TP Réseaux »).
- instructions : comment faire (où déposer, quoi joindre, consignes), en 1 à 4 phrases fidèles à l'email.
- due_at : échéance ISO-8601 avec fuseau Europe/Paris si une date est donnée (heure par défaut 23:59),
  sinon null. due_text : l'échéance telle qu'écrite (« vendredi 5 décembre 23h59 ») ou "".
- priority : "Urgent" si l'échéance est dans moins de 48 h ou si l'email insiste (obligatoire, urgent),
  "Faible" si facultatif ou lointain, sinon "Normal".
- course : matière ou contexte (« Réseaux », « Scolarité », « Stage », « Projet P2I »...).
- estimated_time : estimation réaliste (« 30 min », « 2h00 ») ou "".
- evidence : courte citation exacte de l'email qui justifie la tâche.
- ambiguity : UNIQUEMENT un doute qui empêche de créer la tâche (destinataire incertain, date
  contradictoire, action peu claire). Sinon null.
- Une seule tâche par action ; ne découpe pas artificiellement.
"""


class OpenAITaskAnalyzer:
    def __init__(self, client: Any, model: str) -> None:
        self.client = client
        self.model = model

    async def analyze(self, email: EmailDetail, context: dict[str, Any]) -> TaskAnalysis:
        recipients = ", ".join(a.address for a in [*email.to, *email.cc][:15])
        prompt = (
            f"Maintenant : {context['now']} (fuseau {context['timezone']}).\n"
            f"Profil étudiant : {context.get('profile') or 'inconnu'}\n"
            f"Tâches déjà existantes : {'; '.join(context.get('existing_tasks') or []) or 'aucune'}\n\n"
            f"EMAIL\nDe : {email.sender.name} <{email.sender.address}>\nÀ/Cc : {recipients}\n"
            f"Date : {email.date}\nObjet : {email.subject}\n"
            f"Pièces jointes : {', '.join(a.filename for a in email.attachments) or 'aucune'}\n\n{email.text[:6000]}"
        )
        response = await self.client.responses.create(
            model=self.model,
            instructions=TASK_INSTRUCTIONS,
            input=[{"role": "user", "content": prompt}],
            text={"format": {"type": "json_schema", "name": "email_tasks", "schema": TASK_SCHEMA, "strict": True}},
        )
        return TaskAnalysis.from_dict(json.loads(getattr(response, "output_text", "") or "{}"))


def _decorate(row: dict[str, Any]) -> dict[str, Any]:
    row["label"] = KIND_LABELS.get(row.get("kind", ""), "Tâche")
    row["status_label"] = STATUSES.get(row["status"], row["status"])
    return row


class EmailTaskWatcher:
    def __init__(
        self,
        store: AgentStore,
        mail: MailReader,
        analyzer: TaskAnalyzer | None,
        timezone: ZoneInfo,
        *,
        profile: str = "",
        clock=None,
    ) -> None:
        self.store = store
        self.mail = mail
        self.analyzer = analyzer
        self.tz = timezone
        self.profile = profile
        self.clock = clock or (lambda: dt.datetime.now(timezone))

    # -- records ----------------------------------------------------------

    def detections(
        self, owner: int, *, status: str | None = None, unseen_only: bool = False, limit: int = 50,
    ) -> list[dict[str, Any]]:
        conditions, params = ["owner_id = %s"], [owner]
        if status:
            conditions.append("status = %s"); params.append(status)
        if unseen_only:
            conditions.append("seen_at IS NULL")
        rows = self.store.query(
            f"SELECT * FROM agent_email_tasks WHERE {' AND '.join(conditions)} ORDER BY created_at DESC LIMIT %s",
            (*params, limit),
        )
        return [_decorate(row) for row in rows]

    def detection(self, owner: int, detection_id: int) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM agent_email_tasks WHERE owner_id = %s AND id = %s", (owner, detection_id))
        return _decorate(rows[0]) if rows else None

    def mark_seen(self, owner: int, ids: Sequence[int] | None = None) -> int:
        if ids:
            rows = self.store.query(
                "UPDATE agent_email_tasks SET seen_at = now() WHERE owner_id = %s AND id = ANY(%s) AND seen_at IS NULL RETURNING id",
                (owner, list(ids)),
            )
        else:
            rows = self.store.query(
                "UPDATE agent_email_tasks SET seen_at = now() WHERE owner_id = %s AND seen_at IS NULL "
                "AND status <> 'needs_confirmation' RETURNING id",
                (owner,),
            )
        return len(rows)

    def _set(self, owner: int, detection_id: int, status: str, explanation: str | None = None, **extra: Any) -> dict[str, Any]:
        assignments, params = ["status = %s", "updated_at = now()", "seen_at = NULL"], [status]
        if explanation is not None:
            assignments.append("explanation = %s"); params.append(explanation)
        for key, value in extra.items():
            assignments.append(f"{key} = %s"); params.append(value)
        rows = self.store.query(
            f"UPDATE agent_email_tasks SET {', '.join(assignments)} WHERE owner_id = %s AND id = %s RETURNING *",
            (*params, owner, detection_id),
        )
        return _decorate(rows[0])

    # -- decision ----------------------------------------------------------

    def _existing_tasks(self, owner: int) -> list[dict[str, Any]]:
        return self.store.list_rows("agent_tasks", owner, limit=500)

    def _duplicate_of(self, owner: int, email: EmailDetail, task: ProposedTask) -> dict[str, Any] | None:
        due = _parse_dt(task.due_at, self.tz)
        for existing in self._existing_tasks(owner):
            same_email = existing.get("source_email_uid") == email.uid and similar_titles(existing["title"], task.title)
            existing_due = _parse_dt(existing.get("due_at"), self.tz)
            same_due = (due is None and existing_due is None) or (
                due is not None and existing_due is not None and abs(due - existing_due) <= dt.timedelta(days=1)
            )
            if same_email or (similar_titles(existing["title"], task.title) and same_due):
                return existing
        return None

    def _decide(self, owner: int, email: EmailDetail, analysis: TaskAnalysis, task: ProposedTask) -> tuple[str, str, dict[str, Any] | None]:
        now = self.clock()
        if not task.required:
            return "ignored", "Action facultative : aucune tâche créée.", None
        if analysis.concerns_user == "no":
            return "ignored", f"Ne concerne pas ton groupe/formation : {analysis.concerns_user_reason}", None
        due = _parse_dt(task.due_at, self.tz)
        if due and due < now:
            return "ignored", "Échéance déjà passée.", None
        duplicate = self._duplicate_of(owner, email, task)
        if duplicate:
            return "duplicate", f"Une tâche équivalente existe déjà : « {duplicate['title']} ».", duplicate
        if analysis.concerns_user == "unknown":
            return "needs_confirmation", "Impossible de vérifier que cet email te concerne.", None
        if task.ambiguity:
            return "needs_confirmation", task.ambiguity, None
        if float(task.confidence or 0) < AUTO_CREATE_CONFIDENCE:
            return "needs_confirmation", f"Confiance insuffisante ({task.confidence:.0%}).", None
        return "created", "Tâche créée automatiquement à partir de l'email.", None

    def _due_label(self, task: ProposedTask) -> str:
        due = _parse_dt(task.due_at, self.tz)
        if due:
            days = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
            months = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
            local = due.astimezone(self.tz)
            return f"{days[local.weekday()]} {local.day} {months[local.month - 1]} {local:%H:%M}"
        return task.due_text or "À planifier"

    def _create_task(self, owner: int, record: dict[str, Any]) -> dict[str, Any]:
        proposed = record["proposed"]
        task = ProposedTask(**{k: proposed[k] for k in ProposedTask.__slots__ if k in proposed})
        due = _parse_dt(task.due_at, self.tz)
        priority = task.priority if task.priority in {"Urgent", "Normal", "Faible"} else "Normal"
        if due and due - self.clock() < dt.timedelta(hours=48):
            priority = "Urgent"
        source = f"Source : email « {record['email_subject']} » ({record['email_from']})"
        if task.evidence:
            source += f" — « {task.evidence[:300]} »"
        row = self.store.insert_row("agent_tasks", owner, {
            "title": task.title[:300],
            "course": task.course or "Personnel",
            "due": self._due_label(task),
            "priority": priority,
            "done": False,
            "instructions": f"{task.instructions}\n\n{source}".strip(),
            "estimated_time": task.estimated_time,
            "due_at": due,
            "source_email_uid": record["email_uid"],
        })
        return self._set(owner, record["id"], "created", None, task_id=row["id"])

    def create_from_detection(self, owner: int, detection_id: int) -> dict[str, Any]:
        record = self.detection(owner, detection_id)
        if record is None:
            raise LookupError("Détection introuvable.")
        if record["status"] not in {"needs_confirmation", "dismissed", "ignored"}:
            raise ValueError(f"Cette détection est déjà « {record['status_label']} ».")
        return self._create_task(owner, {**record, "explanation": "Créée après confirmation de l'utilisateur."})

    def dismiss(self, owner: int, detection_id: int) -> dict[str, Any]:
        record = self.detection(owner, detection_id)
        if record is None:
            raise LookupError("Détection introuvable.")
        if record["status"] != "needs_confirmation":
            raise ValueError("Seule une détection en attente peut être rejetée.")
        if record.get("pending_action_id"):
            self.store.resolve_pending(owner, record["pending_action_id"], "cancelled")
        return self._set(owner, detection_id, "dismissed", "Rejeté par l'utilisateur.")

    # -- scanning ------------------------------------------------------------

    def _processed(self, owner: int, email: EmailDetail, digest: str) -> bool:
        return bool(self.store.query(
            "SELECT 1 FROM agent_task_processed_emails WHERE owner_id = %s AND (uid = %s "
            "OR (message_id <> '' AND message_id = %s) OR content_hash = %s) LIMIT 1",
            (owner, email.uid, email.message_id, digest),
        ))

    def _mark_processed(self, owner: int, email: EmailDetail, digest: str, outcome: str) -> None:
        self.store.query(
            "INSERT INTO agent_task_processed_emails (owner_id, uid, message_id, content_hash, outcome) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (owner_id, uid) DO UPDATE SET outcome = EXCLUDED.outcome, processed_at = now()",
            (owner, email.uid, email.message_id, digest, outcome),
        )

    def _cursor(self, owner: int) -> int:
        rows = self.store.query("SELECT last_uid FROM agent_task_cursor WHERE owner_id = %s", (owner,))
        return int(rows[0]["last_uid"]) if rows else 0

    async def _start_cursor(self, owner: int) -> int:
        """Cursor of the last analysed email. On the very first scan it is set to
        the newest email already in the mailbox, so only emails that arrive from
        now on are analysed — never the existing mailbox."""
        rows = self.store.query("SELECT last_uid FROM agent_task_cursor WHERE owner_id = %s", (owner,))
        if rows:
            return int(rows[0]["last_uid"])
        latest = await self.mail.search(MailSearch(limit=1))
        baseline = max((s.uid for s in latest), default=0)
        self._set_cursor(owner, baseline)
        return baseline

    def _set_cursor(self, owner: int, uid: int) -> None:
        self.store.query(
            "INSERT INTO agent_task_cursor (owner_id, last_uid) VALUES (%s, %s) ON CONFLICT (owner_id) "
            "DO UPDATE SET last_uid = GREATEST(agent_task_cursor.last_uid, EXCLUDED.last_uid), updated_at = now()",
            (owner, uid),
        )

    async def process_email(self, owner: int, email: EmailDetail) -> list[dict[str, Any]]:
        digest = content_hash(email.subject, email.text)
        if self._processed(owner, email, digest):
            return []
        if not looks_like_task_email(email.subject, email.sender.address, email.text):
            self._mark_processed(owner, email, digest, "not_task")
            return []
        email_date = _parse_dt(email.date, self.tz)
        if email_date and self.clock() - email_date > MAX_EMAIL_AGE:
            self._mark_processed(owner, email, digest, "too_old")
            return []
        if self.analyzer is None:
            raise RuntimeError("Aucun analyseur IA configuré (OPENAI_API_KEY).")
        context = {
            "now": self.clock().isoformat(), "timezone": str(self.tz), "profile": self.profile,
            "existing_tasks": [t["title"] for t in self._existing_tasks(owner) if not t["done"]][:40],
        }
        analysis = await self.analyzer.analyze(email, context)
        if not analysis.has_tasks or not analysis.tasks:
            self._mark_processed(owner, email, digest, "no_task")
            return []
        records = []
        for task in analysis.tasks:
            if task.kind not in KINDS:
                task.kind = "other"
            status, explanation, duplicate = self._decide(owner, email, analysis, task)
            proposed = {k: getattr(task, k) for k in ProposedTask.__slots__}
            rows = self.store.query(
                "INSERT INTO agent_email_tasks (owner_id, email_uid, email_message_id, email_subject, email_from, email_date, "
                "kind, status, title, proposed, due_at, confidence, evidence, explanation, task_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (
                    owner, email.uid, email.message_id, email.subject, email.sender.address, email_date,
                    task.kind, status, task.title[:300], json.dumps(proposed, default=str), _parse_dt(task.due_at, self.tz),
                    float(task.confidence or 0), task.evidence[:1000], explanation,
                    duplicate["id"] if duplicate else None,
                ),
            )
            record = _decorate(rows[0])
            if status == "created":
                record = self._create_task(owner, record)
            elif status == "needs_confirmation":
                pending = self.store.create_pending(
                    owner, "create_task_from_email", {"detection_id": record["id"]},
                    f"Créer la tâche « {task.title} » ({explanation})",
                )
                record = self._set(owner, record["id"], "needs_confirmation", None, pending_action_id=pending["id"])
            records.append(record)
        self._mark_processed(owner, email, digest, "tasks:" + ",".join(r["status"] for r in records))
        return records

    async def scan(self, owner: int, *, days: int = 14, limit: int = 60) -> dict[str, Any]:
        since = (self.clock() - dt.timedelta(days=days)).date()
        try:
            cursor = await self._start_cursor(owner)
            summaries = await self.mail.search(MailSearch(since=since, limit=300))
        except MailError as error:
            return {"error": str(error)}
        new = sorted((s for s in summaries if s.uid > cursor), key=lambda s: s.uid)[:limit]
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        highest = cursor
        for start in range(0, len(new), 10):
            details = await self.mail.read([s.uid for s in new[start:start + 10]], 8000)
            for email in sorted(details, key=lambda d: d.uid):
                try:
                    results.extend(await self.process_email(owner, email))
                    highest = max(highest, email.uid)
                except Exception as error:  # stop here, retry later; never pretend success
                    logger.exception("Task extraction failed for email %s", email.uid)
                    errors.append(f"email {email.uid} : {type(error).__name__}: {error}")
                    break
            if errors:
                break
        if highest > cursor:
            self._set_cursor(owner, highest)
        by_status: dict[str, int] = {}
        for record in results:
            by_status[record["status"]] = by_status.get(record["status"], 0) + 1
        self.store.log_action(owner, "scan_email_tasks", {"days": days}, "error" if errors else "success",
                              f"{len(new)} email(s) examinés, {len(results)} tâche(s) {by_status}")
        return {"emails_examined": len(new), "tasks_detected": len(results), "by_status": by_status,
                "tasks": results, "errors": errors}
