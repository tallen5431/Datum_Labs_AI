"""SQLite storage for emails, their AI summaries, drafts and app state."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import threading
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
    id            INTEGER PRIMARY KEY,
    message_id    TEXT UNIQUE NOT NULL,
    uid           TEXT,
    subject       TEXT,
    sender_name   TEXT,
    sender_email  TEXT,
    recipients    TEXT,
    cc            TEXT,
    received_at   TEXT,
    body          TEXT,
    refs          TEXT,
    summary       TEXT,
    priority      TEXT,     -- urgent | high | normal | low
    category      TEXT,
    needs_reply   INTEGER DEFAULT 0,
    action_items  TEXT,     -- JSON list
    due_date      TEXT,
    triage_error  TEXT,
    status        TEXT DEFAULT 'open',   -- open | done | snoozed
    notified      INTEGER DEFAULT 0,
    reminded      INTEGER DEFAULT 0,
    draft         TEXT,
    created_at    TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY,
    at        TEXT DEFAULT (datetime('now')),
    ok        INTEGER,
    fetched   INTEGER,
    message   TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS contacts (email TEXT PRIMARY KEY, last_sent TEXT);
CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY,
    title            TEXT,
    customer_name    TEXT,
    customer_email   TEXT,
    stage            TEXT DEFAULT 'quote requested',
    note             TEXT DEFAULT '',   -- the owner's own words: where the job really stands
    note_updated_at  TEXT,
    stage_changed_at TEXT,
    created_at       TEXT,
    updated_at       TEXT
);
CREATE TABLE IF NOT EXISTS job_events (
    id      INTEGER PRIMARY KEY,
    job_id  INTEGER,
    at      TEXT,
    kind    TEXT,      -- created | stage | note | email
    text    TEXT
);
CREATE TABLE IF NOT EXISTS quotes (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER,
    created_at  TEXT,
    inputs      TEXT,      -- JSON: what the owner typed
    lines       TEXT,      -- JSON: [[label, "12.50"], ...] as the customer sees them
    total       TEXT,      -- decimal string
    lead_time   TEXT,
    drafted_to  INTEGER    -- email id the quote email was drafted on, if any
);
CREATE TABLE IF NOT EXISTS ai_log (
    id           INTEGER PRIMARY KEY,
    at           TEXT DEFAULT (datetime('now')),
    kind         TEXT,      -- triage | retriage | draft
    model        TEXT,
    email_id     INTEGER,
    subject      TEXT,
    sender       TEXT,
    email_excerpt TEXT,
    instructions TEXT,
    raw_output   TEXT,
    parsed       TEXT,      -- JSON
    error        TEXT,
    seconds      REAL,
    tokens_in    INTEGER,
    tokens_out   INTEGER,
    tok_per_s    REAL,
    flags        TEXT,      -- JSON list
    outcome      TEXT       -- e.g. "saved, 35% edited"
);
"""

AI_LOG_KEEP = 500

# Columns added after the first release. Existing databases get them on start.
MIGRATIONS = {
    "folder": "TEXT DEFAULT 'INBOX'",
    "reply_options": "TEXT",          # JSON list of short reply ideas
    "snoozed_until": "TEXT",          # ISO 8601 UTC
    "replied_at": "TEXT",             # ISO 8601 UTC, from the Sent folder
    "triage_version": "INTEGER DEFAULT 1",   # assistant.PROMPT_VERSION that wrote the summary
    "superseded_by": "INTEGER",       # id of a newer email in the same conversation
    "attachments": "TEXT",            # JSON list of {i, name, type, size}; NULL = not checked yet
    "history": "INTEGER DEFAULT 0",   # 1 = older mail imported for All mail only (no AI, no alerts)
    "job_id": "INTEGER",              # the job this email belongs to; -1 = "not a job"
    "specs": "TEXT",                  # JSON list: measurements, quantities, part numbers quoted from it
}

