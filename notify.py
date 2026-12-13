"""Push notifications to your phone via ntfy (https://ntfy.sh, or self-hosted).

Install the ntfy app on your phone, subscribe to the same topic as NTFY_URL,
and urgent emails arrive as real push notifications.
"""

from __future__ import annotations

import requests

from config import logger

NTFY_PRIORITY = {"urgent": "5", "high": "4", "normal": "3", "low": "2"}
RANK = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


def should_notify(priority: str, min_priority: str) -> bool:
    return RANK.get(priority or "normal", 2) <= RANK.get(min_priority or "high", 1)


def send(ntfy_url: str, title: str, message: str, priority: str = "normal",
         click_url: str = "", token: str = "") -> bool:
    if not ntfy_url:
        return False
    headers = {"Title": title.encode("utf-8", "replace").decode("latin-1", "replace")[:200],
               "Priority": NTFY_PRIORITY.get(priority, "3"),
               "Tags": "email"}
    if click_url:
        headers["Click"] = click_url
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = requests.post(ntfy_url, data=message.encode("utf-8"), headers=headers, timeout=10)
        if not r.ok:
            logger.warning("ntfy returned %s: %s", r.status_code, r.text[:200])
        return r.ok
    except requests.RequestException as exc:
        logger.warning("Could not send notification: %s", exc)
        return False
