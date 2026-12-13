"""SQLite storage for emails, their AI summaries, drafts and tasks."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from typing import Any, Dict, List, Optional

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
CREATE INDEX IF NOT EXISTS idx_emails_received ON emails(received_at DESC);
CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY,
    at        TEXT DEFAULT (datetime('now')),
    ok        INTEGER,
    fetched   INTEGER,
    message   TEXT
);
"""

PRIORITY_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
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
        if "action_items" in d:
            try:
                d["action_items"] = json.loads(d["action_items"] or "[]")
            except json.JSONDecodeError:
                d["action_items"] = []
        return d

    # --- emails -----------------------------------------------------------
    def known_message_ids(self) -> set:
        with self._lock:
            return {r[0] for r in self._conn.execute("SELECT message_id FROM emails")}

    def add_email(self, item) -> Optional[int]:
        cur = self._exec(
            """INSERT OR IGNORE INTO emails
               (message_id, uid, subject, sender_name, sender_email, recipients, cc,
                received_at, body, refs)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (item.message_id, item.uid, item.subject, item.sender_name, item.sender_email,
             item.to, item.cc, item.date, item.body, item.references))
        return cur.lastrowid if cur.rowcount else None

    def set_triage(self, email_id: int, triage: Dict[str, Any]) -> None:
        self._exec(
            """UPDATE emails SET summary=?, priority=?, category=?, needs_reply=?,
               action_items=?, due_date=?, triage_error=NULL WHERE id=?""",
            (triage.get("summary", ""), triage.get("priority", "normal"),
             triage.get("category", ""), 1 if triage.get("needs_reply") else 0,
             json.dumps(triage.get("action_items") or []), triage.get("due_date") or None,
             email_id))

    def set_triage_error(self, email_id: int, error: str) -> None:
        self._exec("UPDATE emails SET triage_error=? WHERE id=?", (error[:500], email_id))

    def set_draft(self, email_id: int, draft: str) -> None:
        self._exec("UPDATE emails SET draft=? WHERE id=?", (draft, email_id))

    def set_status(self, email_id: int, status: str) -> None:
        if status not in ("open", "done", "snoozed"):
            raise ValueError(status)
        self._exec("UPDATE emails SET status=? WHERE id=?", (status, email_id))

    def mark_notified(self, email_id: int) -> None:
        self._exec("UPDATE emails SET notified=1 WHERE id=?", (email_id,))

    def overdue_replies(self, hours: int) -> List[Dict[str, Any]]:
        """Open emails that need a reply and have waited longer than `hours`, not yet reminded."""
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
        return self._rows(
            """SELECT * FROM emails WHERE status='open' AND needs_reply=1 AND reminded=0
               AND received_at < ? ORDER BY received_at""", (cutoff,))

    def mark_reminded(self, email_id: int) -> None:
        self._exec("UPDATE emails SET reminded=1 WHERE id=?", (email_id,))

    def get(self, email_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM emails WHERE id=?", (email_id,))
        return rows[0] if rows else None

    def untriaged(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self._rows(
            "SELECT * FROM emails WHERE summary IS NULL ORDER BY received_at DESC LIMIT ?",
            (limit,))

    def inbox(self, status: str = "open", limit: int = 200) -> List[Dict[str, Any]]:
        rows = self._rows(
            "SELECT * FROM emails WHERE status=? ORDER BY received_at DESC LIMIT ?",
            (status, limit))
        # Most important first; among replies owed, whoever has waited longest first.
        rows.sort(key=lambda r: (PRIORITY_ORDER.get(r.get("priority") or "normal", 2),
                                 -(r.get("needs_reply") or 0),
                                 r["received_at"] if r.get("needs_reply") else ""))
        return rows

    def open_action_items(self) -> List[Dict[str, Any]]:
        out = []
        for r in self._rows("SELECT * FROM emails WHERE status='open' ORDER BY received_at DESC"):
            for task in r["action_items"]:
                out.append({"task": task, "email_id": r["id"], "subject": r["subject"],
                            "sender": r["sender_name"], "due_date": r["due_date"]})
        return out

    # --- sync log ---------------------------------------------------------
    def log_sync(self, ok: bool, fetched: int, message: str = "") -> None:
        self._exec("INSERT INTO sync_log (ok, fetched, message) VALUES (?,?,?)",
                   (1 if ok else 0, fetched, message[:500]))

    def last_sync(self) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None
