#!/usr/bin/env python3
"""Test the mail login from .env without starting the app.

Usage:  .venv/bin/python check_mail.py
Logs in read-only, lists your folders, and counts recent emails. Changes nothing.
"""

from __future__ import annotations

import imaplib
import sys


def main() -> int:
    from config import load_env_file, load_settings
    load_env_file()
    m = load_settings().mail
    if not m.configured:
        print("Set MAIL_IMAP_HOST, MAIL_USER and MAIL_PASSWORD in .env first.")
        return 1
    print(f"Connecting to {m.host}:{m.port} as {m.user} ...")
    try:
        conn = imaplib.IMAP4_SSL(m.host, m.port)
        conn.login(m.user, m.password)
    except imaplib.IMAP4.error as exc:
        print(f"Login refused: {exc}")
        n = len(m.password)
        print(f"The password in .env is {n} characters long"
              + ("." if n == 12 else " - Zoho app passwords are 12, so it is probably mistyped or pasted twice."))
        print("Check: IMAP Access is ON in Zoho Mail settings, the app password has no "
              "spaces, and MAIL_IMAP_HOST matches your Zoho region (.com/.eu/.in/.com.au).")
        return 2
    except OSError as exc:
        print(f"Could not reach {m.host}: {exc}")
        return 3
    _, folders = conn.list()
    names = [f.decode().rsplit(' "/" ', 1)[-1].strip('"') for f in folders or []]
    print("Login OK. Folders:", ", ".join(names))
    wanted = [("MAIL_FOLDERS", f) for f in m.folders] + [("MAIL_SENT_FOLDER", m.sent_folder),
              ("MAIL_DRAFTS_FOLDER", m.drafts_folder)] + [("MAIL_HISTORY_FOLDERS", f) for f in m.history_folders]
    for setting, name in wanted:
        if name and name not in names:
            print(f"Note: no folder named '{name}' ({setting}). Use one of the folders above.")
    inbox = m.folders[0] if m.folders else m.folder
    conn.select(inbox, readonly=True)
    import datetime as dt
    since = (dt.date.today() - dt.timedelta(days=m.lookback_days)).strftime("%d-%b-%Y")
    _, data = conn.uid("search", None, "SINCE", since)
    print(f"{len((data[0] or b'').split())} emails in {inbox} from the last {m.lookback_days} days.")
    conn.logout()
    return 0


if __name__ == "__main__":
    sys.exit(main())
