"""PostgreSQL persistence for the agent-managed modules.

Tables (all owner-scoped, created on first use):

* ``agent_tasks``               – "Mes tâches"
* ``agent_association_events``  – "Associations"
* ``agent_email_categories``    – email categories and sub-categories
* ``agent_email_meta``          – INSIA overlay on real emails (category,
                                  priority, labels, archive/trash...)
* ``agent_email_drafts``        – reply drafts (never sent)
* ``agent_action_log``          – history of every tool call
* ``agent_pending_actions``     – sensitive actions waiting for confirmation

Rows are soft-deleted (``deleted_at``) so they can be restored; a permanent
purge is a sensitive action that requires an explicit confirmation.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from contextlib import closing
from typing import Any

SYSTEM_CATEGORIES: list[tuple[str, str, str]] = [
    ("stage", "Offres de stage & Recrutement", "emerald"),
    ("departement", "Mon département", "blue"),
    ("association", "Associations & Vie étudiante", "purple"),
    ("urgence", "Urgences & Important", "rose"),
    ("cours", "Cours & Campus", "amber"),
    ("autre", "Autres", "slate"),
]

TASK_FIELDS = (
    "title", "course", "due", "priority", "done", "instructions", "estimated_time",
    "due_at", "source_email_uid",
)
ASSOCIATION_FIELDS = (
    "title", "association", "event_date", "event_time", "place", "category",
    "description", "source_email_uid", "in_planning",
)
CATEGORY_FIELDS = ("name", "parent_slug", "color", "description")
DRAFT_FIELDS = ("in_reply_to_uid", "to_address", "cc_address", "subject", "body", "status")
EMAIL_META_FIELDS = (
    "category_slug", "priority", "labels", "status", "needs_reply", "is_spam",
    "kind", "summary",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    title TEXT NOT NULL,
    course TEXT NOT NULL DEFAULT 'Personnel',
    due TEXT NOT NULL DEFAULT 'À planifier',
    priority TEXT NOT NULL DEFAULT 'Normal',
    done BOOLEAN NOT NULL DEFAULT FALSE,
    instructions TEXT NOT NULL DEFAULT '',
    estimated_time TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_association_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    title TEXT NOT NULL,
    association TEXT NOT NULL DEFAULT '',
    event_date DATE,
    event_time TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'Vie étudiante',
    description TEXT NOT NULL DEFAULT '',
    source_email_uid BIGINT,
    in_planning BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_email_categories (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    parent_slug TEXT,
    color TEXT NOT NULL DEFAULT 'slate',
    description TEXT NOT NULL DEFAULT '',
    is_system BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,
    UNIQUE (owner_id, slug)
);
CREATE TABLE IF NOT EXISTS agent_email_meta (
    owner_id BIGINT NOT NULL,
    uid BIGINT NOT NULL,
    category_slug TEXT,
    priority TEXT NOT NULL DEFAULT 'normale',
    labels TEXT[] NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'inbox',
    needs_reply BOOLEAN,
    is_spam BOOLEAN NOT NULL DEFAULT FALSE,
    kind TEXT,
    summary TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    status_before_trash TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,
    PRIMARY KEY (owner_id, uid)
);
CREATE TABLE IF NOT EXISTS agent_email_drafts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    in_reply_to_uid BIGINT,
    to_address TEXT NOT NULL DEFAULT '',
    cc_address TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'brouillon',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_action_log (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    tool TEXT NOT NULL,
    arguments JSONB NOT NULL DEFAULT '{}',
    outcome TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_pending_actions (
    id TEXT PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    tool TEXT NOT NULL,
    arguments JSONB NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_schedule_changes (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    email_uid BIGINT,
    email_message_id TEXT NOT NULL DEFAULT '',
    email_subject TEXT NOT NULL DEFAULT '',
    email_from TEXT NOT NULL DEFAULT '',
    email_date TIMESTAMPTZ,
    change_type TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0,
    course_name TEXT NOT NULL DEFAULT '',
    course_start TIMESTAMPTZ,
    event_id BIGINT,
    event_uid TEXT,
    candidates JSONB NOT NULL DEFAULT '[]',
    proposed JSONB NOT NULL DEFAULT '{}',
    before JSONB,
    after JSONB,
    evidence TEXT NOT NULL DEFAULT '',
    explanation TEXT NOT NULL DEFAULT '',
    pending_action_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at TIMESTAMPTZ,
    seen_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_processed_emails (
    owner_id BIGINT NOT NULL,
    uid BIGINT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, uid)
);
CREATE TABLE IF NOT EXISTS agent_mail_cursor (
    owner_id BIGINT PRIMARY KEY,
    last_uid BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS due_at TIMESTAMPTZ;
ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS source_email_uid BIGINT;
CREATE TABLE IF NOT EXISTS agent_email_tasks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    email_uid BIGINT,
    email_message_id TEXT NOT NULL DEFAULT '',
    email_subject TEXT NOT NULL DEFAULT '',
    email_from TEXT NOT NULL DEFAULT '',
    email_date TIMESTAMPTZ,
    kind TEXT NOT NULL DEFAULT 'autre',
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    proposed JSONB NOT NULL DEFAULT '{}',
    due_at TIMESTAMPTZ,
    confidence REAL NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '',
    explanation TEXT NOT NULL DEFAULT '',
    task_id BIGINT,
    pending_action_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    seen_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS agent_task_processed_emails (
    owner_id BIGINT NOT NULL,
    uid BIGINT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, uid)
);
CREATE TABLE IF NOT EXISTS agent_task_cursor (
    owner_id BIGINT PRIMARY KEY,
    last_uid BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_email_tasks_owner ON agent_email_tasks (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS agent_schedule_changes_owner ON agent_schedule_changes (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS agent_email_meta_category ON agent_email_meta (owner_id, category_slug);
CREATE INDEX IF NOT EXISTS agent_action_log_owner ON agent_action_log (owner_id, created_at DESC);
"""