PRIORITY_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
_JSON_LISTS = ("action_items", "reply_options", "attachments", "specs")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def norm_subject(subject: str) -> str:
    """'RE: Fwd: Need a quote ' -> 'need a quote'."""
    s = (subject or "").strip().lower()
    while True:
        new = re.sub(r"^(re|fw|fwd|aw|sv|vs|回复|答复|回覆|转发|轉寄)\s*(\[\d+\])?\s*[:：]\s*", "", s)
        if new == s:
            # No subject at all is not a thread: two unrelated emails must not be joined.
            return "" if s in ("(no subject)", "no subject") else s
        s = new


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(emails)")}
            for col, decl in MIGRATIONS.items():
                if col not in have:
                    self._conn.execute(f"ALTER TABLE emails ADD COLUMN {col} {decl}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_received ON emails(received_at DESC)")
            self._conn.commit()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur

    def _rows(self, sql: str, args: tuple = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._row(r) for r in self._conn.execute(sql, args).fetchall()]

    @staticmethod
    def _row(r: sqlite3.Row) -> Dict[str, Any]:
        d = dict(r)
        for key in _JSON_LISTS:
            if key in d:
                if key == "attachments" and d[key] is None:
                    continue  # not checked yet
                try:
                    d[key] = json.loads(d[key] or "[]")
                except json.JSONDecodeError:
                    d[key] = []
        return d

    # --- emails -----------------------------------------------------------
    def known_message_ids(self) -> set:
        with self._lock:
            return {r[0] for r in self._conn.execute("SELECT message_id FROM emails")}

    def set_attachments(self, email_id: int, attachments: list) -> None:
        self._exec("UPDATE emails SET attachments=? WHERE id=?", (json.dumps(attachments), email_id))

    def add_email(self, item, history: bool = False) -> Optional[int]:
        cur = self._exec(
            """INSERT OR IGNORE INTO emails
               (message_id, uid, subject, sender_name, sender_email, recipients, cc,
                received_at, body, refs, folder, attachments, history, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item.message_id, item.uid, item.subject, item.sender_name, item.sender_email,
             item.to, item.cc, item.date, item.body, item.references,
             getattr(item, "folder", "INBOX") or "INBOX",
             None if getattr(item, "attachments", None) is None else json.dumps(item.attachments),
             1 if history else 0, "done" if history else "open"))
        return cur.lastrowid if cur.rowcount else None

    def set_triage(self, email_id: int, triage: Dict[str, Any]) -> None:
        self._exec(
            """UPDATE emails SET summary=?, priority=?, category=?, needs_reply=?,
               action_items=?, due_date=?, reply_options=?, triage_version=?, specs=?, triage_error=NULL
               WHERE id=?""",
            (triage.get("summary", ""), triage.get("priority", "normal"),
             triage.get("category", ""), 1 if triage.get("needs_reply") else 0,
             json.dumps(triage.get("action_items") or []), triage.get("due_date") or None,
             json.dumps(triage.get("reply_options") or []), triage.get("version", 1),
             json.dumps(triage.get("specs") or []), email_id))

    def set_triage_error(self, email_id: int, error: str) -> None:
        self._exec("UPDATE emails SET triage_error=? WHERE id=?", (error[:500], email_id))

    def set_draft(self, email_id: int, draft: str) -> None:
        self._exec("UPDATE emails SET draft=? WHERE id=?", (draft, email_id))

    def set_status(self, email_id: int, status: str) -> None:
        if status not in ("open", "done"):
            raise ValueError(status)
        self._exec("UPDATE emails SET status=?, snoozed_until=NULL WHERE id=?", (status, email_id))

    def snooze(self, email_id: int, until: dt.datetime) -> None:
        self._exec("UPDATE emails SET status='snoozed', snoozed_until=? WHERE id=?",
                   (until.astimezone(dt.timezone.utc).isoformat(), email_id))

    def wake_snoozed(self, now: Optional[dt.datetime] = None) -> List[Dict[str, Any]]:
        """Return snoozed emails whose time has come to the inbox; returns them."""
        now_iso = (now or utcnow()).isoformat()
        rows = self._rows("SELECT * FROM emails WHERE status='snoozed' AND snoozed_until <= ?",
                          (now_iso,))
        for r in rows:
            # A fresh reminder may fire again for a reply that is still owed.
            self._exec("UPDATE emails SET status='open', snoozed_until=NULL, reminded=0 WHERE id=?",
                       (r["id"],))
        return rows

    def mark_notified(self, email_id: int) -> None:
        self._exec("UPDATE emails SET notified=1 WHERE id=?", (email_id,))

    def mark_replied_from_sent(self, sent: Iterable[Dict[str, Any]]) -> int:
        """Close emails you have answered, judged from your Sent folder.

        A sent message answers an email if it names it in In-Reply-To/References,
        or (for clients that drop those headers) it went to the sender with the
        same subject after the email arrived. Each email is closed once: if you
        reopen it afterwards, it stays open.
        """
        sent = list(sent)
        if not sent:
            return 0
        # Index the sent mail once: by the Message-IDs it answers, and by (subject, recipient).
        by_id: Dict[str, str] = {}
        by_subject: Dict[tuple, List[str]] = {}
        for m in sent:
            for mid in m["ids"]:
                by_id[mid] = min(by_id.get(mid, m["date"]), m["date"])
            subj = norm_subject(m["subject"])
            if subj:
                for to in m["to"]:
                    by_subject.setdefault((subj, to), []).append(m["date"])
        rows = self._rows("SELECT id, message_id, subject, sender_email, received_at FROM emails "
                          "WHERE replied_at IS NULL AND COALESCE(history, 0) = 0")
        closed = 0
        for r in rows:
            # Named in In-Reply-To/References: answered, whatever either clock said.
            when = by_id.get(r["message_id"])
            if when is None:
                later = [d for d in by_subject.get((norm_subject(r["subject"]), r["sender_email"]), ())
                         if d > (r["received_at"] or "")]
                when = min(later) if later else None
            if when is None:
                continue
            self._exec("""UPDATE emails SET replied_at=?, snoozed_until=NULL,
                          status=CASE WHEN status IN ('open','snoozed') THEN 'done' ELSE status END
                          WHERE id=?""", (when, r["id"]))
            closed += 1
        return closed

    # --- who you have written to (from the Sent folder) ---
    def add_contacts(self, sent: Iterable[Dict[str, Any]]) -> None:
        for s in sent:
            for addr in s.get("to") or ():
                if addr:
                    self._exec("""INSERT INTO contacts (email, last_sent) VALUES (?, ?)
                                  ON CONFLICT(email) DO UPDATE SET last_sent=MAX(last_sent, excluded.last_sent)""",
                               (addr.lower(), s.get("date") or ""))

    def with_history(self, row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Add known_contact: True/False once the Sent folder has been read, else None."""
        if row is None:
            return None
        if not self._rows("SELECT 1 FROM contacts LIMIT 1"):
            return {**row, "known_contact": None}
        known = self._rows("SELECT 1 FROM contacts WHERE email=?", ((row.get("sender_email") or "").lower(),))
        return {**row, "known_contact": bool(known)}

    def supersede_threads(self) -> int:
        """One item per conversation: when someone writes again on the same subject,
        close their older open messages (the newest one carries the whole thread).
        Each email is closed this way once, so reopening it sticks."""
        rows = self._rows("""SELECT id, subject, sender_email, received_at FROM emails
                             WHERE status != 'done' ORDER BY received_at DESC""")
        newest: Dict[tuple, int] = {}
        closed = 0
        for r in rows:
            key = ((r["sender_email"] or "").lower(), norm_subject(r["subject"]))
            if not key[1]:
                continue
            if key in newest:
                cur = self._exec("""UPDATE emails SET status='done', snoozed_until=NULL, superseded_by=?
                                    WHERE id=? AND superseded_by IS NULL""", (newest[key], r["id"]))
                closed += cur.rowcount
            else:
                newest[key] = r["id"]
        return closed

    def get(self, email_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM emails WHERE id=?", (email_id,))
        return self.with_history(rows[0]) if rows else None

    def untriaged(self, limit: int = 20, version: int = 1) -> List[Dict[str, Any]]:
        """Never-summarized emails first, then open ones summarized by older prompts."""
        return [self.with_history(r) for r in self._rows(
            """SELECT * FROM emails WHERE (summary IS NULL AND COALESCE(history, 0) = 0)
               OR (status != 'done' AND COALESCE(triage_version, 1) < ?)
               ORDER BY summary IS NOT NULL, triage_error IS NOT NULL, received_at DESC LIMIT ?""",
            (version, limit))]

    def inbox(self, status: str = "open", limit: int = 200) -> List[Dict[str, Any]]:
        order = "snoozed_until" if status == "snoozed" else "received_at DESC"
        rows = self._rows(f"SELECT * FROM emails WHERE status=? ORDER BY {order} LIMIT ?",
                          (status, limit))
        if status == "open":
            # Most important first; among replies owed, whoever has waited longest first.
            rows.sort(key=lambda r: (PRIORITY_ORDER.get(r.get("priority") or "normal", 2),
                                     -(r.get("needs_reply") or 0),
                                     r["received_at"] if r.get("needs_reply") else ""))
        return rows

    def all_mail(self, query: str = "", limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        """Every email, newest first, optionally filtered by words in it."""
        where, args = "", []
        for word in (query or "").split()[:6]:
            like = f"%{word}%"
            where += (" AND (subject LIKE ? OR sender_name LIKE ? OR sender_email LIKE ?"
                      " OR summary LIKE ? OR body LIKE ?)")
            args += [like] * 5
        return self._rows(f"SELECT * FROM emails WHERE 1=1{where} ORDER BY received_at DESC LIMIT ? OFFSET ?",
                          (*args, limit, offset))

    def waiting(self) -> List[Dict[str, Any]]:
        """Replies you owe, longest wait first."""
        return self._rows("SELECT * FROM emails WHERE status='open' AND needs_reply=1 "
                          "ORDER BY received_at")

    def due_soon(self, today: dt.date, days: int = 7) -> List[Dict[str, Any]]:
        """Open emails with a due date that is past or within `days`."""
        limit = (today + dt.timedelta(days=days)).isoformat()
        return self._rows("SELECT * FROM emails WHERE status='open' AND due_date IS NOT NULL "
                          "AND due_date <= ? ORDER BY due_date", (limit,))

    def new_since(self, since: dt.datetime) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM emails WHERE received_at >= ? ORDER BY received_at DESC",
                          (since.astimezone(dt.timezone.utc).isoformat(),))

    def overdue_replies(self, hours: int, max_days: int = 14) -> List[Dict[str, Any]]:
        """Open emails needing a reply that have waited longer than `hours` (but not more
        than `max_days`), not yet reminded."""
        now = utcnow()
        cutoff = (now - dt.timedelta(hours=hours)).isoformat()
        oldest = (now - dt.timedelta(days=max_days)).isoformat()
        return self._rows(
            """SELECT * FROM emails WHERE status='open' AND needs_reply=1 AND reminded=0
               AND received_at < ? AND received_at >= ? ORDER BY received_at""", (cutoff, oldest))

    def mark_reminded(self, email_id: int) -> None:
        self._exec("UPDATE emails SET reminded=1 WHERE id=?", (email_id,))

    def open_action_items(self) -> List[Dict[str, Any]]:
        out = []
        for r in self._rows("SELECT * FROM emails WHERE status='open' ORDER BY received_at DESC"):
            for task in r["action_items"]:
                out.append({"task": task, "email_id": r["id"], "subject": r["subject"],
                            "sender": r["sender_name"], "due_date": r["due_date"]})
        return out

    # --- jobs: one per piece of customer work, moved through stages by hand ---------
    def create_job(self, title: str, customer_name: str, customer_email: str,
                   stage: str = "quote requested", now: Optional[str] = None) -> int:
        now = now or utcnow().isoformat()
        cur = self._exec("""INSERT INTO jobs (title, customer_name, customer_email, stage,
                              stage_changed_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?)""",
                         (title, customer_name, (customer_email or "").lower(), stage, now, now, now))
        self.add_job_event(cur.lastrowid, "created", f"Job created at “{stage}”", now)
        return cur.lastrowid

    def add_job_event(self, job_id: int, kind: str, text: str, at: Optional[str] = None) -> None:
        self._exec("INSERT INTO job_events (job_id, at, kind, text) VALUES (?,?,?,?)",
                   (job_id, at or utcnow().isoformat(), kind, text))

    def job_events(self, job_id: int) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM job_events WHERE job_id=? ORDER BY at DESC, id DESC", (job_id,))

    def get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM jobs WHERE id=?", (job_id,))
        return self._job_extras(rows[0]) if rows else None

    def _job_extras(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Add what the board needs: last time we emailed them, and whether they're waiting."""
        c = self._rows("SELECT last_sent FROM contacts WHERE email=?", (job.get("customer_email") or "",))
        job["last_sent"] = c[0]["last_sent"] if c else None
        w = self._rows("""SELECT MIN(received_at) AS since FROM emails
                          WHERE job_id=? AND status='open' AND needs_reply=1""", (job["id"],))
        job["waiting_since"] = w[0]["since"] if w else None
        job["latest_quote"] = self.latest_quote(job["id"])
        return job

    # --- quotes ------------------------------------------------------------
    def add_quote(self, job_id: int, inputs: Dict[str, Any], lines: List[Any], total: str,
                  lead_time: str = "", drafted_to: Optional[int] = None) -> int:
        cur = self._exec("""INSERT INTO quotes (job_id, created_at, inputs, lines, total, lead_time, drafted_to)
                            VALUES (?,?,?,?,?,?,?)""",
                         (job_id, utcnow().isoformat(), json.dumps(inputs), json.dumps(lines), total,
                          lead_time, drafted_to))
        return cur.lastrowid

    def quotes(self, job_id: int) -> List[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM quotes WHERE job_id=? ORDER BY id DESC", (job_id,))
        for r in rows:
            r["inputs"] = json.loads(r["inputs"] or "{}")
            r["lines"] = json.loads(r["lines"] or "[]")
        return rows

    def latest_quote(self, job_id: int) -> Optional[Dict[str, Any]]:
        rows = self.quotes(job_id)
        return rows[0] if rows else None

    def jobs(self, closed: bool = False) -> List[Dict[str, Any]]:
        op = "IN" if closed else "NOT IN"
        rows = self._rows(f"SELECT * FROM jobs WHERE stage {op} ('paid', 'lost') ORDER BY stage_changed_at",)
        return [self._job_extras(r) for r in rows]

    def set_job_stage(self, job_id: int, stage: str) -> None:
        now = utcnow().isoformat()
        self._exec("UPDATE jobs SET stage=?, stage_changed_at=?, updated_at=? WHERE id=?",
                   (stage, now, now, job_id))
        self.add_job_event(job_id, "stage", f"Moved to “{stage}”", now)

    def set_job_note(self, job_id: int, note: str) -> None:
        now = utcnow().isoformat()
        self._exec("UPDATE jobs SET note=?, note_updated_at=?, updated_at=? WHERE id=?",
                   (note.strip(), now, now, job_id))
        if note.strip():
            self.add_job_event(job_id, "note", note.strip(), now)

    def set_job_title(self, job_id: int, title: str) -> None:
        self._exec("UPDATE jobs SET title=?, updated_at=? WHERE id=?",
                   (title.strip(), utcnow().isoformat(), job_id))

    def link_email(self, email_id: int, job_id: Optional[int]) -> None:
        """Put an email in a job (job_id), mark it "not a job" by the owner (-1), mark it
        checked by the app and left out (0), or unlink (None)."""
        self._exec("UPDATE emails SET job_id=? WHERE id=?", (job_id, email_id))
        if job_id and job_id > 0:
            self._exec("UPDATE jobs SET updated_at=? WHERE id=?", (utcnow().isoformat(), job_id))

    def job_emails(self, job_id: int) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM emails WHERE job_id=? ORDER BY received_at DESC", (job_id,))

    def open_jobs_for(self, customer_email: str) -> List[Dict[str, Any]]:
        if not (customer_email or "").strip():
            return []
        return self._rows("""SELECT * FROM jobs WHERE customer_email=? AND stage NOT IN ('paid','lost')
                             ORDER BY updated_at DESC""", (customer_email.lower(),))

    def thread_job(self, email: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The job (open or closed) of the conversation this email continues: an earlier
        email from the same sender with the same subject, or one it replies to."""
        sender = (email.get("sender_email") or "").lower()
        if not sender:
            return None
        subject = norm_subject(email.get("subject") or "")
        refs = set((email.get("refs") or "").split())
        rows = self._rows("""SELECT job_id, subject, message_id FROM emails WHERE job_id > 0 AND id != ?
                             AND lower(sender_email)=? ORDER BY received_at DESC""",
                          (email.get("id") or 0, sender))
        for r in rows:
            if (subject and norm_subject(r["subject"] or "") == subject) or r["message_id"] in refs:
                return self.get_job(r["job_id"])
        return None

    def recently_closed_job(self, customer_email: str, days: int = 30) -> Optional[Dict[str, Any]]:
        if not (customer_email or "").strip():
            return None
        since = (utcnow() - dt.timedelta(days=days)).isoformat()
        rows = self._rows("""SELECT * FROM jobs WHERE customer_email=? AND stage IN ('paid','lost')
                             AND stage_changed_at >= ? ORDER BY stage_changed_at DESC LIMIT 1""",
                          (customer_email.lower(), since))
        return rows[0] if rows else None

    def unassigned_job_candidates(self) -> List[Dict[str, Any]]:
        """Recent (non-history) summarized emails not yet placed in a job or ruled out."""
        return self._rows("""SELECT * FROM emails WHERE job_id IS NULL AND COALESCE(history, 0) = 0
                             AND summary IS NOT NULL ORDER BY received_at""")

    # --- small key/value state (e.g. last digest date) -------------------
    def get_kv(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self._exec("INSERT INTO kv(key, value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # --- AI call log (for judging the local model) ----------------------------
    def log_ai(self, kind: str, email: Dict[str, Any], stats: Dict[str, Any], seconds: float,
               raw: str = "", parsed: Any = None, error: str = "", instructions: str = "",
               flags: Optional[List[str]] = None, model: str = "") -> int:
        cur = self._exec(
            """INSERT INTO ai_log (kind, model, email_id, subject, sender, email_excerpt,
               instructions, raw_output, parsed, error, seconds, tokens_in, tokens_out,
               tok_per_s, flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (kind, stats.get("model") or model, email.get("id"), email.get("subject"),
             f"{email.get('sender_name') or ''} <{email.get('sender_email') or ''}>",
             (email.get("body") or "")[:600], instructions or None, raw or None,
             json.dumps(parsed) if parsed is not None else None, error or None,
             round(seconds, 2), stats.get("tokens_in"), stats.get("tokens_out"),
             stats.get("tok_per_s"), json.dumps(flags or [])))
        self._exec("DELETE FROM ai_log WHERE id <= (SELECT MAX(id) FROM ai_log) - ?", (AI_LOG_KEEP,))
        return cur.lastrowid

    def set_ai_outcome(self, email_id: int, kind: str, outcome: str) -> None:
        """Note what happened to the latest output of `kind` for an email (e.g. how much was edited)."""
        self._exec("""UPDATE ai_log SET outcome=? WHERE id=(SELECT MAX(id) FROM ai_log
                      WHERE email_id=? AND kind=?)""", (outcome, email_id, kind))

    def ai_log(self, limit: int = 20, kind: str = "") -> List[Dict[str, Any]]:
        sql = "SELECT * FROM ai_log" + (" WHERE kind LIKE ?" if kind else "") + " ORDER BY id DESC LIMIT ?"
        rows = self._rows(sql, ((f"%{kind}%", limit) if kind else (limit,)))
        for r in rows:
            for key in ("flags",):
                try:
                    r[key] = json.loads(r[key] or "[]")
                except json.JSONDecodeError:
                    r[key] = []
            try:
                r["parsed"] = json.loads(r["parsed"]) if r["parsed"] else None
            except json.JSONDecodeError:
                pass
        return rows

    # --- sync log ---------------------------------------------------------
    def log_sync(self, ok: bool, fetched: int, message: str = "") -> None:
        self._exec("INSERT INTO sync_log (ok, fetched, message) VALUES (?,?,?)",
                   (1 if ok else 0, fetched, message[:500]))
        # Only the latest row is ever read; keep a few days for looking back by hand.
        self._exec("DELETE FROM sync_log WHERE id <= (SELECT MAX(id) FROM sync_log) - 1000")

    def last_sync(self) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None
