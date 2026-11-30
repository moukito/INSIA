"""Agent tools connected to the INSIA services.

The calendar tools are reused unchanged from ``app.ai.calendar_tools``; every
other module (emails, tasks, associations, categories, drafts, dashboard,
navigation, statistics, permissions, history) is implemented here.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, ValidationError

from app.ai.calendar_tools import create_calendar_tool_registry
from app.ai.tools import ToolContext, ToolError
from app.schemas import EventRead
from app.services import CalendarService

from .app_map import MODULES, RELATIONS
from .mail_reader import EmailSummary, MailError, MailReader, MailSearch
from .registry import READ, SENSITIVE, WRITE, AgentRun, AgentToolRegistry, PermissionPolicy
from .email_tasks import EmailTaskWatcher, TaskAnalyzer
from .schedule_changes import Analyzer, ScheduleWatcher
from .schema import ToolArgs
from .store import AgentStore, StoreError

ItemModule = Literal["tasks", "association_events", "email_categories", "email_drafts", "emails", "calendar_events"]
ReadableModule = Literal[
    "tasks", "association_events", "email_categories", "email_drafts", "emails",
    "calendar_events", "trash", "history",
]
NavModule = Literal["dashboard", "planning", "tasks", "emails", "associations", "orientation", "assistant", "settings"]
Priority = Literal["basse", "normale", "haute", "urgente"]
EmailKind = Literal["professionnel", "personnel", "administratif", "commercial", "newsletter", "notification", "autre"]

TABLE_OF: dict[str, str] = {
    "tasks": "agent_tasks",
    "association_events": "agent_association_events",
    "email_categories": "agent_email_categories",
    "email_drafts": "agent_email_drafts",
}
BULK_CONFIRM_THRESHOLD = 20
MAX_EMAIL_BATCH = 100


# ---------------------------------------------------------------- arguments


class NoArgs(ToolArgs):
    pass


class SearchGlobalArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=200, description="Mot-clé, nom, sujet...")
    limit: int | None = Field(default=None, description="Résultats max par module (défaut 10).")


class NavigateArgs(ToolArgs):
    module: NavModule
    item_id: int | None = Field(default=None, description="UID d'email à ouvrir (module emails uniquement).")


class ReadModuleArgs(ToolArgs):
    module: ReadableModule
    filter: str | None = Field(default=None, description="Texte de filtre optionnel.")
    include_deleted: bool | None = Field(default=None, description="Inclure la corbeille du module.")
    limit: int | None = None


class ReadDetailsArgs(ToolArgs):
    module: ItemModule
    id: int = Field(description="Identifiant de l'élément (UID pour un email).")


class CreateItemArgs(ToolArgs):
    module: Literal["tasks", "association_events", "email_categories", "email_drafts"]
    fields_json: str = Field(
        description=(
            "Objet JSON des champs. tasks: title*, course, due, priority(Urgent|Normal|Faible), done, "
            "instructions, estimated_time. association_events: title*, association, event_date(AAAA-MM-JJ), "
            "event_time, place, category, description, source_email_uid, in_planning. email_categories: "
            "name*, parent_slug, color, description. email_drafts: to_address*, subject*, body*, cc_address, "
            "in_reply_to_uid."
        )
    )


class UpdateItemArgs(ToolArgs):
    module: Literal["tasks", "association_events", "email_categories", "email_drafts", "emails"]
    id: int = Field(description="Identifiant (UID pour un email).")
    fields_json: str = Field(
        description=(
            "Objet JSON des champs à modifier (mêmes champs que create_item). Pour emails : category_slug, "
            "priority(basse|normale|haute|urgente), labels(liste), needs_reply, is_spam, kind, summary."
        )
    )


class DeleteItemArgs(ToolArgs):
    module: ItemModule
    ids: list[int] = Field(description="Un ou plusieurs identifiants (UID pour les emails).")
    permanent: bool | None = Field(
        default=None,
        description="true = suppression définitive (demande une confirmation). Sinon : corbeille restaurable.",
    )


class RestoreItemArgs(ToolArgs):
    module: Literal["tasks", "association_events", "email_categories", "email_drafts", "emails"]
    ids: list[int]


class ManageCategoriesArgs(ToolArgs):
    operation: Literal["create", "update", "delete", "restore"]
    slug: str | None = Field(default=None, description="Catégorie visée (update/delete/restore).")
    name: str | None = None
    parent_slug: str | None = Field(default=None, description="Catégorie parente pour une sous-catégorie.")
    color: str | None = Field(default=None, description="emerald, blue, purple, rose, amber, slate, ...")
    description: str | None = None
    reassign_to: str | None = Field(default=None, description="delete : catégorie qui récupère les emails.")


class SearchEmailsArgs(ToolArgs):
    query: str | None = Field(default=None, description="Recherche plein texte (objet + contenu).")
    sender: str | None = Field(default=None, description="Nom ou adresse de l'expéditeur.")
    subject: str | None = None
    since: dt.date | None = None
    before: dt.date | None = None
    unread_only: bool | None = None
    unanswered_only: bool | None = Field(default=None, description="Emails sans réponse (drapeau IMAP \\Answered absent).")
    flagged_only: bool | None = None
    category_slug: str | None = Field(default=None, description="Catégorie INSIA (inclut les sous-catégories).")
    unclassified_only: bool | None = Field(default=None, description="Seulement les emails jamais classés par INSIA.")
    priority: Priority | None = None
    label: str | None = None
    needs_reply: bool | None = None
    status: Literal["inbox", "archived", "trash", "all"] | None = Field(default=None, description="Défaut : inbox.")
    limit: int | None = Field(default=None, description="Défaut 30, max 100.")


class ReadEmailArgs(ToolArgs):
    uids: list[int] = Field(description="1 à 10 UID d'emails à lire en entier.")
    max_chars: int | None = Field(default=None, description="Taille max du texte par email (défaut 4000).")
    include_thread: bool | None = Field(default=None, description="Inclure les autres emails de la conversation.")


class EmailAssignment(ToolArgs):
    uid: int
    category_slug: str | None = None
    priority: Priority | None = None
    labels: list[str] | None = Field(default=None, description="Remplace les étiquettes.")
    add_labels: list[str] | None = Field(default=None, description="Ajoute des étiquettes.")
    needs_reply: bool | None = None
    is_spam: bool | None = None
    kind: EmailKind | None = None
    summary: str | None = Field(default=None, description="Résumé en une phrase.")


class ClassifyEmailsArgs(ToolArgs):
    assignments: list[EmailAssignment] = Field(description="Classement décidé après lecture/compréhension des emails (max 100).")


class ArchiveEmailArgs(ToolArgs):
    uids: list[int]
    archive: bool | None = Field(default=None, description="false = désarchiver. Défaut true.")


class SendEmailArgs(ToolArgs):
    to_address: str
    subject: str
    body: str
    cc_address: str | None = None
    in_reply_to_uid: int | None = None


class StatisticsArgs(ToolArgs):
    module: Literal["all", "emails", "tasks", "association_events", "calendar_events", "agent"] | None = None


class AnalyzeArgs(ToolArgs):
    analysis: Literal[
        "overview", "missing_information", "inconsistencies", "pending_items",
        "email_duplicates", "unanswered_emails", "upcoming_deadlines",
    ]


class PermissionsArgs(ToolArgs):
    tool_name: str | None = Field(default=None, description="Vérifier un outil précis.")


class HistoryArgs(ToolArgs):
    limit: int | None = None


ChangeStatus = Literal[
    "applied", "needs_confirmation", "ignored", "already_up_to_date", "superseded", "reverted", "dismissed", "failed",
]
ChangeType = Literal[
    "cancellation", "reschedule", "time_change", "room_change", "teacher_change",
    "replacement", "extra_session", "modality_change",
]


class ScanScheduleArgs(ToolArgs):
    days: int | None = Field(default=None, description="Ancienneté max des emails à analyser (défaut 14 jours).")


class ListScheduleChangesArgs(ToolArgs):
    status: ChangeStatus | None = None
    change_type: ChangeType | None = None
    since: dt.date | None = Field(default=None, description="Cours (ou détection) à partir de cette date.")
    until: dt.date | None = Field(default=None, description="Cours (ou détection) avant cette date (exclue).")
    unseen_only: bool | None = None
    limit: int | None = None


class ExplainScheduleChangeArgs(ToolArgs):
    change_id: int | None = None
    event_id: int | None = Field(default=None, description="Expliquer les changements d'un cours du planning.")


class CourseStatusArgs(ToolArgs):
    date: dt.date = Field(description="Jour à vérifier (ex. demain).")


class ApplyScheduleChangeArgs(ToolArgs):
    change_id: int
    event_id: int | None = Field(default=None, description="Cours visé quand plusieurs correspondaient.")


class ScheduleChangeIdArgs(ToolArgs):
    change_id: int


class ScanEmailTasksArgs(ToolArgs):
    days: int | None = Field(default=None, description="Ancienneté max des emails à analyser (défaut 14 jours).")


class ListEmailTasksArgs(ToolArgs):
    status: Literal["created", "needs_confirmation", "ignored", "duplicate", "dismissed", "failed"] | None = None
    unseen_only: bool | None = None
    limit: int | None = None


class EmailTaskIdArgs(ToolArgs):
    detection_id: int


# ------------------------------------------------------------ field models


class TaskFields(ToolArgs):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    course: str | None = None
    due: str | None = None
    priority: Literal["Urgent", "Normal", "Faible"] | None = None
    done: bool | None = None
    instructions: str | None = None
    estimated_time: str | None = None
    due_at: dt.datetime | None = Field(default=None, description="Échéance précise (ISO-8601).")
    source_email_uid: int | None = Field(default=None, description="UID de l'email d'origine.")


class AssociationFields(ToolArgs):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    association: str | None = None
    event_date: dt.date | None = None
    event_time: str | None = None
    place: str | None = None
    category: Literal["Soirée", "Sport", "Culture", "Solidarité", "Conférence", "Vie étudiante"] | None = None
    description: str | None = None
    source_email_uid: int | None = None
    in_planning: bool | None = None


class CategoryFields(ToolArgs):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    parent_slug: str | None = None
    color: str | None = None
    description: str | None = None


class DraftFields(ToolArgs):
    to_address: str | None = None
    cc_address: str | None = None
    subject: str | None = None
    body: str | None = None
    in_reply_to_uid: int | None = None


class EmailMetaFields(ToolArgs):
    category_slug: str | None = None
    priority: Priority | None = None
    labels: list[str] | None = None
    needs_reply: bool | None = None
    is_spam: bool | None = None
    kind: EmailKind | None = None
    summary: str | None = None


FIELD_MODELS: dict[str, tuple[type[ToolArgs], tuple[str, ...]]] = {
    "tasks": (TaskFields, ("title",)),
    "association_events": (AssociationFields, ("title",)),
    "email_categories": (CategoryFields, ("name",)),
    "email_drafts": (DraftFields, ("to_address", "subject", "body")),
    "emails": (EmailMetaFields, ()),
}


def _parse_fields(module: str, raw: str, *, creating: bool) -> dict[str, Any]:
    model, required = FIELD_MODELS[module]
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as error:
        raise ToolError(f"fields_json n'est pas un JSON valide : {error}", code="invalid_arguments") from error
    if not isinstance(data, dict):
        raise ToolError("fields_json doit être un objet JSON.", code="invalid_arguments")
    try:
        values = model.model_validate(data).model_dump(exclude_unset=True)
    except ValidationError as error:
        raise ToolError(f"Champs invalides pour {module} : {error.errors()}", code="invalid_arguments") from error
    if creating:
        missing = [name for name in required if not values.get(name)]
        if missing:
            raise ToolError(f"Champs obligatoires manquants : {', '.join(missing)}", code="invalid_arguments")
    return values


def _limit(value: int | None, default: int, maximum: int) -> int:
    return max(1, min(value or default, maximum))


def _ids(values: list[int], maximum: int = MAX_EMAIL_BATCH) -> list[int]:
    unique = list(dict.fromkeys(int(v) for v in values))
    if not unique:
        raise ToolError("Aucun identifiant fourni.", code="invalid_arguments")
    if len(unique) > maximum:
        raise ToolError(f"Maximum {maximum} éléments par appel.", code="invalid_arguments")
    return unique


def _normalize_subject(subject: str) -> str:
    cleaned = re.sub(r"^(\s*(re|tr|fw|fwd|réf)\s*:\s*)+", "", subject, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


# ------------------------------------------------------------------ levels


def _delete_level(arguments: dict[str, Any]) -> str:
    ids = arguments.get("ids") or []
    if arguments.get("permanent") or arguments.get("module") == "calendar_events":
        return SENSITIVE
    if len(ids) > BULK_CONFIRM_THRESHOLD:
        return SENSITIVE
    return WRITE


def _delete_summary(arguments: dict[str, Any]) -> str:
    ids = arguments.get("ids") or []
    module = arguments.get("module")
    kind = "définitivement" if arguments.get("permanent") or module == "calendar_events" else "vers la corbeille"
    preview = ", ".join(str(i) for i in ids[:10]) + (" …" if len(ids) > 10 else "")
    return f"Supprimer {kind} {len(ids)} élément(s) du module {module} (id : {preview})"


CALENDAR_LEVELS = {
    "calendar_list_events": READ,
    "calendar_get_event": READ,
    "calendar_create_event": WRITE,
    "calendar_update_event": WRITE,
    "calendar_delete_event": SENSITIVE,
    "calendar_import_ics": WRITE,
    "calendar_sync": WRITE,
}
CALENDAR_SUMMARIES = {
    "calendar_delete_event": lambda a: f"Supprimer définitivement l'événement calendrier n°{a.get('event_id')}",
}


# ---------------------------------------------------------------- toolkit


class AgentToolkit:
    def __init__(
        self,
        store: AgentStore,
        mail: MailReader,
        calendar: CalendarService,
        timezone: ZoneInfo,
    ) -> None:
        self.store = store
        self.mail = mail
        self.calendar = calendar
        self.timezone = timezone

    # -- helpers ---------------------------------------------------------

    def _now(self) -> dt.datetime:
        return dt.datetime.now(self.timezone)

    def _categories(self, owner: int) -> dict[str, dict[str, Any]]:
        return {row["slug"]: row for row in self.store.categories(owner)}

    @staticmethod
    def _root(slug: str | None, categories: dict[str, dict[str, Any]]) -> str | None:
        seen = set()
        while slug and slug in categories and categories[slug].get("parent_slug") and slug not in seen:
            seen.add(slug)
            slug = categories[slug]["parent_slug"]
        return slug

    def _merge(self, summary: EmailSummary, meta: dict[str, Any] | None, categories: dict[str, dict[str, Any]]) -> dict[str, Any]:
        data = summary.as_dict()
        slug = meta.get("category_slug") if meta else None
        data.update(
            category_slug=slug,
            category_name=categories.get(slug, {}).get("name") if slug else None,
            root_category=self._root(slug, categories),
            priority=meta.get("priority") if meta else "normale",
            labels=meta.get("labels") if meta else [],
            status=meta.get("status") if meta else "inbox",
            needs_reply=meta.get("needs_reply") if meta else None,
            is_spam=meta.get("is_spam") if meta else False,
            kind=meta.get("kind") if meta else None,
            insia_summary=meta.get("summary") if meta else "",
            classified=bool(slug),
        )
        if meta and meta.get("deleted_at"):
            data["status"] = "deleted"
        return data

    def _calendar_events(self, owner: int, start: dt.datetime, end: dt.datetime) -> list[dict[str, Any]]:
        return [
            EventRead.model_validate(event).model_dump(mode="json")
            for event in self.calendar.list_events(owner, start, end)
        ]

    async def _mail_call(self, coroutine):
        try:
            return await coroutine
        except MailError as error:
            raise ToolError(str(error), code=error.code) from error

    # -- emails ----------------------------------------------------------

    async def search_emails(self, ctx: ToolContext, args: SearchEmailsArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        limit = _limit(args.limit, 30, 100)
        status = args.status or "inbox"
        categories = self._categories(owner)
        imap_filter = any([
            args.query, args.sender, args.subject, args.since, args.before,
            args.unread_only, args.unanswered_only, args.flagged_only,
        ])
        meta_filter = any([
            args.category_slug, args.priority, args.label, args.needs_reply is not None,
            status in {"archived", "trash"},
        ])
        if args.category_slug and args.category_slug not in categories:
            raise ToolError(f"Catégorie inconnue : {args.category_slug}", code="not_found")

        all_meta = self.store.email_meta(owner)
        if imap_filter:
            summaries = await self._mail_call(self.mail.search(MailSearch(
                text=args.query, sender=args.sender, subject=args.subject, since=args.since,
                before=args.before, unread_only=bool(args.unread_only),
                unanswered_only=bool(args.unanswered_only), flagged_only=bool(args.flagged_only),
                limit=300 if (meta_filter or args.unclassified_only) else limit * 2,
            )))
        elif meta_filter:
            uids = sorted(all_meta, reverse=True)[:500]
            summaries = await self._mail_call(self.mail.headers(uids)) if uids else []
        else:
            scan = 200 if args.unclassified_only else limit * 2
            summaries = await self._mail_call(self.mail.recent(scan))

        def wanted_category(slug: str | None) -> bool:
            if not args.category_slug:
                return True
            current = slug
            while current:
                if current == args.category_slug:
                    return True
                current = categories.get(current, {}).get("parent_slug")
            return False

        results = []
        for summary in summaries:
            meta = all_meta.get(summary.uid)
            if meta and meta.get("deleted_at"):
                continue
            item = self._merge(summary, meta, categories)
            if status != "all" and item["status"] != status:
                continue
            if args.unclassified_only and item["classified"]:
                continue
            if not wanted_category(item["category_slug"]):
                continue
            if args.priority and item["priority"] != args.priority:
                continue
            if args.label and args.label not in (item["labels"] or []):
                continue
            if args.needs_reply is not None and bool(item["needs_reply"]) != args.needs_reply:
                continue
            results.append(item)
            if len(results) >= limit:
                break
        return {"count": len(results), "emails": results, "note": "Boîte INSA en lecture seule ; statut/catégories = couche INSIA."}

    async def read_email(self, ctx: ToolContext, args: ReadEmailArgs) -> dict[str, Any]:
        uids = _ids(args.uids, 10)
        max_chars = _limit(args.max_chars, 4000, 20000)
        details = await self._mail_call(self.mail.read(uids, max_chars))
        if not details:
            raise ToolError("Aucun de ces emails n'existe.", code="not_found")
        categories = self._categories(ctx.owner_id)
        meta = self.store.email_meta(ctx.owner_id, [d.uid for d in details])
        emails = []
        for detail in details:
            item = self._merge(detail, meta.get(detail.uid), categories)
            emails.append(item)
        result: dict[str, Any] = {"emails": emails, "missing": [u for u in uids if u not in {d.uid for d in details}]}
        if args.include_thread and details:
            subject = _normalize_subject(details[0].subject)
            if subject:
                thread = await self._mail_call(self.mail.search(MailSearch(subject=subject[:80], limit=15)))
                result["thread"] = [
                    {"uid": t.uid, "subject": t.subject, "from": t.sender.address, "date": t.date, "answered": t.answered}
                    for t in sorted(thread, key=lambda t: t.date or "")
                ]
        return result

    async def classify_emails(self, ctx: ToolContext, args: ClassifyEmailsArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        if not args.assignments:
            raise ToolError("Aucun classement fourni.", code="invalid_arguments")
        if len(args.assignments) > MAX_EMAIL_BATCH:
            raise ToolError(f"Maximum {MAX_EMAIL_BATCH} emails par appel.", code="invalid_arguments")
        categories = self._categories(owner)
        uids = [a.uid for a in args.assignments]
        headers = {s.uid: s for s in await self._mail_call(self.mail.headers(uids))}
        existing = self.store.email_meta(owner, uids)
        updated, errors = [], []
        for assignment in args.assignments:
            summary = headers.get(assignment.uid)
            if summary is None:
                errors.append({"uid": assignment.uid, "error": "email introuvable"})
                continue
            if assignment.category_slug and assignment.category_slug not in categories:
                errors.append({"uid": assignment.uid, "error": f"catégorie inconnue {assignment.category_slug}"})
                continue
            values = assignment.model_dump(exclude={"uid", "add_labels"}, exclude_none=True)
            if assignment.add_labels:
                current = list(values.get("labels") or (existing.get(assignment.uid) or {}).get("labels") or [])
                values["labels"] = list(dict.fromkeys(current + assignment.add_labels))
            row = self.store.upsert_email_meta(
                owner, assignment.uid, values, subject=summary.subject, sender=summary.sender.address,
            )
            updated.append({"uid": row["uid"], "category_slug": row["category_slug"], "priority": row["priority"], "labels": row["labels"]})
        return {"updated": len(updated), "errors": errors, "emails": updated}

    async def archive_email(self, ctx: ToolContext, args: ArchiveEmailArgs) -> dict[str, Any]:
        uids = _ids(args.uids)
        archive = args.archive is not False
        headers = {s.uid: s for s in await self._mail_call(self.mail.headers(uids))}
        done, missing = [], []
        for uid in uids:
            summary = headers.get(uid)
            if summary is None:
                missing.append(uid)
                continue
            self.store.upsert_email_meta(
                ctx.owner_id, uid, {"status": "archived" if archive else "inbox"},
                subject=summary.subject, sender=summary.sender.address,
            )
            done.append(uid)
        return {"archived" if archive else "unarchived": done, "missing": missing}

    def send_email(self, ctx: ToolContext, args: SendEmailArgs) -> dict[str, Any]:
        draft = self.store.insert_row("agent_email_drafts", ctx.owner_id, args.model_dump())
        return {
            "sent": False,
            "draft": draft,
            "message": (
                "L'envoi réel est désactivé dans INSIA : un brouillon a été enregistré "
                "(module email_drafts). L'utilisateur peut le relire et l'envoyer lui-même."
            ),
        }

    # -- categories ------------------------------------------------------

    def list_categories(self, ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        rows = self.store.categories(owner)
        stats = self.store.email_meta_stats(owner)["by_category"]
        nodes = {row["slug"]: {**row, "email_count": stats.get(row["slug"], 0), "children": []} for row in rows}
        roots = []
        for node in nodes.values():
            parent = node.get("parent_slug")
            if parent and parent in nodes:
                nodes[parent]["children"].append(node)
            else:
                roots.append(node)
        return {"categories": roots}

    def manage_categories(self, ctx: ToolContext, args: ManageCategoriesArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        table = "agent_email_categories"
        try:
            if args.operation == "create":
                if not args.name:
                    raise ToolError("name est obligatoire.", code="invalid_arguments")
                return {"created": self.store.create_category(owner, args.name, args.parent_slug, args.color, args.description)}
            if not args.slug:
                raise ToolError("slug est obligatoire.", code="invalid_arguments")
            if args.operation == "restore":
                deleted = {r["slug"]: r for r in self.store.categories(owner, deleted=True)}
                if args.slug not in deleted or not self.store.restore(table, owner, deleted[args.slug]["id"]):
                    raise ToolError("Catégorie introuvable dans la corbeille.", code="not_found")
                return {"restored": args.slug}
            category = self.store.category_by_slug(owner, args.slug)
            if category is None:
                raise ToolError(f"Catégorie inconnue : {args.slug}", code="not_found")
            if args.operation == "update":
                values = {k: v for k, v in {"name": args.name, "parent_slug": args.parent_slug, "color": args.color, "description": args.description}.items() if v is not None}
                if category["is_system"] and "parent_slug" in values:
                    raise ToolError("Une catégorie système ne peut pas devenir une sous-catégorie.", code="forbidden")
                if values.get("parent_slug") == args.slug:
                    raise ToolError("Une catégorie ne peut pas être son propre parent.", code="invalid_arguments")
                return {"updated": self.store.update_row(table, owner, category["id"], values)}
            # delete
            if category["is_system"]:
                raise ToolError("Les catégories système ne peuvent pas être supprimées.", code="forbidden")
            usage = self.store.category_usage(owner, args.slug)
            if usage["sub_categories"]:
                raise ToolError("Supprime ou déplace d'abord ses sous-catégories.", code="conflict")
            target = args.reassign_to or category.get("parent_slug")
            if target and not self.store.category_by_slug(owner, target):
                raise ToolError(f"Catégorie de réaffectation inconnue : {target}", code="not_found")
            moved = self.store.reassign_category(owner, args.slug, target)
            self.store.soft_delete(table, owner, category["id"])
            return {"deleted": args.slug, "emails_reassigned_to": target, "emails_moved": moved, "restorable": True}
        except StoreError as error:
            raise ToolError(str(error), code=error.code) from error

    # -- generic CRUD ----------------------------------------------------

    def create_item(self, ctx: ToolContext, args: CreateItemArgs) -> dict[str, Any]:
        values = _parse_fields(args.module, args.fields_json, creating=True)
        if args.module == "email_categories":
            return self.manage_categories(ctx, ManageCategoriesArgs(operation="create", **values))
        if args.module == "email_drafts":
            values.setdefault("status", "brouillon")
        return {"created": self.store.insert_row(TABLE_OF[args.module], ctx.owner_id, values)}

    async def update_item(self, ctx: ToolContext, args: UpdateItemArgs) -> dict[str, Any]:
        values = _parse_fields(args.module, args.fields_json, creating=False)
        if not values:
            raise ToolError("Aucun champ à modifier.", code="invalid_arguments")
        if args.module == "emails":
            return await self.classify_emails(ctx, ClassifyEmailsArgs(assignments=[EmailAssignment(uid=args.id, **values)]))
        if args.module == "email_categories":
            row = self.store.get_row("agent_email_categories", ctx.owner_id, args.id)
            if row is None:
                raise ToolError("Catégorie introuvable.", code="not_found")
            return self.manage_categories(ctx, ManageCategoriesArgs(operation="update", slug=row["slug"], **values))
        row = self.store.update_row(TABLE_OF[args.module], ctx.owner_id, args.id, values)
        if row is None:
            raise ToolError("Élément introuvable (ou dans la corbeille).", code="not_found")
        return {"updated": row}

    async def delete_item(self, ctx: ToolContext, args: DeleteItemArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        ids = _ids(args.ids)
        done, missing = [], []
        if args.module == "calendar_events":
            for event_id in ids:
                (done if self.calendar.delete_event(owner, event_id) else missing).append(event_id)
            return {"deleted_permanently": done, "missing": missing}
        if args.module == "emails":
            headers = {s.uid: s for s in await self._mail_call(self.mail.headers(ids))}
            for uid in ids:
                summary = headers.get(uid)
                if summary is None:
                    missing.append(uid)
                    continue
                if args.permanent:
                    self.store.upsert_email_meta(owner, uid, {"status": "trash"}, subject=summary.subject, sender=summary.sender.address)
                    self.store._query(  # noqa: SLF001 - hide from INSIA for good
                        "UPDATE agent_email_meta SET deleted_at = now() WHERE owner_id = %s AND uid = %s", (owner, uid)
                    )
                else:
                    self.store.trash_email(owner, uid, summary.subject, summary.sender.address)
                done.append(uid)
            key = "hidden_permanently" if args.permanent else "moved_to_trash"
            return {key: done, "missing": missing, "note": "La boîte INSA réelle n'est jamais modifiée."}
        if args.module == "email_categories":
            for row_id in ids:
                row = self.store.get_row("agent_email_categories", owner, row_id)
                if row is None:
                    missing.append(row_id)
                    continue
                self.manage_categories(ctx, ManageCategoriesArgs(operation="delete", slug=row["slug"]))
                done.append(row_id)
            return {"deleted": done, "missing": missing}
        table = TABLE_OF[args.module]
        for row_id in ids:
            ok = self.store.purge(table, owner, row_id) if args.permanent else self.store.soft_delete(table, owner, row_id)
            (done if ok else missing).append(row_id)
        return {("deleted_permanently" if args.permanent else "moved_to_trash"): done, "missing": missing}

    def restore_item(self, ctx: ToolContext, args: RestoreItemArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        ids = _ids(args.ids)
        done, missing = [], []
        for row_id in ids:
            if args.module == "emails":
                ok = self.store.restore_email(owner, row_id) is not None
            elif args.module == "email_categories":
                ok = self.store.restore("agent_email_categories", owner, row_id)
            else:
                ok = self.store.restore(TABLE_OF[args.module], owner, row_id)
            (done if ok else missing).append(row_id)
        return {"restored": done, "not_restorable": missing}

    # -- reading ---------------------------------------------------------

    async def read_module(self, ctx: ToolContext, args: ReadModuleArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        limit = _limit(args.limit, 50, 200)
        if args.module == "history":
            return {"history": self.store.history(owner, limit)}
        if args.module == "trash":
            trash = {
                module: self.store.list_rows(table, owner, deleted=True, limit=limit)
                for module, table in TABLE_OF.items()
            }
            trash["emails"] = self.store.emails_by_status(owner, "trash")[:limit]
            return {"trash": trash}
        if args.module == "emails":
            return await self.search_emails(ctx, SearchEmailsArgs(query=args.filter, limit=limit))
        if args.module == "email_categories":
            return self.list_categories(ctx, NoArgs())
        if args.module == "calendar_events":
            now = self._now()
            events = self._calendar_events(owner, now - dt.timedelta(days=7), now + dt.timedelta(days=60))
            if args.filter:
                needle = args.filter.lower()
                events = [e for e in events if needle in json.dumps(e, ensure_ascii=False).lower()]
            return {"window": "J-7 à J+60", "count": len(events), "events": events[:limit]}
        table = TABLE_OF[args.module]
        if args.filter:
            rows = self.store.search_rows(table, owner, args.filter, limit)
        else:
            rows = self.store.list_rows(table, owner, deleted=bool(args.include_deleted), limit=limit)
        return {"count": len(rows), "items": rows}

    async def read_details(self, ctx: ToolContext, args: ReadDetailsArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        if args.module == "emails":
            return await self.read_email(ctx, ReadEmailArgs(uids=[args.id], include_thread=True))
        if args.module == "calendar_events":
            event = self.calendar.get_event(owner, args.id)
            if event is None:
                raise ToolError("Événement introuvable.", code="not_found")
            return {"event": EventRead.model_validate(event).model_dump(mode="json")}
        row = self.store.get_row(TABLE_OF[args.module], owner, args.id)
        if row is None:
            raise ToolError("Élément introuvable.", code="not_found")
        result: dict[str, Any] = {"item": row, "in_trash": row.get("deleted_at") is not None}
        if args.module == "association_events" and row.get("source_email_uid"):
            result["source_email_uid"] = row["source_email_uid"]
        return result

    async def search_global(self, ctx: ToolContext, args: SearchGlobalArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        limit = _limit(args.limit, 10, 50)
        needle = args.query.lower()
        results: dict[str, Any] = {
            module: self.store.search_rows(table, owner, args.query, limit)
            for module, table in TABLE_OF.items()
        }
        now = self._now()
        events = self._calendar_events(owner, now - dt.timedelta(days=180), now + dt.timedelta(days=180))
        results["calendar_events"] = [
            e for e in events if needle in f"{e.get('title')} {e.get('description')} {e.get('location')} {e.get('course')}".lower()
        ][:limit]
        try:
            results["emails"] = (await self.search_emails(ctx, SearchEmailsArgs(query=args.query, status="all", limit=limit)))["emails"]
        except ToolError as error:
            results["emails"] = {"error": str(error)}
        results["modules"] = [
            {"module": key, "label": value["label"], "url": value["url"]}
            for key, value in MODULES.items()
            if needle in f"{value['label']} {value['description']}".lower()
        ]
        results["total"] = sum(len(v) for v in results.values() if isinstance(v, list))
        return results

    async def _mailbox(self) -> dict[str, Any]:
        try:
            return await self.mail.mailbox_status()
        except MailError as error:
            return {"error": str(error)}

    async def read_dashboard(self, ctx: ToolContext, _: NoArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        now = self._now()
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tasks = self.store.list_rows("agent_tasks", owner)
        upcoming_assoc = [
            e for e in self.store.list_rows("agent_association_events", owner)
            if not e.get("event_date") or e["event_date"] >= now.date().isoformat()
        ]
        try:
            recent = (await self.search_emails(ctx, SearchEmailsArgs(limit=10)))["emails"]
        except ToolError as error:
            recent = {"error": str(error)}
        return {
            "now": now.isoformat(),
            "calendar": {
                "today": self._calendar_events(owner, start_of_day, start_of_day + dt.timedelta(days=1)),
                "next_7_days_count": len(self._calendar_events(owner, now, now + dt.timedelta(days=7))),
            },
            "tasks": {
                "pending": [t for t in tasks if not t["done"]],
                "done_count": sum(1 for t in tasks if t["done"]),
                "urgent_count": sum(1 for t in tasks if not t["done"] and t["priority"] == "Urgent"),
            },
            "emails": {
                "mailbox": await self._mailbox(),
                "insia_overlay": self.store.email_meta_stats(owner),
                "recent": recent,
            },
            "associations": {"upcoming": upcoming_assoc[:10], "count": len(upcoming_assoc)},
            "schedule_changes_from_emails": self.store.query(
                "SELECT id, change_type, status, course_name, course_start, email_subject, explanation, seen_at "
                "FROM agent_schedule_changes WHERE owner_id = %s ORDER BY created_at DESC LIMIT 10",
                (owner,),
            ),
            "orientation": "Questionnaire interactif, aucune donnée stockée.",
            "pending_confirmations": self.store.pending(owner),
            "recent_actions": self.store.history(owner, 5),
        }

    async def get_statistics(self, ctx: ToolContext, args: StatisticsArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        module = args.module or "all"
        now = self._now()
        stats: dict[str, Any] = {}
        if module in {"all", "tasks"}:
            tasks = self.store.list_rows("agent_tasks", owner)
            by_priority: dict[str, int] = defaultdict(int)
            by_course: dict[str, int] = defaultdict(int)
            for task in tasks:
                by_priority[task["priority"]] += 1
                by_course[task["course"]] += 1
            stats["tasks"] = {
                "total": len(tasks), "done": sum(t["done"] for t in tasks), "pending": sum(not t["done"] for t in tasks),
                "by_priority": dict(by_priority), "by_course": dict(by_course),
                "in_trash": len(self.store.list_rows("agent_tasks", owner, deleted=True)),
            }
        if module in {"all", "association_events"}:
            events = self.store.list_rows("agent_association_events", owner)
            by_cat: dict[str, int] = defaultdict(int)
            for event in events:
                by_cat[event["category"]] += 1
            stats["association_events"] = {
                "total": len(events), "in_planning": sum(e["in_planning"] for e in events), "by_category": dict(by_cat),
                "upcoming": sum(1 for e in events if e.get("event_date") and e["event_date"] >= now.date().isoformat()),
            }
        if module in {"all", "calendar_events"}:
            week = self._calendar_events(owner, now, now + dt.timedelta(days=7))
            month = self._calendar_events(owner, now, now + dt.timedelta(days=30))
            stats["calendar_events"] = {"next_7_days": len(week), "next_30_days": len(month)}
        if module in {"all", "emails"}:
            stats["emails"] = {"mailbox": await self._mailbox(), "insia_overlay": self.store.email_meta_stats(owner)}
        if module in {"all", "agent"}:
            history = self.store.history(owner, 500)
            outcomes: dict[str, int] = defaultdict(int)
            for entry in history:
                outcomes[entry["outcome"]] += 1
            stats["agent"] = {"actions_logged": len(history), "by_outcome": dict(outcomes), "pending_confirmations": len(self.store.pending(owner))}
        return stats

    async def analyze_data(self, ctx: ToolContext, args: AnalyzeArgs) -> dict[str, Any]:
        owner = ctx.owner_id
        now = self._now()
        tasks = self.store.list_rows("agent_tasks", owner)
        assoc = self.store.list_rows("agent_association_events", owner)
        if args.analysis == "overview":
            return {"statistics": await self.get_statistics(ctx, StatisticsArgs(module="all"))}
        if args.analysis == "missing_information":
            issues = []
            for t in tasks:
                missing = [f for f in ("instructions", "estimated_time") if not t.get(f)]
                if t.get("due") in (None, "", "À planifier"):
                    missing.append("due")
                if missing:
                    issues.append({"module": "tasks", "id": t["id"], "title": t["title"], "missing": missing})
            for e in assoc:
                missing = [f for f in ("event_date", "place", "association", "event_time") if not e.get(f)]
                if missing:
                    issues.append({"module": "association_events", "id": e["id"], "title": e["title"], "missing": missing})
            for e in self._calendar_events(owner, now, now + dt.timedelta(days=30)):
                if not e.get("location"):
                    issues.append({"module": "calendar_events", "id": e["id"], "title": e["title"], "missing": ["location"]})
            try:
                unclassified = (await self.search_emails(ctx, SearchEmailsArgs(unclassified_only=True, limit=100)))["count"]
            except ToolError:
                unclassified = None
            return {"issues": issues, "count": len(issues), "recent_emails_unclassified": unclassified}
        if args.analysis == "inconsistencies":
            issues = []
            for t in tasks:
                if t["done"] and t["priority"] == "Urgent":
                    issues.append({"module": "tasks", "id": t["id"], "issue": "Tâche terminée encore marquée Urgent"})
            seen: dict[str, int] = {}
            for t in tasks:
                key = t["title"].strip().lower()
                if key in seen:
                    issues.append({"module": "tasks", "id": t["id"], "issue": f"Doublon probable de la tâche {seen[key]}"})
                seen.setdefault(key, t["id"])
            for e in assoc:
                if e.get("in_planning") and e.get("event_date") and e["event_date"] < now.date().isoformat():
                    issues.append({"module": "association_events", "id": e["id"], "issue": "Événement passé encore dans le planning"})
            for e in self._calendar_events(owner, now - dt.timedelta(days=30), now + dt.timedelta(days=60)):
                if dt.datetime.fromisoformat(e["end_at"]) <= dt.datetime.fromisoformat(e["start_at"]):
                    issues.append({"module": "calendar_events", "id": e["id"], "issue": "Fin avant le début"})
            categories = self._categories(owner)
            for uid, meta in self.store.email_meta(owner).items():
                if meta.get("category_slug") and meta["category_slug"] not in categories:
                    issues.append({"module": "emails", "id": uid, "issue": f"Catégorie supprimée : {meta['category_slug']}"})
                if meta.get("is_spam") and meta.get("priority") in {"haute", "urgente"}:
                    issues.append({"module": "emails", "id": uid, "issue": "Spam marqué prioritaire"})
            return {"issues": issues, "count": len(issues)}
        if args.analysis == "pending_items":
            try:
                needs_reply = (await self.search_emails(ctx, SearchEmailsArgs(needs_reply=True, limit=50)))["emails"]
            except ToolError as error:
                needs_reply = {"error": str(error)}
            return {
                "tasks_pending": [t for t in tasks if not t["done"]],
                "emails_needing_reply": needs_reply,
                "drafts": self.store.list_rows("agent_email_drafts", owner),
                "confirmations": self.store.pending(owner),
            }
        if args.analysis == "email_duplicates":
            summaries = await self._mail_call(self.mail.recent(300))
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for s in summaries:
                key = s.message_id or f"{_normalize_subject(s.subject)}|{s.sender.address.lower()}"
                groups[key].append({"uid": s.uid, "subject": s.subject, "from": s.sender.address, "date": s.date})
            by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for s in summaries:
                by_subject[f"{_normalize_subject(s.subject)}|{s.sender.address.lower()}|{(s.date or '')[:10]}"].append(
                    {"uid": s.uid, "subject": s.subject, "from": s.sender.address, "date": s.date}
                )
            exact = [g for g in groups.values() if len(g) > 1]
            probable = [g for g in by_subject.values() if len(g) > 1 and g not in exact]
            return {
                "scanned": len(summaries),
                "exact_duplicates": exact,
                "probable_duplicates_same_day": probable,
                "hint": "Garder le plus ancien UID de chaque groupe ; delete_item(emails) les envoie dans la corbeille INSIA.",
            }
        if args.analysis == "unanswered_emails":
            since = (now - dt.timedelta(days=30)).date()
            summaries = await self._mail_call(self.mail.search(MailSearch(unanswered_only=True, since=since, limit=200)))
            automated = re.compile(r"no-?reply|newsletter|notification|mailer|bounce|news@|info@|ne-pas-repondre", re.I)
            meta = self.store.email_meta(owner, [s.uid for s in summaries])
            candidates = [
                {"uid": s.uid, "subject": s.subject, "from": s.sender.address, "date": s.date, "needs_reply": (meta.get(s.uid) or {}).get("needs_reply")}
                for s in summaries
                if not automated.search(s.sender.address) and not (meta.get(s.uid) or {}).get("is_spam")
                and (meta.get(s.uid) or {}).get("needs_reply") is not False
            ]
            return {
                "period": "30 derniers jours",
                "unanswered_total": len(summaries),
                "likely_need_reply": candidates[:60],
                "hint": "Lis les candidats (read_email) pour confirmer ; marque needs_reply via classify_emails.",
            }
        # upcoming_deadlines
        return {
            "tasks": [t for t in tasks if not t["done"]],
            "association_events": [e for e in assoc if e.get("event_date") and e["event_date"] >= now.date().isoformat()][:20],
            "calendar_next_7_days": self._calendar_events(owner, now, now + dt.timedelta(days=7)),
        }

    # -- navigation & permissions ---------------------------------------

    def navigate_interface(self, ctx: ToolContext, args: NavigateArgs, run: AgentRun) -> dict[str, Any]:
        module = MODULES[args.module]
        url = module["url"]
        if args.module == "emails" and args.item_id:
            url = f"/?view=emails&email={args.item_id}"
        run.navigation = {"url": url, "label": module["label"]}
        return {
            "url": url,
            "module": {"id": args.module, **module},
            "all_modules": {key: {"label": value["label"], "url": value["url"]} for key, value in MODULES.items()},
            "relations": RELATIONS,
            "note": "Un bouton « Ouvrir » vers cette page est proposé à l'utilisateur.",
        }

    def manage_permissions(self, ctx: ToolContext, args: PermissionsArgs, registry: AgentToolRegistry) -> dict[str, Any]:
        levels = registry.levels_overview()
        result: dict[str, Any] = {
            "owner_id": ctx.owner_id,
            "policy": registry.policy.as_dict(),
            "rules": [
                "Lecture et analyse : directes.",
                "Création / modification / mise en corbeille : directes si autorisées.",
                f"Suppression définitive, suppression calendrier, suppressions de plus de {BULK_CONFIRM_THRESHOLD} éléments : confirmation explicite via l'interface.",
                "Envoi d'email : désactivé (brouillons uniquement).",
                "La boîte mail INSA réelle n'est jamais modifiée.",
            ],
        }
        if args.tool_name:
            if args.tool_name not in levels:
                raise ToolError(f"Outil inconnu : {args.tool_name}", code="not_found")
            level = levels[args.tool_name]
            concrete = registry.level(args.tool_name, {})
            result["tool"] = {
                "name": args.tool_name,
                "level": level,
                "allowed": registry.policy.allows(concrete),
                "requires_confirmation": concrete == SENSITIVE,
            }
        else:
            result["tools"] = levels
        return result

    def history(self, ctx: ToolContext, args: HistoryArgs) -> dict[str, Any]:
        return {"history": self.store.history(ctx.owner_id, _limit(args.limit, 30, 200))}


# ------------------------------------------------------ schedule changes


class ScheduleTools:
    def __init__(self, watcher: ScheduleWatcher, calendar: CalendarService, timezone: ZoneInfo) -> None:
        self.watcher = watcher
        self.calendar = calendar
        self.tz = timezone

    def _day(self, value: dt.date | None) -> dt.datetime | None:
        return dt.datetime.combine(value, dt.time.min, self.tz) if value else None

    async def scan(self, ctx: ToolContext, args: ScanScheduleArgs) -> dict[str, Any]:
        if self.watcher.analyzer is None:
            raise ToolError("Analyse impossible : OPENAI_API_KEY n'est pas configurée.", code="configuration_error")
        result = await self.watcher.scan(ctx.owner_id, days=_limit(args.days, 14, 60))
        if result.get("error"):
            raise ToolError(result["error"], code="mail_error")
        if result.get("skipped"):
            return {
                "analysis_performed": False,
                "emails_analysed": 0,
                "reason": result["message"],
                "instruction": "Dis à l'utilisateur qu'AUCUN email n'a été analysé et pourquoi.",
            }
        return {"analysis_performed": True, **result}

    def list(self, ctx: ToolContext, args: ListScheduleChangesArgs) -> dict[str, Any]:
        rows = self.watcher.changes(
            ctx.owner_id, status=args.status, change_type=args.change_type, since=self._day(args.since),
            until=self._day(args.until), unseen_only=bool(args.unseen_only), limit=_limit(args.limit, 30, 200),
        )
        return {"count": len(rows), "changes": rows}

    def explain(self, ctx: ToolContext, args: ExplainScheduleChangeArgs) -> dict[str, Any]:
        if args.change_id:
            record = self.watcher.change(ctx.owner_id, args.change_id)
            if record is None:
                raise ToolError("Changement introuvable.", code="not_found")
            records = [record]
        elif args.event_id:
            records = self.watcher.changes(ctx.owner_id, event_id=args.event_id, limit=20)
            if not records:
                return {"changes": [], "message": "Aucun changement reçu par email pour ce cours."}
        else:
            raise ToolError("Indique change_id ou event_id.", code="invalid_arguments")
        current = None
        if records[0].get("event_id"):
            event = self.calendar.get_event(ctx.owner_id, records[0]["event_id"])
            current = EventRead.model_validate(event).model_dump(mode="json") if event else None
        return {"changes": records, "current_event": current}

    def course_status(self, ctx: ToolContext, args: CourseStatusArgs) -> dict[str, Any]:
        start = self._day(args.date)
        assert start is not None
        end = start + dt.timedelta(days=1)
        events = self.calendar.list_events(ctx.owner_id, start, end)
        changes = self.watcher.changes(ctx.owner_id, since=start - dt.timedelta(days=60), limit=500)
        by_event: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for change in changes:
            if change.get("event_id"):
                by_event[int(change["event_id"])].append(change)
        courses = []
        for event in events:
            related = by_event.get(event.id or 0, [])
            courses.append({
                "event": EventRead.model_validate(event).model_dump(mode="json"),
                "cancelled": event.title.startswith("[ANNULÉ]"),
                "changes": [{k: c[k] for k in ("id", "label", "status_label", "email_subject", "email_from", "explanation", "evidence")} for c in related],
            })
        moved_away = [
            c for c in changes
            if c["status"] == "applied" and c.get("before")
            and c["before"].get("start_at", "")[:10] == args.date.isoformat()
            and (c.get("after") or {}).get("start_at", "")[:10] != args.date.isoformat()
        ]
        pending = [c for c in changes if c["status"] == "needs_confirmation"]
        return {"date": args.date.isoformat(), "courses": courses, "moved_away_from_this_day": moved_away, "pending_confirmations": pending}

    def apply(self, ctx: ToolContext, args: ApplyScheduleChangeArgs) -> dict[str, Any]:
        try:
            record = self.watcher.apply_change(ctx.owner_id, args.change_id, args.event_id)
        except LookupError as error:
            raise ToolError(str(error), code="not_found") from error
        except ValueError as error:
            raise ToolError(str(error), code="invalid_arguments") from error
        if record["status"] != "applied":
            raise ToolError(f"Le changement n'a pas pu être appliqué : {record['explanation']}", code="apply_failed")
        return {"applied": True, "change": record}

    def revert(self, ctx: ToolContext, args: ScheduleChangeIdArgs) -> dict[str, Any]:
        try:
            return {"reverted": True, "change": self.watcher.revert_change(ctx.owner_id, args.change_id)}
        except LookupError as error:
            raise ToolError(str(error), code="not_found") from error
        except ValueError as error:
            raise ToolError(str(error), code="invalid_arguments") from error

    def dismiss(self, ctx: ToolContext, args: ScheduleChangeIdArgs) -> dict[str, Any]:
        try:
            return {"dismissed": True, "change": self.watcher.dismiss_change(ctx.owner_id, args.change_id)}
        except LookupError as error:
            raise ToolError(str(error), code="not_found") from error
        except ValueError as error:
            raise ToolError(str(error), code="invalid_arguments") from error


# ----------------------------------------------------------- registry build


def create_agent_registry(
    store: AgentStore,
    mail: MailReader,
    calendar: CalendarService,
    timezone: ZoneInfo,
    policy: PermissionPolicy | None = None,
    *,
    analyzer: Analyzer | None = None,
    task_analyzer: TaskAnalyzer | None = None,
    profile: str = "",
) -> AgentToolRegistry:
    run = AgentRun()
    registry = AgentToolRegistry(store, policy or PermissionPolicy.from_environment(), run)
    kit = AgentToolkit(store, mail, calendar, timezone)
    watcher = ScheduleWatcher(store, mail, calendar, analyzer, timezone, profile=profile)
    registry.watcher = watcher  # type: ignore[attr-defined]
    calendar_registry = create_calendar_tool_registry(calendar)
    sync_definition = calendar_registry._definitions["calendar_sync"]  # noqa: SLF001

    async def sync_then_reconcile(context: ToolContext, arguments: Any) -> Any:
        # An ICS sync re-imports the official timetable: re-apply email changes.
        result = await sync_definition.handler(context, arguments)
        return {**result, "email_changes_reconciliation": watcher.reconcile(context.owner_id)}

    calendar_registry._definitions["calendar_sync"] = type(sync_definition)(  # noqa: SLF001
        sync_definition.name, sync_definition.description, sync_definition.input_model, sync_then_reconcile,
    )
    registry.adopt(calendar_registry, CALENDAR_LEVELS, CALENDAR_SUMMARIES)

    schedule = ScheduleTools(watcher, calendar, timezone)
    registry.add("scan_schedule_changes", "Analyse les nouveaux emails pour détecter les changements de cours (annulation, report, horaire, salle, enseignant, remplacement, séance exceptionnelle, modalité) et met à jour le planning. Les cas ambigus attendent une confirmation.", ScanScheduleArgs, schedule.scan, level=WRITE)
    registry.add("list_schedule_changes", "Liste les changements de cours détectés dans les emails (filtres : statut, type, période, non vus).", ListScheduleChangesArgs, schedule.list, level=READ)
    registry.add("explain_schedule_change", "Explique un changement : email source, citation, avant/après, raison de la décision.", ExplainScheduleChangeArgs, schedule.explain, level=READ)
    registry.add("get_course_status", "État des cours d'un jour : maintenus, annulés, déplacés, changements en attente.", CourseStatusArgs, schedule.course_status, level=READ)
    registry.add("apply_schedule_change", "Applique un changement en attente (après confirmation de l'utilisateur). event_id : cours choisi quand c'était ambigu.", ApplyScheduleChangeArgs, schedule.apply, level=SENSITIVE,
                 summary=lambda a: f"Appliquer au planning le changement n°{a.get('change_id')}" + (f" sur le cours n°{a['event_id']}" if a.get("event_id") else ""))
    registry.add("revert_schedule_change", "Annule un changement appliqué et restaure le cours tel qu'il était.", ScheduleChangeIdArgs, schedule.revert, level=WRITE)
    registry.add("dismiss_schedule_change", "Rejette un changement en attente (il ne sera pas appliqué).", ScheduleChangeIdArgs, schedule.dismiss, level=WRITE)

    task_watcher = EmailTaskWatcher(store, mail, task_analyzer, timezone, profile=profile)
    registry.task_watcher = task_watcher  # type: ignore[attr-defined]

    async def scan_tasks(ctx: ToolContext, args: ScanEmailTasksArgs) -> dict[str, Any]:
        if task_watcher.analyzer is None:
            raise ToolError("Analyse impossible : OPENAI_API_KEY n'est pas configurée.", code="configuration_error")
        result = await task_watcher.scan(ctx.owner_id, days=_limit(args.days, 14, 60))
        if result.get("error"):
            raise ToolError(result["error"], code="mail_error")
        return result

    def list_tasks(ctx: ToolContext, args: ListEmailTasksArgs) -> dict[str, Any]:
        rows = task_watcher.detections(ctx.owner_id, status=args.status, unseen_only=bool(args.unseen_only), limit=_limit(args.limit, 30, 200))
        return {"count": len(rows), "detections": rows}

    def create_from_email(ctx: ToolContext, args: EmailTaskIdArgs) -> dict[str, Any]:
        try:
            return {"created": True, "detection": task_watcher.create_from_detection(ctx.owner_id, args.detection_id)}
        except LookupError as error:
            raise ToolError(str(error), code="not_found") from error
        except ValueError as error:
            raise ToolError(str(error), code="invalid_arguments") from error

    def dismiss_task(ctx: ToolContext, args: EmailTaskIdArgs) -> dict[str, Any]:
        try:
            return {"dismissed": True, "detection": task_watcher.dismiss(ctx.owner_id, args.detection_id)}
        except LookupError as error:
            raise ToolError(str(error), code="not_found") from error
        except ValueError as error:
            raise ToolError(str(error), code="invalid_arguments") from error

    registry.add("scan_email_tasks", "Analyse les nouveaux emails et crée automatiquement les tâches à faire (devoirs, rendus, inscriptions, formulaires, documents, paiements, réponses attendues), avec échéance et email source. Les cas incertains attendent une confirmation.", ScanEmailTasksArgs, scan_tasks, level=WRITE)
    registry.add("list_email_tasks", "Liste les tâches détectées dans les emails (créées, en attente, ignorées, doublons) avec l'email source et la citation.", ListEmailTasksArgs, list_tasks, level=READ)
    registry.add("create_task_from_email", "Crée la tâche d'une détection en attente (après confirmation de l'utilisateur).", EmailTaskIdArgs, create_from_email, level=SENSITIVE,
                 summary=lambda a: f"Créer la tâche détectée n°{a.get('detection_id')}")
    registry.add("dismiss_email_task", "Rejette une tâche détectée en attente.", EmailTaskIdArgs, dismiss_task, level=WRITE)

    add = registry.add
    add("search_global", "Recherche dans toute l'application : tâches, événements associatifs, calendrier, emails, catégories, brouillons, modules.", SearchGlobalArgs, kit.search_global, level=READ)
    add("read_dashboard", "Lit l'ensemble du tableau de bord : cours du jour, tâches, état de la boîte mail, stats de classement, associations, confirmations en attente, dernières actions.", NoArgs, kit.read_dashboard, level=READ)
    add("navigate_interface", "Décrit un module de l'interface (sections, champs, actions, relations) et propose à l'utilisateur d'ouvrir la page.", NavigateArgs, lambda c, a: kit.navigate_interface(c, a, run), level=READ)
    add("read_module", "Lit les données d'un module (tasks, association_events, email_categories, email_drafts, emails, calendar_events, trash = corbeille, history = historique).", ReadModuleArgs, kit.read_module, level=READ)
    add("read_details", "Détails d'un élément (email complet avec conversation, tâche, événement...).", ReadDetailsArgs, kit.read_details, level=READ)
    add("create_item", "Crée un élément (tâche, événement associatif, catégorie d'email, brouillon). Pour le calendrier, utiliser calendar_create_event.", CreateItemArgs, kit.create_item, level=WRITE, summary=lambda a: f"Créer dans {a.get('module')}")
    add("update_item", "Modifie un élément (statut, priorité, catégorie, champs...). Pour un email : métadonnées INSIA. Pour le calendrier, utiliser calendar_update_event.", UpdateItemArgs, kit.update_item, level=WRITE)
    add("delete_item", "Supprime un ou plusieurs éléments. Par défaut : corbeille restaurable. permanent=true, calendrier ou plus de 20 éléments : confirmation de l'utilisateur requise.", DeleteItemArgs, kit.delete_item, level=_delete_level, summary=_delete_summary)
    add("restore_item", "Restaure des éléments depuis la corbeille (emails : retour en boîte de réception, ou désarchivage).", RestoreItemArgs, kit.restore_item, level=WRITE)
    add("list_categories", "Arborescence des catégories et sous-catégories d'emails avec le nombre d'emails classés.", NoArgs, kit.list_categories, level=READ)
    add("manage_categories", "Crée, renomme/modifie, supprime (avec réaffectation des emails) ou restaure une catégorie ou sous-catégorie d'emails.", ManageCategoriesArgs, kit.manage_categories, level=WRITE)
    add("search_emails", "Recherche/liste les emails : mot-clé, expéditeur, objet, dates, non lus, sans réponse, catégorie INSIA, non classés, priorité, étiquette, archivés, corbeille.", SearchEmailsArgs, kit.search_emails, level=READ)
    add("read_email", "Lit le contenu intégral d'1 à 10 emails (texte, destinataires, pièces jointes, conversation).", ReadEmailArgs, kit.read_email, level=READ)
    add("classify_emails", "Applique le classement que TU as décidé après avoir compris les emails : catégorie, priorité, étiquettes, besoin de réponse, spam, type, résumé (100 max par appel).", ClassifyEmailsArgs, kit.classify_emails, level=WRITE)
    add("archive_email", "Archive (ou désarchive) des emails dans INSIA.", ArchiveEmailArgs, kit.archive_email, level=WRITE)
    add("send_email", "Prépare un email ou une réponse. L'envoi réel est désactivé : crée un brouillon que l'utilisateur relit.", SendEmailArgs, kit.send_email, level=WRITE)
    add("analyze_data", "Analyses : overview, missing_information, inconsistencies, pending_items, email_duplicates, unanswered_emails, upcoming_deadlines.", AnalyzeArgs, kit.analyze_data, level=READ)
    add("get_statistics", "Statistiques chiffrées par module (emails, tâches, associations, calendrier, actions de l'agent).", StatisticsArgs, kit.get_statistics, level=READ)
    add("manage_permissions", "Vérifie les autorisations : politique, niveau de chaque outil, ce qui demande une confirmation.", PermissionsArgs, lambda c, a: kit.manage_permissions(c, a, registry), level=READ)
    add("get_action_history", "Historique des actions effectuées par l'assistant (succès, erreurs, refus, confirmations).", HistoryArgs, kit.history, level=READ)
    return registry
