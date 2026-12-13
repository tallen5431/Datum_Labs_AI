"""Fetch new mail, triage it with the local model, and push alerts.

Runs in a background thread on a timer, and on demand from the Sync button.
Each step fails soft: if Ollama is asleep, mail is still stored and gets
triaged on a later pass; if mail is unreachable, the error shows in the UI.
"""

from __future__ import annotations

import threading
from typing import Optional

import notify
from assistant import triage
from config import Settings, logger
from mail import MailClient
from ollama_client import OllamaClient
from store import Store


class Poller:
    def __init__(self, settings: Settings, store: Store, mail: Optional[MailClient] = None,
                 llm: Optional[OllamaClient] = None, public_url: str = ""):
        self.settings = settings
        self.store = store
        self.mail = mail or MailClient(settings.mail)
        self.llm = llm or OllamaClient(settings.ollama_host, settings.ollama_model)
        self.public_url = public_url.rstrip("/")
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def sync_once(self) -> dict:
        if not self._run_lock.acquire(blocking=False):
            return {"ok": True, "fetched": 0, "triaged": 0, "message": "Sync already running"}
        try:
            fetched = 0
            if self.settings.mail.configured:
                try:
                    items = self.mail.fetch_recent(self.store.known_message_ids())
                    for item in items:
                        if self.store.add_email(item):
                            fetched += 1
                except Exception as exc:  # network, auth, IMAP errors
                    logger.error("Mail sync failed: %s", exc)
                    self.store.log_sync(False, 0, f"Mail: {exc}")
                    return {"ok": False, "fetched": 0, "triaged": 0, "message": str(exc)}
            triaged = self.triage_pending()
            self.remind_overdue()
            msg = f"{fetched} new, {triaged} summarized"
            self.store.log_sync(True, fetched, msg)
            return {"ok": True, "fetched": fetched, "triaged": triaged, "message": msg}
        finally:
            self._run_lock.release()

    def triage_pending(self) -> int:
        done = 0
        for row in self.store.untriaged():
            try:
                result = triage(self.llm, row, self.settings.business_context)
            except Exception as exc:
                logger.warning("Triage failed for email %s: %s", row["id"], exc)
                self.store.set_triage_error(row["id"], str(exc))
                break  # model likely unreachable; try again next pass
            self.store.set_triage(row["id"], result)
            done += 1
            if (not row.get("notified")
                    and notify.should_notify(result["priority"], self.settings.notify_min_priority)):
                link = f"{self.public_url}/email/{row['id']}" if self.public_url else ""
                notify.send(self.settings.ntfy_url,
                            f"[{result['priority'].upper()}] {row['sender_name']}: {row['subject']}",
                            result["summary"] or row["subject"], result["priority"],
                            click_url=link, token=self.settings.ntfy_token)
                self.store.mark_notified(row["id"])
        return done

    def remind_overdue(self) -> int:
        """Push a nudge for each reply owed longer than REPLY_REMIND_HOURS (once each)."""
        rows = self.store.overdue_replies(self.settings.reply_remind_hours)
        for row in rows:
            link = f"{self.public_url}/email/{row['id']}" if self.public_url else ""
            notify.send(self.settings.ntfy_url,
                        f"Still waiting on you: {row['sender_name']}",
                        f"{row['subject']}\n{row.get('summary') or ''}".strip(),
                        "high", click_url=link, token=self.settings.ntfy_token)
            self.store.mark_reminded(row["id"])
        return len(rows)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return

        def loop():
            while not self._stop.is_set():
                try:
                    self.sync_once()
                except Exception:
                    logger.exception("Background sync crashed")
                self._stop.wait(self.settings.poll_minutes * 60)

        self._thread = threading.Thread(target=loop, name="mail-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
