"""Nightly backup of the app's database: job notes, stages, quotes, summaries and history.

Emails themselves stay in Zoho; this keeps what only exists here. Uses SQLite's own backup
API, so it is safe while the app is running, then gzips the copy. Keeps the newest N.
"""

from __future__ import annotations

import datetime as dt
import glob
import gzip
import logging
import os
import shutil
import sqlite3
import threading
import uuid
from typing import List, Optional

logger = logging.getLogger(__name__)

PREFIX = "datum-"
SUFFIX = ".db.gz"
_LOCK = threading.Lock()   # one backup at a time (nightly run, "Back up now", double taps)


def backup_dir(db_path: str, configured: str = "") -> str:
    """BACKUP_DIR if set, else a 'backups' folder next to the database."""
    if configured.strip():
        return os.path.abspath(os.path.expanduser(configured.strip()))
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")


def make_backup(db_path: str, dest_dir: str, keep: int = 14, now: Optional[dt.datetime] = None) -> str:
    """Write dest_dir/datum-YYYY-MM-DD-HHMM.db.gz and prune to the newest `keep`. Returns the path."""
    with _LOCK:
        return _make_backup(db_path, dest_dir, keep, now)


def _make_backup(db_path: str, dest_dir: str, keep: int, now: Optional[dt.datetime]) -> str:
    os.makedirs(dest_dir, mode=0o700, exist_ok=True)
    stamp = (now or dt.datetime.now().astimezone()).strftime("%Y-%m-%d-%H%M")
    final = os.path.join(dest_dir, f"{PREFIX}{stamp}{SUFFIX}")
    tag = uuid.uuid4().hex[:8]
    tmp_db = os.path.join(dest_dir, f".tmp-{tag}.db")
    tmp_gz = os.path.join(dest_dir, f".tmp-{tag}.gz")
    try:
        src = sqlite3.connect(db_path)
        try:
            dst = sqlite3.connect(tmp_db)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        # Read-only, so a missing copy is an error rather than a new empty database.
        check = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("the backup copy failed its integrity check")
            if not check.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]:
                raise RuntimeError("the backup copy is empty")
        finally:
            check.close()
        with open(tmp_db, "rb") as fin, gzip.open(tmp_gz, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.chmod(tmp_gz, 0o600)
        os.replace(tmp_gz, final)
    finally:
        for p in (tmp_db, tmp_gz):
            if os.path.exists(p):
                os.remove(p)
    prune(dest_dir, keep)
    return final


def list_backups(dest_dir: str) -> List[str]:
    """Newest first."""
    return sorted(glob.glob(os.path.join(glob.escape(dest_dir), f"{PREFIX}*{SUFFIX}")), reverse=True)


def prune(dest_dir: str, keep: int) -> None:
    for old in list_backups(dest_dir)[max(1, keep):]:
        try:
            os.remove(old)
        except OSError as exc:
            logger.warning("Could not remove old backup %s: %s", old, exc)
