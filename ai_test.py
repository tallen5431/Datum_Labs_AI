"""Run the model over recent emails just to see how it does.

Summaries and drafts made here are written to the AI log only: the emails,
their summaries and any saved drafts are left exactly as they were. Pick a
different model to compare it with the one you use day to day.
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

from assistant import DEFAULT_REPLY_OPTIONS, draft_reply, triage
from config import Settings, logger, fmt
from store import Store, utcnow

_lock = threading.Lock()
STATUS_KEY = "ai_test_status"


def is_running() -> bool:
    return _lock.locked()


def run_test(store: Store, client, settings: Settings, record: Callable, count: int = 5,
             drafts: bool = True) -> str:
    """Blocking. Returns a one-line result. Does nothing if a test is already running."""
    if not _lock.acquire(blocking=False):
        return "A test is already running."
    try:
        rows = [store.with_history(r) for r in
                store._rows("SELECT * FROM emails ORDER BY received_at DESC LIMIT ?", (count,))]
        if not rows:
            store.set_kv(STATUS_KEY, "No emails to test with yet.")
            return "No emails to test with yet."
        model = client.model
        done = failed = 0
        for i, row in enumerate(rows, 1):
            store.set_kv(STATUS_KEY, f"Running {model}: email {i} of {len(rows)}…")
            try:
                result = triage(client, row, settings.business_context, record=record,
                                kind="test summary")
                if drafts and result["needs_reply"]:
                    idea = (result["reply_options"] or DEFAULT_REPLY_OPTIONS)[0]
                    draft_reply(client, row, idea, settings.business_context, settings.signature,
                                record=_as(record, "test draft"))
                done += 1
            except Exception as exc:  # logged by the recorder; keep going unless the server is gone
                failed += 1
                logger.warning("AI test failed on email %s: %s", row["id"], exc)
                if "Could not reach" in str(exc):
                    break
        msg = (f"Tested {model} on {done} email{'s' if done != 1 else ''}"
               + (f", {failed} failed" if failed else "")
               + f" ({fmt(utcnow().astimezone(), '%a %-I:%M %p')}).")
        store.set_kv(STATUS_KEY, msg)
        return msg
    finally:
        _lock.release()


def _as(record: Optional[Callable], kind: str) -> Optional[Callable]:
    """Relabel the draft recorder's kind (draft_reply always says 'draft')."""
    if record is None:
        return None
    return lambda **kw: record(**{**kw, "kind": kind})


def start_in_background(*args, **kwargs) -> bool:
    if is_running():
        return False
    threading.Thread(target=run_test, args=args, kwargs=kwargs, name="ai-test", daemon=True).start()
    return True