# Table name -> (allowed columns, ordering)
TABLES: dict[str, tuple[Sequence[str], str]] = {
    "agent_tasks": (TASK_FIELDS, "done, created_at DESC"),
    "agent_association_events": (ASSOCIATION_FIELDS, "event_date NULLS LAST, id"),
    "agent_email_categories": (CATEGORY_FIELDS, "is_system DESC, parent_slug NULLS FIRST, name"),
    "agent_email_drafts": (DRAFT_FIELDS, "updated_at DESC"),
}


def slugify(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")
    return slug or "categorie"


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, (dt.datetime, dt.date)):
            result[key] = value.isoformat()
        else:
            result[key] = value
    return result


class StoreError(Exception):
    def __init__(self, message: str, *, code: str = "store_error") -> None:
        super().__init__(message)
        self.code = code


class AgentStore:
    def __init__(self, database_url: str) -> None:
        if not database_url:
            raise RuntimeError("DATABASE_URL is required")
        import psycopg
        from psycopg.rows import dict_row

        self._psycopg = psycopg
        self._dict_row = dict_row
        self.database_url = database_url
        with closing(self._connect()) as connection:
            connection.execute(SCHEMA)
            connection.commit()

    def _connect(self):
        return self._psycopg.connect(self.database_url, row_factory=self._dict_row)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Run a parameterised statement (used by agent sub-modules)."""
        return self._query(sql, params)

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            cursor = connection.execute(sql, params)
            rows = cursor.fetchall() if cursor.description else []
            connection.commit()
            return [_jsonable(row) for row in rows]

    # -- generic CRUD ---------------------------------------------------

    def list_rows(
        self, table: str, owner_id: int, *, deleted: bool = False, limit: int = 200
    ) -> list[dict[str, Any]]:
        _, order = TABLES[table]
        condition = "deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL"
        return self._query(
            f"SELECT * FROM {table} WHERE owner_id = %s AND {condition} ORDER BY {order} LIMIT %s",
            (owner_id, limit),
        )

    def get_row(self, table: str, owner_id: int, row_id: int) -> dict[str, Any] | None:
        rows = self._query(
            f"SELECT * FROM {table} WHERE owner_id = %s AND id = %s", (owner_id, row_id)
        )
        return rows[0] if rows else None

    def insert_row(self, table: str, owner_id: int, values: dict[str, Any]) -> dict[str, Any]:
        allowed, _ = TABLES[table]
        clean = {k: v for k, v in values.items() if k in allowed and v is not None}
        columns = ["owner_id", *clean]
        placeholders = ", ".join(["%s"] * len(columns))
        rows = self._query(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) RETURNING *",
            (owner_id, *clean.values()),
        )
        return rows[0]

    def update_row(
        self, table: str, owner_id: int, row_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        allowed, _ = TABLES[table]
        clean = {k: v for k, v in values.items() if k in allowed}
        if not clean:
            return self.get_row(table, owner_id, row_id)
        assignments = ", ".join(f"{column} = %s" for column in clean)
        rows = self._query(
            f"UPDATE {table} SET {assignments}, updated_at = now() "
            "WHERE owner_id = %s AND id = %s AND deleted_at IS NULL RETURNING *",
            (*clean.values(), owner_id, row_id),
        )
        return rows[0] if rows else None

    def soft_delete(self, table: str, owner_id: int, row_id: int) -> bool:
        return bool(
            self._query(
                f"UPDATE {table} SET deleted_at = now() "
                "WHERE owner_id = %s AND id = %s AND deleted_at IS NULL RETURNING id",
                (owner_id, row_id),
            )
        )

    def restore(self, table: str, owner_id: int, row_id: int) -> bool:
        return bool(
            self._query(
                f"UPDATE {table} SET deleted_at = NULL, updated_at = now() "
                "WHERE owner_id = %s AND id = %s AND deleted_at IS NOT NULL RETURNING id",
                (owner_id, row_id),
            )
        )

    def purge(self, table: str, owner_id: int, row_id: int) -> bool:
        return bool(
            self._query(
                f"DELETE FROM {table} WHERE owner_id = %s AND id = %s RETURNING id",
                (owner_id, row_id),
            )
        )

    def search_rows(self, table: str, owner_id: int, text: str, limit: int = 20) -> list[dict[str, Any]]:
        allowed, order = TABLES[table]
        text_columns = [c for c in allowed if c not in {"done", "in_planning", "source_email_uid", "in_reply_to_uid", "event_date"}]
        condition = " OR ".join(f"{column}::text ILIKE %s" for column in text_columns)
        pattern = f"%{text}%"
        return self._query(
            f"SELECT * FROM {table} WHERE owner_id = %s AND deleted_at IS NULL "
            f"AND ({condition}) ORDER BY {order} LIMIT %s",
            (owner_id, *([pattern] * len(text_columns)), limit),
        )

    # -- email categories ----------------------------------------------

    def ensure_system_categories(self, owner_id: int) -> None:
        with closing(self._connect()) as connection:
            for slug, name, color in SYSTEM_CATEGORIES:
                connection.execute(
                    "INSERT INTO agent_email_categories (owner_id, slug, name, color, is_system) "
                    "VALUES (%s, %s, %s, %s, TRUE) ON CONFLICT (owner_id, slug) DO NOTHING",
                    (owner_id, slug, name, color),
                )
            connection.commit()

    def categories(self, owner_id: int, *, deleted: bool = False) -> list[dict[str, Any]]:
        self.ensure_system_categories(owner_id)
        return self.list_rows("agent_email_categories", owner_id, deleted=deleted)

    def category_by_slug(self, owner_id: int, slug: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT * FROM agent_email_categories WHERE owner_id = %s AND slug = %s AND deleted_at IS NULL",
            (owner_id, slug),
        )
        return rows[0] if rows else None

    def create_category(
        self, owner_id: int, name: str, parent_slug: str | None, color: str | None, description: str | None
    ) -> dict[str, Any]:
        self.ensure_system_categories(owner_id)
        if parent_slug and not self.category_by_slug(owner_id, parent_slug):
            raise StoreError(f"Catégorie parente inconnue : {parent_slug}", code="not_found")
        base = slugify(f"{parent_slug}-{name}" if parent_slug else name)
        existing = self._query(
            "SELECT * FROM agent_email_categories WHERE owner_id = %s AND slug = %s",
            (owner_id, base),
        )
        if existing:
            if existing[0]["deleted_at"] is None:
                raise StoreError(f"La catégorie « {name} » existe déjà ({base}).", code="conflict")
            self.restore("agent_email_categories", owner_id, existing[0]["id"])
            return self.update_row(
                "agent_email_categories", owner_id, existing[0]["id"],
                {"name": name, "parent_slug": parent_slug, "color": color or existing[0]["color"], "description": description or ""},
            ) or existing[0]
        rows = self._query(
            "INSERT INTO agent_email_categories (owner_id, slug, name, parent_slug, color, description) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (owner_id, base, name, parent_slug, color or "slate", description or ""),
        )
        return rows[0]

    def category_usage(self, owner_id: int, slug: str) -> dict[str, int]:
        emails = self._query(
            "SELECT count(*) AS n FROM agent_email_meta WHERE owner_id = %s AND category_slug = %s",
            (owner_id, slug),
        )[0]["n"]
        children = self._query(
            "SELECT count(*) AS n FROM agent_email_categories WHERE owner_id = %s AND parent_slug = %s AND deleted_at IS NULL",
            (owner_id, slug),
        )[0]["n"]
        return {"emails": int(emails), "sub_categories": int(children)}

    def reassign_category(self, owner_id: int, old: str, new: str | None) -> int:
        rows = self._query(
            "UPDATE agent_email_meta SET category_slug = %s, updated_at = now() "
            "WHERE owner_id = %s AND category_slug = %s RETURNING uid",
            (new, owner_id, old),
        )
        return len(rows)

    # -- email overlay --------------------------------------------------

    def email_meta(self, owner_id: int, uids: Iterable[int] | None = None) -> dict[int, dict[str, Any]]:
        if uids is None:
            rows = self._query("SELECT * FROM agent_email_meta WHERE owner_id = %s", (owner_id,))
        else:
            uid_list = list(uids)
            if not uid_list:
                return {}
            rows = self._query(
                "SELECT * FROM agent_email_meta WHERE owner_id = %s AND uid = ANY(%s)",
                (owner_id, uid_list),
            )
        return {int(row["uid"]): row for row in rows}

    def upsert_email_meta(
        self, owner_id: int, uid: int, values: dict[str, Any], *, subject: str = "", sender: str = ""
    ) -> dict[str, Any]:
        clean = {k: v for k, v in values.items() if k in EMAIL_META_FIELDS}
        columns = ["owner_id", "uid", "subject", "sender", *clean]
        params = [owner_id, uid, subject, sender, *clean.values()]
        updates = [f"{c} = EXCLUDED.{c}" for c in clean]
        if subject:
            updates.append("subject = EXCLUDED.subject")
        if sender:
            updates.append("sender = EXCLUDED.sender")
        updates.append("updated_at = now()")
        rows = self._query(
            f"INSERT INTO agent_email_meta ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))}) "
            f"ON CONFLICT (owner_id, uid) DO UPDATE SET {', '.join(updates)} RETURNING *",
            params,
        )
        return rows[0]

    def trash_email(self, owner_id: int, uid: int, subject: str = "", sender: str = "") -> dict[str, Any]:
        current = self.email_meta(owner_id, [uid]).get(uid)
        before = current["status"] if current and current["status"] != "trash" else "inbox"
        row = self.upsert_email_meta(owner_id, uid, {"status": "trash"}, subject=subject, sender=sender)
        self._query(
            "UPDATE agent_email_meta SET status_before_trash = %s WHERE owner_id = %s AND uid = %s",
            (before, owner_id, uid),
        )
        return row

    def restore_email(self, owner_id: int, uid: int) -> dict[str, Any] | None:
        rows = self._query(
            "UPDATE agent_email_meta SET status = COALESCE(status_before_trash, 'inbox'), "
            "status_before_trash = NULL, deleted_at = NULL, updated_at = now() "
            "WHERE owner_id = %s AND uid = %s AND status IN ('trash', 'archived') RETURNING *",
            (owner_id, uid),
        )
        return rows[0] if rows else None

    def emails_by_status(self, owner_id: int, status: str) -> list[dict[str, Any]]:
        return self._query(
            "SELECT * FROM agent_email_meta WHERE owner_id = %s AND status = %s ORDER BY updated_at DESC",
            (owner_id, status),
        )

    def email_meta_stats(self, owner_id: int) -> dict[str, Any]:
        rows = self._query(
            "SELECT status, category_slug, priority, needs_reply, is_spam, count(*) AS n "
            "FROM agent_email_meta WHERE owner_id = %s GROUP BY 1, 2, 3, 4, 5",
            (owner_id,),
        )
        stats: dict[str, Any] = {"by_status": {}, "by_category": {}, "by_priority": {}, "needs_reply": 0, "spam": 0, "classified": 0}
        for row in rows:
            n = int(row["n"])
            stats["by_status"][row["status"]] = stats["by_status"].get(row["status"], 0) + n
            if row["category_slug"]:
                stats["by_category"][row["category_slug"]] = stats["by_category"].get(row["category_slug"], 0) + n
                stats["classified"] += n
            stats["by_priority"][row["priority"]] = stats["by_priority"].get(row["priority"], 0) + n
            if row["needs_reply"]:
                stats["needs_reply"] += n
            if row["is_spam"]:
                stats["spam"] += n
        return stats

    # -- history & confirmations ---------------------------------------

    def log_action(self, owner_id: int, tool: str, arguments: dict[str, Any], outcome: str, message: str = "") -> None:
        self._query(
            "INSERT INTO agent_action_log (owner_id, tool, arguments, outcome, message) VALUES (%s, %s, %s, %s, %s)",
            (owner_id, tool, json.dumps(arguments, default=str), outcome, message[:2000]),
        )

    def history(self, owner_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return self._query(
            "SELECT * FROM agent_action_log WHERE owner_id = %s ORDER BY created_at DESC LIMIT %s",
            (owner_id, limit),
        )

    def create_pending(self, owner_id: int, tool: str, arguments: dict[str, Any], summary: str) -> dict[str, Any]:
        rows = self._query(
            "INSERT INTO agent_pending_actions (id, owner_id, tool, arguments, summary) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (uuid.uuid4().hex, owner_id, tool, json.dumps(arguments, default=str), summary),
        )
        return rows[0]

    def pending(self, owner_id: int) -> list[dict[str, Any]]:
        return self._query(
            "SELECT * FROM agent_pending_actions WHERE owner_id = %s AND status = 'pending' "
            "AND created_at > now() - interval '1 day' ORDER BY created_at",
            (owner_id,),
        )

    def resolve_pending(self, owner_id: int, action_id: str, status: str) -> dict[str, Any] | None:
        rows = self._query(
            "UPDATE agent_pending_actions SET status = %s, resolved_at = now() "
            "WHERE owner_id = %s AND id = %s AND status = 'pending' "
            "AND created_at > now() - interval '1 day' RETURNING *",
            (status, owner_id, action_id),
        )
        return rows[0] if rows else None
