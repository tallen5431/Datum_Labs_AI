"""Fetch new mail, triage it with the local model, and push alerts.

Runs in a background thread on a timer, and on demand from the Sync button.
Each step fails soft: if Ollama is asleep, mail is still stored and gets
triaged on a later pass; if one folder is missing, the others still sync.
"""

from __future__ import annotations

import datetime as dt
import threading
from typing import Optional

import backup
import notify
from assistant import PROMPT_VERSION, triage
from config import Settings, logger
from mail import MailClient
from ollama_client import OllamaClient
import jobs
from store import Store, utcnow

# Mail older than this when first seen (e.g. a first sync that reads back a month)
# is filed quietly: no "new email" push. Reminders stop for replies older than
# REMIND_MAX_DAYS: by then a push is noise, and the red badge is still there.
ALERT_MAX_AGE = dt.timedelta(hours=48)
REMIND_MAX_DAYS = 14

DAYS = {"mon-fri": range(0, 5), "weekdays": range(0, 5), "daily": range(0, 7),
        "every day": range(0, 7)}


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
        self.record = None   # set by the app: writes each model call to the AI log

    def _link(self, path: str = "/") -> str:
        return f"{self.public_url}{path}" if self.public_url else ""

    # --- one full pass -------------------------------------------------------
    def sync_once(self, now: Optional[dt.datetime] = None) -> dict:
        if not self._run_lock.acquire(blocking=False):
            return {"ok": True, "fetched": 0, "triaged": 0, "message": "Sync already running"}
        try:
            self.maybe_backup(now)
            fetched, problems = 0, []
            if self.settings.mail.configured:
                known = self.store.known_message_ids()
                folders = self.settings.mail.folders or (self.settings.mail.folder,)
                for i, folder in enumerate(folders):
                    try:
                        for item in self.mail.fetch_recent(known, folder):
                            if self.store.add_email(item):
                                known.add(item.message_id)
                                fetched += 1
                    except Exception as exc:  # network, login, missing folder
                        logger.error("Mail sync failed for %s: %s", folder, exc)
                        if i == 0:  # the inbox itself failed: nothing else will work
                            self.store.log_sync(False, 0, f"Mail: {exc}")
                            return {"ok": False, "fetched": 0, "triaged": 0, "message": str(exc)}
                        problems.append(f"{folder}: {exc}")
                try:
                    sent = self.mail.fetch_sent()
                    self.store.add_contacts(sent)
                    self.store.mark_replied_from_sent(sent)
                except Exception as exc:
                    logger.warning("Could not read the Sent folder: %s", exc)
                    problems.append(f"Sent: {exc}")
            self.store.supersede_threads()
            self.store.wake_snoozed(now)
            triaged = self.triage_pending()
            try:
                jobs.assign_pending(self.store)
            except Exception:  # jobs must never stop mail from syncing
                logger.exception("Could not sort emails into jobs")
            self.remind_overdue()
            self.maybe_send_digest(now)
            self.import_history()
            msg = f"{fetched} new, {triaged} summarized"
            if problems:
                msg += " (" + "; ".join(problems) + ")"
            self.store.log_sync(True, fetched, msg)
            return {"ok": True, "fetched": fetched, "triaged": triaged, "message": msg}
        finally:
            self._run_lock.release()

    def maybe_backup(self, now: Optional[dt.datetime] = None, force: bool = False) -> Optional[str]:
        """Back up once per day: due when the last good backup is older than the most recent
        BACKUP_TIME (local). A night the app was off is made up on its next sync, whatever the
        time. A failure is retried at the next BACKUP_TIME, not every few minutes."""
        local = (now or utcnow()).astimezone()
        slot = None
        if not force:
            t = self.settings.backup_time
            if not t:
                return None
            try:
                hh, mm = (int(x) for x in t.split(":", 1))
                slot = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
            except ValueError:
                logger.warning("BACKUP_TIME %r is not HH:MM", t)
                return None
            if local < slot:
                slot -= dt.timedelta(days=1)
            last = self.store.get_kv("backup_last")
            if last and dt.datetime.fromisoformat(last) >= slot:
                return None
            if self.store.get_kv("backup_tried") == slot.isoformat():
                return None
            self.store.set_kv("backup_tried", slot.isoformat())
        try:
            path = backup.make_backup(self.settings.db_path,
                                      backup.backup_dir(self.settings.db_path, self.settings.backup_dir),
                                      self.settings.backup_keep, local)
        except Exception as exc:
            logger.error("Backup failed: %s", exc)
            self.store.set_kv("backup_error", f"{utcnow().isoformat()} {exc}")
            return None
        self.store.set_kv("backup_last", local.astimezone(dt.timezone.utc).isoformat())
        self.store.set_kv("backup_error", "")
        logger.info("Backed up to %s", path)
        return path

    def triage_pending(self) -> int:
        done = 0
        for row in self.store.untriaged(version=PROMPT_VERSION):
            try:
                result = triage(self.llm, row, self.settings.business_context, record=self.record)
            except Exception as exc:
                logger.warning("Triage failed for email %s: %s", row["id"], exc)
                self.store.set_triage_error(row["id"], str(exc))
                if _model_down(exc):
                    break  # every email would fail the same way; try again next pass
                continue   # this email's reply was unusable: move on to the others
            self.store.set_triage(row["id"], result)
            done += 1
            if (not row.get("notified") and row.get("status") == "open"
                    and _age(row) <= ALERT_MAX_AGE
                    and notify.should_notify(result["priority"], self.settings.notify_min_priority)):
                if self.settings.notify_details:
                    title = f"[{result['priority'].upper()}] {row['sender_name']}: {row['subject']}"
                    body = result["summary"] or row["subject"]
                else:  # nothing about the client leaves your network
                    title = f"New {result['priority']}-priority email"
                    body = f"{_kind(result.get('category'))} · tap to open"
                notify.send(self.settings.ntfy_url, title, body, result["priority"],
                            click_url=self._link(f"/email/{row['id']}"), token=self.settings.ntfy_token)
                self.store.mark_notified(row["id"])
        return done

    HISTORY_BATCH = 40    # older emails per folder per sync, so a big mailbox fills in gradually

    def import_history(self) -> int:
        """Bring older mail into All mail, a batch at a time: no AI, no alerts, marked done."""
        ms = self.settings.mail
        if ms.history_days <= ms.lookback_days:
            return 0
        added = 0
        for folder in dict.fromkeys((*ms.folders, *ms.history_folders)):
            key = f"history_done:{folder}"
            # Folders the normal sync doesn't read (Archive) are checked every time, for
            # recent mail too, so something filed there today still reaches All mail.
            only_here = folder not in ms.folders
            if self.store.get_kv(key) == str(ms.history_days) and not only_here:
                continue
            if self.store.get_kv(key) == "missing":
                continue
            try:
                known = self.store.known_message_ids()
                items = self.mail.fetch_history(known, folder, self.HISTORY_BATCH, include_recent=only_here)
            except Exception as exc:  # a missing Archive folder is fine
                logger.info("History import skipped %s: %s", folder, exc)
                if "No folder named" in str(exc):
                    self.store.set_kv(key, "missing")
                continue
            for item in items:
                if self.store.add_email(item, history=True):
                    added += 1
            if len(items) < self.HISTORY_BATCH:
                self.store.set_kv(key, str(ms.history_days))
        if added:
            logger.info("Added %d older emails to All mail", added)
        return added

    def remind_overdue(self) -> int:
        """Push a nudge for each reply owed longer than REPLY_REMIND_HOURS (once each)."""
        rows = self.store.overdue_replies(self.settings.reply_remind_hours, REMIND_MAX_DAYS)
        for row in rows:
            if self.settings.notify_details:
                title = f"Still waiting on you: {row['sender_name']}"
                body = f"{row['subject']}\n{row.get('summary') or ''}".strip()
            else:
                title = f"Someone has waited {wait_text(row['received_at'])} for a reply"
                body = f"{_kind(row.get('category'))} · tap to open"
            notify.send(self.settings.ntfy_url, title, body, "high", click_url=self._link(f"/email/{row['id']}"),
                        token=self.settings.ntfy_token)
            self.store.mark_reminded(row["id"])
        return len(rows)

    # --- morning digest ------------------------------------------------------
    def maybe_send_digest(self, now: Optional[dt.datetime] = None) -> bool:
        """Send the daily summary once, at or after DIGEST_TIME on digest days."""
        t = self.settings.digest_time
        if not t or not self.settings.ntfy_url:
            return False
        local = (now or utcnow()).astimezone()
        try:
            hh, mm = (int(x) for x in t.split(":", 1))
        except ValueError:
            logger.warning("DIGEST_TIME %r is not HH:MM", t)
            return False
        if local.weekday() not in DAYS.get(self.settings.digest_days, range(0, 5)):
            return False
        if (local.hour, local.minute) < (hh, mm):
            return False
        today = local.date().isoformat()
        if self.store.get_kv("digest_sent") == today:
            return False
        title, body = build_digest(self.store, local, self.settings.notify_details)
        notify.send(self.settings.ntfy_url, title, body, "normal",
                    click_url=self._link("/"), token=self.settings.ntfy_token)
        self.store.set_kv("digest_sent", today)
        return True

    # --- background loop -----------------------------------------------------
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


