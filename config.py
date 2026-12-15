"""Settings for Datum Labs AI, all read from environment variables.

Kept in one place so the HTTP Server Manager card (or a .env file) can change
anything without editing code. Nothing secret has a default.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field

import sys

# stdout, not stderr: the HTTP Server Manager labels every stderr line [ERR].
logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="[%(asctime)s] %(levelname)s in %(module)s: %(message)s")
logger = logging.getLogger("datum_labs_ai")


ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def load_env_file(path: str = ENV_FILE) -> bool:
    """Read KEY=VALUE lines from .env into os.environ.

    A variable already set to a non-empty value (e.g. HOST/PORT from the server
    manager) wins. Done here, not only in Start.sh, so the settings apply
    however the app is launched.
    """
    try:
        with open(path, encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key and not os.environ.get(key):
            os.environ[key] = val
    return True


def clean_secret(value: str) -> str:
    """Drop terminal paste markers (ESC[200~ / ESC[201~), control chars and spaces."""
    return re.sub(r"\x1b\[20[01]~|[\x00-\x20\x7f]", "", value or "")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        logger.warning("%s is not a number; using %s", name, default)
        return default


def _list(name: str, default: str) -> tuple:
    return tuple(p.strip() for p in (os.getenv(name) or default).split(",") if p.strip())


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass
class MailSettings:
    host: str = ""
    port: int = 993
    user: str = ""
    password: str = ""
    folder: str = "INBOX"
    folders: tuple = ("INBOX",)          # every folder to watch; INBOX first
    sent_folder: str = "Sent"
    drafts_folder: str = "Drafts"
    lookback_days: int = 30
    max_per_sync: int = 50
    history_days: int = 365          # older mail shown in All mail (no AI); 0 = off
    history_folders: tuple = ("Archive",)   # extra folders to include in All mail

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password)


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8075
    db_path: str = "datum.db"
    ollama_host: str = "http://127.0.0.1:11434"
    ollama_model: str = "llama3.1:8b"
    draft_model: str = ""             # optional: a different model just for drafting replies
    poll_minutes: int = 5
    ntfy_url: str = ""          # e.g. https://ntfy.sh/datum-labs-<random>
    ntfy_token: str = ""
    notify_details: bool = False    # False: alerts carry no names, subjects or summaries
    notify_min_priority: str = "high"   # urgent | high | normal
    reply_remind_hours: int = 24        # nudge when someone has waited this long
    digest_time: str = "07:30"          # local time of the morning summary; "" = off
    digest_days: str = "mon-fri"        # mon-fri | daily
    business_context: str = ""
    signature: str = ""
    auth_user: str = ""
    auth_password: str = ""
    poller_enabled: bool = True
    backup_dir: str = ""                # "" = a 'backups' folder next to the database
    backup_keep: int = 14               # how many nightly copies to keep
    backup_time: str = "02:30"          # local time of the nightly backup; "" = off
    mail: MailSettings = field(default_factory=MailSettings)


def business_context(owner: str, context: str) -> str:
    """What the model is told about who it works for. The .env.example placeholder
    ("Datum Labs is a ... We serve ...") is ignored rather than fed to the model."""
    owner, context = owner.strip(), context.strip()
    if "..." in context or "…" in context:
        logger.warning("BUSINESS_CONTEXT still has the example's '...' placeholders; ignoring it")
        context = ""
    parts = [f"The owner is {owner}." if owner else "", context]
    return " ".join(p for p in parts if p)


def signature(sig: str, owner: str) -> str:
    sig = sig.replace("\\n", "\n").strip()
    if not sig and owner.strip():
        sig = f"Best regards,\n{owner.strip()}"
    return sig


def load_settings() -> Settings:
    base = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return Settings(
        host=os.getenv("HOST", "0.0.0.0"),
        port=_int("PORT", 8075),
        db_path=os.getenv("DATUM_DB", "datum.db"),
        ollama_host=base,
        ollama_model=os.getenv("OLLAMA_MODEL", "llama3.1:8b"),
        draft_model=os.getenv("DRAFT_MODEL", "").strip(),
        poll_minutes=max(1, _int("POLL_MINUTES", 5)),
        ntfy_url=os.getenv("NTFY_URL", "").strip(),
        ntfy_token=os.getenv("NTFY_TOKEN", "").strip(),
        notify_details=os.getenv("NOTIFY_DETAILS", "private").strip().lower() in ("full", "1", "true", "yes"),
        notify_min_priority=os.getenv("NOTIFY_MIN_PRIORITY", "high").strip().lower(),
        digest_time=os.getenv("DIGEST_TIME", "07:30").strip(),
        digest_days=os.getenv("DIGEST_DAYS", "mon-fri").strip().lower(),
        backup_dir=os.getenv("BACKUP_DIR", "").strip(),
        backup_keep=max(1, _int("BACKUP_KEEP", 14)),
        backup_time=os.getenv("BACKUP_TIME", "02:30").strip(),
        reply_remind_hours=max(1, _int("REPLY_REMIND_HOURS", 24)),
        business_context=business_context(os.getenv("OWNER_NAME", ""), os.getenv("BUSINESS_CONTEXT", "")),
        signature=signature(os.getenv("EMAIL_SIGNATURE", ""), os.getenv("OWNER_NAME", "")),
        auth_user=os.getenv("DATUM_AUTH_USER", "").strip(),
        auth_password=os.getenv("DATUM_AUTH_PASSWORD", ""),
        poller_enabled=_bool("POLLER_ENABLED", True),
        mail=MailSettings(
            host=os.getenv("MAIL_IMAP_HOST", "").strip(),
            port=_int("MAIL_IMAP_PORT", 993),
            user=os.getenv("MAIL_USER", "").strip(),
            password=clean_secret(os.getenv("MAIL_PASSWORD", "")),
            folder=os.getenv("MAIL_FOLDER", "INBOX"),
            folders=_list("MAIL_FOLDERS", "INBOX,Notification,Newsletter"),
            sent_folder=os.getenv("MAIL_SENT_FOLDER", "Sent").strip(),
            drafts_folder=os.getenv("MAIL_DRAFTS_FOLDER", "Drafts"),
            lookback_days=max(1, _int("MAIL_LOOKBACK_DAYS", 30)),
            max_per_sync=max(1, _int("MAIL_MAX_PER_SYNC", 50)),
            history_days=max(0, _int("MAIL_HISTORY_DAYS", 365)),
            history_folders=_list("MAIL_HISTORY_FOLDERS", "Archive"),
        ),
    )


def fmt(d, pattern: str) -> str:
    """strftime that also understands %-d and %-I (no leading zero) on Windows, where the
    C library rejects them."""
    pattern = pattern.replace("%-d", str(d.day))
    if "%-I" in pattern:
        pattern = pattern.replace("%-I", str(d.hour % 12 or 12))
    return d.strftime(pattern)

