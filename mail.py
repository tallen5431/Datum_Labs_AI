"""Read mail over IMAP and save reply drafts back to the mailbox.

Read-only by design: messages are fetched with BODY.PEEK so nothing is marked
as read, and replies are only ever APPENDed to the Drafts folder. Nothing in
this program sends email — you review and send from your normal mail client.
"""

from __future__ import annotations

import datetime as dt
import email
import email.policy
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
    folder: str = "INBOX"
    attachments: Optional[list] = None   # [{"i", "name", "type", "size"}]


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


def _leaf_parts(msg: Message) -> List[Message]:
    return [p for p in (msg.walk() if msg.is_multipart() else [msg])
            if p.get_content_maintype() != "multipart"]


def _is_attachment(part: Message) -> bool:
    if part.get_filename():
        return True
    disp = (part.get("Content-Disposition") or "").lower()
    if disp.startswith("attachment"):
        return True
    # Photos pasted into an email (inline images) count too; the text body doesn't.
    return part.get_content_maintype() in ("image", "application", "video", "audio")


def list_attachments(msg: Message) -> List[dict]:
    """Files and photos in a message: name, type and size, by position."""
    out = []
    for i, part in enumerate(_leaf_parts(msg)):
        if not _is_attachment(part):
            continue
        payload = part.get_payload(decode=True) or b""
        name = _decode(part.get_filename()) or f"{part.get_content_maintype()}-{i}"
        out.append({"i": i, "name": name[:120], "type": part.get_content_type(), "size": len(payload)})
    return out


def get_attachments(raw: bytes) -> List[tuple]:
    """(info, bytes) for every attachment in a raw message."""
    msg = email.message_from_bytes(raw)
    parts = _leaf_parts(msg)
    return [(a, parts[a["i"]].get_payload(decode=True) or b"") for a in list_attachments(msg)]


