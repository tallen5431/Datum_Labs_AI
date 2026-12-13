"""Read mail over IMAP and save reply drafts back to the mailbox.

Read-only by design: messages are fetched with BODY.PEEK so nothing is marked
as read, and replies are only ever APPENDed to the Drafts folder. Nothing in
this program sends email — you review and send from your normal mail client.
"""

from __future__ import annotations

import datetime as dt
import email
import html
import imaplib
import re
import time
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import format_datetime, getaddresses, make_msgid, parseaddr, parsedate_to_datetime
from typing import Iterable, List, Optional

from config import MailSettings, logger

MAX_BODY_CHARS = 20_000


@dataclass
class MailItem:
    uid: str
    message_id: str
    subject: str
    sender_name: str
    sender_email: str
    to: str
    cc: str
    date: str          # ISO 8601, UTC
    body: str
    references: str = ""


def _decode(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", markup)
    markup = re.sub(r"<[^>]+>", " ", markup)
    text = html.unescape(markup)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def extract_body(msg: Message) -> str:
    plain, rich = [], []
    parts: Iterable[Message] = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        if (part.get("Content-Disposition") or "").lower().startswith("attachment"):
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        (plain if ctype == "text/plain" else rich).append(text)
    body = "\n".join(plain).strip() or html_to_text("\n".join(rich))
    return body[:MAX_BODY_CHARS]


def _iso_date(raw: Optional[str]) -> str:
    try:
        d = parsedate_to_datetime(raw) if raw else None
    except (TypeError, ValueError):
        d = None
    if d is None:
        d = dt.datetime.now(dt.timezone.utc)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).isoformat()


def parse_message(uid: str, raw: bytes) -> MailItem:
    msg = email.message_from_bytes(raw)
    name, addr = parseaddr(_decode(msg.get("From")))
    message_id = (msg.get("Message-ID") or "").strip() or f"<uid-{uid}@local>"
    return MailItem(
        uid=uid,
        message_id=message_id,
        subject=_decode(msg.get("Subject")) or "(no subject)",
        sender_name=name or addr,
        sender_email=addr.lower(),
        to=", ".join(a for _, a in getaddresses([_decode(msg.get("To"))]) if a),
        cc=", ".join(a for _, a in getaddresses([_decode(msg.get("Cc"))]) if a),
        date=_iso_date(msg.get("Date")),
        body=extract_body(msg),
        references=" ".join(filter(None, [(msg.get("References") or "").strip(), message_id])),
    )


class MailClient:
    def __init__(self, settings: MailSettings, imap_factory=imaplib.IMAP4_SSL):
        self.s = settings
        self._factory = imap_factory

    def _connect(self):
        conn = self._factory(self.s.host, self.s.port)
        conn.login(self.s.user, self.s.password)
        return conn

    def fetch_recent(self, skip_message_ids: Optional[set] = None) -> List[MailItem]:
        """Messages from the last lookback_days, newest first, not already known."""
        skip = skip_message_ids or set()
        since = (dt.date.today() - dt.timedelta(days=self.s.lookback_days)).strftime("%d-%b-%Y")
        conn = self._connect()
        items: List[MailItem] = []
        try:
            conn.select(self.s.folder, readonly=True)
            typ, data = conn.uid("search", None, "SINCE", since)
            if typ != "OK":
                raise RuntimeError(f"IMAP search failed: {data!r}")
            uids = [u.decode() for u in (data[0] or b"").split()]
            for uid in reversed(uids):
                if len(items) >= self.s.max_per_sync:
                    break
                typ, hdr = conn.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                mid = ""
                if typ == "OK" and hdr and isinstance(hdr[0], tuple):
                    mid = email.message_from_bytes(hdr[0][1]).get("Message-ID", "").strip()
                if (mid or f"<uid-{uid}@local>") in skip:
                    continue
                typ, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[])")
                if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    logger.warning("Could not fetch UID %s", uid)
                    continue
                items.append(parse_message(uid, msg_data[0][1]))
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        return items

    def save_draft(self, original: dict, body: str) -> None:
        """Put a reply in the Drafts folder, threaded onto the original."""
        msg = build_reply(original, body, self.s.user)
        conn = self._connect()
        try:
            typ, data = conn.append(self.s.drafts_folder, r"(\Draft)",
                                    imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            if typ != "OK":
                raise RuntimeError(f"Could not save draft: {data!r}")
        finally:
            try:
                conn.logout()
            except Exception:
                pass


def build_reply(original: dict, body: str, from_addr: str) -> EmailMessage:
    subject = original.get("subject") or ""
    if not re.match(r"(?i)^re:", subject):
        subject = "Re: " + subject
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = original.get("sender_email") or ""
    msg["Subject"] = subject
    msg["Date"] = format_datetime(dt.datetime.now(dt.timezone.utc))
    msg["Message-ID"] = make_msgid()
    if original.get("message_id"):
        msg["In-Reply-To"] = original["message_id"]
        msg["References"] = original.get("references") or original["message_id"]
    msg.set_content(body)
    return msg