def _age(row: dict) -> dt.timedelta:
    try:
        return utcnow() - dt.datetime.fromisoformat(row["received_at"])
    except (KeyError, TypeError, ValueError):
        return dt.timedelta(0)


def _model_down(exc: Exception) -> bool:
    """Ollama unreachable, timing out, or answering with an error (e.g. model not found)."""
    import requests
    from ollama_client import OllamaError
    if isinstance(exc, requests.RequestException):
        return True
    return isinstance(exc, OllamaError) and str(exc).startswith(("Could not reach", "Ollama returned"))


def wait_text(received_at: str, now: Optional[dt.datetime] = None) -> str:
    try:
        then = dt.datetime.fromisoformat(received_at)
    except (TypeError, ValueError):
        return ""
    mins = max(0, int(((now or utcnow()) - then).total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    return "1 day" if days == 1 else f"{days} days"


def _kind(category: Optional[str]) -> str:
    return (category or "email").capitalize()


def build_digest(store: Store, local_now: dt.datetime, details: bool = True) -> tuple:
    waiting = store.waiting()
    due = store.due_soon(local_now.date())
    new = store.new_since(local_now - dt.timedelta(hours=24))
    title = (f"Good morning: {len(waiting)} waiting on you" if waiting
             else "Good morning: nobody is waiting on you")
    lines = []
    stuck = jobs.nudges(store)
    if not details:  # counts only: nothing about the client leaves your network
        if waiting:
            lines.append(f"Longest wait: {wait_text(waiting[0]['received_at'])}.")
        if due:
            lines.append(f"{len(due)} due soon.")
        if stuck:
            lines.append(f"{len(stuck)} job{'s' if len(stuck) != 1 else ''} need a nudge.")
        lines.append(f"{len(new)} new in the last 24 hours.")
        return title, "\n".join(lines)
    for r in waiting[:3]:
        lines.append(f"• {r['sender_name']} ({wait_text(r['received_at'])}): {r['subject']}")
    if len(waiting) > 3:
        lines.append(f"  …and {len(waiting) - 3} more")
    if due:
        lines.append("Due soon: " + "; ".join(f"{r['subject']} ({r['due_date']})" for r in due[:3]))
    for j in stuck[:3]:
        lines.append(f"• Job: {j['title']}: {j['stuck']}")
    lines.append(f"{len(new)} new in the last 24 hours.")
    return title, "\n".join(lines)