def _iso_date(raw: Optional[str]) -> str:
    """The Date header in UTC. A missing, broken or far-future date (spam uses year 9999)
    counts as now, so it can't crash a sync or sit at the top of the inbox forever."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        d = parsedate_to_datetime(raw) if raw else None
        if d is not None:
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            d = d.astimezone(dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, IndexError):
        d = None
    if d is None or d > now + dt.timedelta(days=1):
        d = now
    return d.isoformat()


def placeholder_id(folder: str, uid: str) -> str:
    """A stand-in Message-ID for mail that has none. UIDs repeat between folders, so the
    folder is part of it (INBOX keeps the original form so existing rows still match)."""
    if folder == "INBOX":
        return f"<uid-{uid}@local>"
    return f"<uid-{re.sub(r'[^A-Za-z0-9]+', '_', folder)}-{uid}@local>"


def _headers(raw: bytes) -> Message:
    """Headers parsed with the modern policy, which also reads raw UTF-8 ('Café order')
    that the old parser turns into garbage."""
    try:
        return email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        return email.message_from_bytes(raw)


def _h(hdrs: Message, msg: Message, name: str) -> str:
    try:
        v = hdrs.get(name)
        if v is not None:
            return str(v).strip()
    except Exception:
        pass
    return _decode(msg.get(name)).strip()


def parse_message(uid: str, raw: bytes, folder: str = "INBOX") -> MailItem:
    msg = email.message_from_bytes(raw)
    hdrs = _headers(raw)
    name, addr = parseaddr(_h(hdrs, msg, "From"))
    message_id = (msg.get("Message-ID") or "").strip() or placeholder_id(folder, uid)
    return MailItem(
        uid=uid,
        message_id=message_id,
        subject=_h(hdrs, msg, "Subject") or "(no subject)",
        sender_name=name or addr,
        sender_email=addr.lower(),
        to=", ".join(a for _, a in getaddresses([_h(hdrs, msg, "To")]) if a),
        cc=", ".join(a for _, a in getaddresses([_h(hdrs, msg, "Cc")]) if a),
        date=_iso_date(msg.get("Date")),
        body=extract_body(msg),
        references=" ".join(filter(None, [(msg.get("References") or "").strip(), message_id])),
        folder=folder,
        attachments=list_attachments(msg),
    )


_MSGID = re.compile(r"<[^<>\s]+>")


def parse_sent_headers(raw: bytes) -> dict:
    """What matching needs from one sent message: the ids it answers, recipients, subject, date."""
    msg = email.message_from_bytes(raw)
    hdrs = _headers(raw)
    ids = set(_MSGID.findall((msg.get("In-Reply-To") or "") + " " + (msg.get("References") or "")))
    to = {a.lower() for _, a in getaddresses([_h(hdrs, msg, "To"), _h(hdrs, msg, "Cc")]) if a}
    return {"ids": ids, "to": to, "subject": _h(hdrs, msg, "Subject"), "date": _iso_date(msg.get("Date"))}


class MailClient:
    def __init__(self, settings: MailSettings, imap_factory=imaplib.IMAP4_SSL):
        self.s = settings
        self._factory = imap_factory

    def _connect(self):
        conn = self._factory(self.s.host, self.s.port)
        conn.login(self.s.user, self.s.password)
        return conn

    def _since(self) -> str:
        return (dt.date.today() - dt.timedelta(days=self.s.lookback_days)).strftime("%d-%b-%Y")

    @staticmethod
    def _logout(conn) -> None:
        try:
            conn.logout()
        except Exception:
            pass

    def fetch_recent(self, skip_message_ids: Optional[set] = None,
                     folder: Optional[str] = None) -> List[MailItem]:
        """Messages in `folder` from the last lookback_days, newest first, not already known."""
        folder = folder or self.s.folder
        skip = skip_message_ids or set()
        conn = self._connect()
        items: List[MailItem] = []
        try:
            typ, data = conn.select(_quote(folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"No folder named {folder!r}")
            typ, data = conn.uid("search", None, "SINCE", self._since())
            if typ != "OK":
                raise RuntimeError(f"IMAP search failed: {data!r}")
            uids = [u.decode() for u in (data[0] or b"").split()]
            for uid in sorted(self._unknown(conn, uids, skip, folder), key=int, reverse=True):
                if len(items) >= self.s.max_per_sync:
                    break
                item = self._fetch_one(conn, uid, folder)
                if item:
                    items.append(item)
        finally:
            self._logout(conn)
        return items

    def _unknown(self, conn, uids: List[str], skip: set, folder: str) -> List[str]:
        """The UIDs whose Message-ID we don't have yet, asking a few hundred at a time."""
        new_uids = []
        for start in range(0, len(uids), 400):
            chunk = uids[start:start + 400]
            typ, data = conn.uid("fetch", ",".join(chunk), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            if typ != "OK":
                continue
            for part in data or []:
                if not (isinstance(part, tuple) and len(part) > 1):
                    continue
                m = re.search(rb"UID (\d+)", part[0])
                if not m:
                    continue
                uid = m.group(1).decode()
                mid = (email.message_from_bytes(part[1]).get("Message-ID") or "").strip()
                if (mid or placeholder_id(folder, uid)) not in skip:
                    new_uids.append(uid)
        return new_uids

    def _fetch_one(self, conn, uid: str, folder: str) -> Optional[MailItem]:
        """One whole message, or None if it can't be fetched or read (one bad email must
        never stop the rest of the folder from syncing)."""
        try:
            typ, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                logger.warning("Could not fetch UID %s in %s", uid, folder)
                return None
            return parse_message(uid, msg_data[0][1], folder)
        except (imaplib.IMAP4.abort, OSError):
            raise   # the connection itself is gone
        except Exception as exc:
            logger.warning("Skipped unreadable email UID %s in %s: %s", uid, folder, exc)
            return None

    def fetch_history(self, skip_message_ids: set, folder: str, limit: int = 100,
                      include_recent: bool = False) -> List[MailItem]:
        """Older messages (history_days back, before the normal lookback window), newest
        first, not already known. Used to fill All mail; nothing here is summarized.
        include_recent: no lower bound on age, for folders (like Archive) that the normal
        sync doesn't read."""
        if self.s.history_days <= self.s.lookback_days:
            return []
        today = dt.date.today()
        since = (today - dt.timedelta(days=self.s.history_days)).strftime("%d-%b-%Y")
        conn = self._connect()
        items: List[MailItem] = []
        try:
            typ, _ = conn.select(_quote(folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"No folder named {folder!r}")
            criteria = ["SINCE", since] if include_recent else ["SINCE", since, "BEFORE", self._since()]
            typ, data = conn.uid("search", None, *criteria)
            uids = [u.decode() for u in (data[0] or b"").split()] if typ == "OK" else []
            new_uids = self._unknown(conn, uids, skip_message_ids, folder)
            for uid in sorted(new_uids, key=int, reverse=True)[:limit]:
                item = self._fetch_one(conn, uid, folder)
                if item:
                    items.append(item)
        finally:
            self._logout(conn)
        return items

    def fetch_raw(self, folder: str, uid: str, message_id: str = "") -> bytes:
        """One whole message, for its attachments. Checks it is still the same email."""
        conn = self._connect()
        try:
            typ, _ = conn.select(_quote(folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"No folder named {folder!r}")
            typ, data = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                raise RuntimeError("That email is no longer in Zoho (moved or deleted?)")
            raw = data[0][1]
            if message_id and not message_id.startswith("<uid-"):  # placeholder: nothing to check
                found = (email.message_from_bytes(raw).get("Message-ID") or "").strip()
                if found and found != message_id:
                    raise RuntimeError("That email has moved in Zoho; open it there instead")
            return raw
        finally:
            self._logout(conn)

    def fetch_sent(self) -> List[dict]:
        """Headers of what you sent recently, to tell which emails you have answered."""
        conn = self._connect()
        try:
            typ, _ = conn.select(_quote(self.s.sent_folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"No folder named {self.s.sent_folder!r}")
            typ, data = conn.uid("search", None, "SINCE", self._since())
            uids = [u.decode() for u in (data[0] or b"").split()] if typ == "OK" else []
            if not uids:
                return []
            typ, data = conn.uid("fetch", ",".join(uids),
                                 "(BODY.PEEK[HEADER.FIELDS (IN-REPLY-TO REFERENCES TO CC SUBJECT DATE)])")
            return [parse_sent_headers(part[1]) for part in (data or [])
                    if isinstance(part, tuple) and len(part) > 1]
        finally:
            self._logout(conn)

    def save_draft(self, original: dict, body: str) -> None:
        """Put a reply in the Drafts folder, threaded onto the original."""
        msg = build_reply(original, body, self.s.user)
        conn = self._connect()
        try:
            typ, data = conn.append(_quote(self.s.drafts_folder), r"(\Draft)",
                                    imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            if typ != "OK":
                raise RuntimeError(f"Could not save draft: {data!r}")
        finally:
            self._logout(conn)


def _quote(folder: str) -> str:
    """IMAP needs quotes around folder names with spaces, e.g. "[Gmail]/Sent Mail"."""
    return f'"{folder}"' if " " in folder and not folder.startswith('"') else folder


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
