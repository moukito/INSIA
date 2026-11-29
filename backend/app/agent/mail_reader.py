"""Read-only access to the user's real mailbox over IMAP.

The mailbox is never modified: it is opened with ``EXAMINE`` (``readonly=True``)
and messages are fetched with ``BODY.PEEK`` so even the \\Seen flag is left
untouched. Every organisation action (category, archive, trash...) lives in the
INSIA database instead (see ``store.py``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import imaplib
import re
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Iterator, Protocol

HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES"
_UID_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_SIZE_RE = re.compile(rb"RFC822\.SIZE (\d+)")


class MailError(Exception):
    def __init__(self, message: str, *, code: str = "mail_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class Address:
    name: str
    address: str


@dataclass(slots=True)
class EmailSummary:
    uid: int
    subject: str
    sender: Address
    to: list[Address]
    cc: list[Address]
    date: str | None
    unread: bool
    answered: bool
    flagged: bool
    size: int
    message_id: str
    in_reply_to: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class Attachment:
    filename: str
    content_type: str
    size: int


@dataclass(slots=True)
class EmailDetail(EmailSummary):
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    references: list[str] = field(default_factory=list)


class MailReader(Protocol):
    @property
    def configured(self) -> bool: ...
    async def mailbox_status(self) -> dict[str, int]: ...
    async def recent(self, limit: int) -> list[EmailSummary]: ...
    async def search(self, criteria: "MailSearch") -> list[EmailSummary]: ...
    async def read(self, uids: list[int], max_chars: int) -> list[EmailDetail]: ...
    async def headers(self, uids: list[int]) -> list[EmailSummary]: ...


@dataclass(slots=True)
class MailSearch:
    text: str | None = None
    sender: str | None = None
    subject: str | None = None
    since: dt.date | None = None
    before: dt.date | None = None
    unread_only: bool = False
    unanswered_only: bool = False
    flagged_only: bool = False
    limit: int = 30


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    parser.feed(value)
    text = html.unescape("".join(parser.parts))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\xa0]+", " ", text)).strip()


def _addresses(message: EmailMessage, header: str) -> list[Address]:
    value = message.get(header)
    if value is None:
        return []
    try:
        return [
            Address(name=str(a.display_name or ""), address=str(a.addr_spec or ""))
            for a in value.addresses
        ]
    except Exception:  # malformed header: keep the raw text
        return [Address(name=str(value), address="")]


def _date(message: EmailMessage) -> str | None:
    raw = message.get("date")
    if not raw:
        return None
    try:
        return parsedate_to_datetime(str(raw)).isoformat()
    except (TypeError, ValueError):
        return None


def _ascii(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return normalized.encode("ascii", "ignore").decode().replace('"', "")


def _imap_date(value: dt.date) -> str:
    return value.strftime("%d-%b-%Y")


class ImapMailReader:
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        *,
        mailbox: str = "INBOX",
        secure: bool = True,
        timeout: float = 30,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.mailbox = mailbox
        self.secure = secure
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password)

    @contextmanager
    def _session(self) -> Iterator[imaplib.IMAP4]:
        if not self.configured:
            raise MailError(
                "La messagerie n'est pas configurée (IMAP_HOST/IMAP_USER/IMAP_PASSWORD).",
                code="mail_not_configured",
            )
        try:
            cls = imaplib.IMAP4_SSL if self.secure else imaplib.IMAP4
            connection = cls(self.host, self.port, timeout=self.timeout)
        except OSError as error:
            raise MailError(
                f"Serveur IMAP injoignable : {error}", code="mail_unreachable"
            ) from error
        try:
            try:
                connection.login(self.user, self.password)
            except imaplib.IMAP4.error as error:
                raise MailError(
                    "Authentification IMAP refusée.", code="mail_auth_failed"
                ) from error
            status, _ = connection.select(self.mailbox, readonly=True)
            if status != "OK":
                raise MailError("Boîte de réception inaccessible.")
            yield connection
        finally:
            try:
                connection.logout()
            except Exception:
                pass

    # -- parsing ---------------------------------------------------------

    @staticmethod
    def _fetch_items(data: list[object]) -> Iterator[tuple[bytes, bytes]]:
        """Yield (metadata, literal) pairs from an imaplib FETCH response."""
        pending: tuple[bytes, bytes] | None = None
        for item in data:
            if isinstance(item, tuple):
                if pending:
                    yield pending
                pending = (bytes(item[0]), bytes(item[1]))
            elif isinstance(item, bytes) and pending:
                pending = (pending[0] + item, pending[1])
        if pending:
            yield pending

    @staticmethod
    def _summary(meta: bytes, header_bytes: bytes) -> EmailSummary | None:
        uid_match = _UID_RE.search(meta)
        if not uid_match:
            return None
        flags_match = _FLAGS_RE.search(meta)
        flags = flags_match.group(1).decode(errors="ignore") if flags_match else ""
        size_match = _SIZE_RE.search(meta)
        message = BytesParser(policy=policy.default).parsebytes(header_bytes)
        return EmailSummary(
            uid=int(uid_match.group(1)),
            subject=str(message.get("subject") or "(sans objet)"),
            sender=(_addresses(message, "from") or [Address("Inconnu", "")])[0],
            to=_addresses(message, "to"),
            cc=_addresses(message, "cc"),
            date=_date(message),
            unread="\\Seen" not in flags,
            answered="\\Answered" in flags,
            flagged="\\Flagged" in flags,
            size=int(size_match.group(1)) if size_match else 0,
            message_id=str(message.get("message-id") or "").strip(),
            in_reply_to=str(message.get("in-reply-to") or "").strip(),
        )

    def _fetch_summaries(
        self, connection: imaplib.IMAP4, uids: list[int]
    ) -> list[EmailSummary]:
        if not uids:
            return []
        status, data = connection.uid(
            "FETCH",
            ",".join(str(uid) for uid in uids),
            f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])",
        )
        if status != "OK":
            raise MailError("Lecture des en-têtes impossible.")
        summaries = [
            summary
            for meta, literal in self._fetch_items(data)
            if (summary := self._summary(meta, literal))
        ]
        summaries.sort(key=lambda summary: summary.uid, reverse=True)
        return summaries

    @staticmethod
    def _detail(summary: EmailSummary, raw: bytes, max_chars: int) -> EmailDetail:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        text = ""
        body = message.get_body(preferencelist=("plain", "html"))
        if body is not None:
            try:
                content = body.get_content()
            except (LookupError, ValueError):
                content = ""
            text = (
                html_to_text(content)
                if body.get_content_type() == "text/html"
                else str(content).strip()
            )
        attachments = []
        for part in message.iter_attachments():
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                Attachment(
                    filename=part.get_filename() or "piece-jointe",
                    content_type=part.get_content_type(),
                    size=len(payload),
                )
            )
        truncated = text if len(text) <= max_chars else text[:max_chars] + " […]"
        return EmailDetail(
            **{name: getattr(summary, name) for name in summary.__slots__},
            text=truncated,
            attachments=attachments,
            references=str(message.get("references") or "").split(),
        )

    # -- sync operations -------------------------------------------------

    def _status_sync(self) -> dict[str, int]:
        with self._session() as connection:
            _, total = connection.uid("SEARCH", "ALL")
            _, unseen = connection.uid("SEARCH", "UNSEEN")
            _, unanswered = connection.uid("SEARCH", "UNANSWERED")
            count = lambda data: len(data[0].split()) if data and data[0] else 0  # noqa: E731
            return {
                "total": count(total),
                "unread": count(unseen),
                "unanswered": count(unanswered),
            }

    def _recent_sync(self, limit: int) -> list[EmailSummary]:
        with self._session() as connection:
            _, data = connection.uid("SEARCH", "ALL")
            uids = [int(uid) for uid in (data[0] or b"").split()]
            return self._fetch_summaries(connection, uids[-limit:])

    def _search_sync(self, criteria: MailSearch) -> list[EmailSummary]:
        terms: list[str] = []
        literal: bytes | None = None
        if criteria.sender:
            terms += ["FROM", f'"{_ascii(criteria.sender)}"']
        if criteria.subject:
            terms += ["SUBJECT", f'"{_ascii(criteria.subject)}"']
        if criteria.since:
            terms += ["SINCE", _imap_date(criteria.since)]
        if criteria.before:
            terms += ["BEFORE", _imap_date(criteria.before)]
        if criteria.unread_only:
            terms.append("UNSEEN")
        if criteria.unanswered_only:
            terms.append("UNANSWERED")
        if criteria.flagged_only:
            terms.append("FLAGGED")
        with self._session() as connection:
            if criteria.text:
                if criteria.text.isascii():
                    terms += ["TEXT", f'"{criteria.text.replace(chr(34), "")}"']
                else:
                    # Non-ASCII keyword: sent as a UTF-8 literal (last argument).
                    literal = criteria.text.encode("utf-8")
            if literal is not None:
                connection.literal = literal
                status, data = connection.uid(
                    "SEARCH", "CHARSET", "UTF-8", *terms, "TEXT"
                )
            else:
                status, data = connection.uid("SEARCH", *(terms or ["ALL"]))
            if status != "OK":
                raise MailError("Recherche IMAP refusée par le serveur.")
            uids = [int(uid) for uid in (data[0] or b"").split()]
            return self._fetch_summaries(connection, uids[-criteria.limit :])

    def _headers_sync(self, uids: list[int]) -> list[EmailSummary]:
        with self._session() as connection:
            return self._fetch_summaries(connection, uids)

    def _read_sync(self, uids: list[int], max_chars: int) -> list[EmailDetail]:
        with self._session() as connection:
            summaries = {s.uid: s for s in self._fetch_summaries(connection, uids)}
            details: list[EmailDetail] = []
            for uid in uids:
                summary = summaries.get(uid)
                if summary is None:
                    continue
                status, data = connection.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if status != "OK":
                    continue
                for _, literal in self._fetch_items(data):
                    details.append(self._detail(summary, literal, max_chars))
            return details

    # -- async API -------------------------------------------------------

    async def mailbox_status(self) -> dict[str, int]:
        return await asyncio.to_thread(self._status_sync)

    async def recent(self, limit: int) -> list[EmailSummary]:
        return await asyncio.to_thread(self._recent_sync, limit)

    async def search(self, criteria: MailSearch) -> list[EmailSummary]:
        return await asyncio.to_thread(self._search_sync, criteria)

    async def read(self, uids: list[int], max_chars: int) -> list[EmailDetail]:
        return await asyncio.to_thread(self._read_sync, uids, max_chars)

    async def headers(self, uids: list[int]) -> list[EmailSummary]:
        return await asyncio.to_thread(self._headers_sync, uids)
