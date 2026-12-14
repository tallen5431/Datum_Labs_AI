"""Jobs: one per piece of customer work (a part to quote, model, print and ship).

Emails are summaries of what people *say*; a job is what is actually *happening*. Each job
moves through STAGES by hand, and carries a short note in the owner's own words ("printing
next week, 3 pieces"). Those two facts are what status-update drafts are written from, so the
AI never has to guess how the work is going.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional

from store import Store, norm_subject, utcnow

# In order. The last two close the job.
STAGES = ["quote requested", "quoted", "approved", "modeling", "printing", "shipped", "paid"]
CLOSED = ("paid", "lost")
ALL_STAGES = STAGES + ["lost"]

LABELS = {
    "quote requested": "Quote requested", "quoted": "Quoted", "approved": "Approved",
    "modeling": "Modeling", "printing": "Printing", "shipped": "Shipped", "paid": "Paid",
    "lost": "Didn't go ahead",
}

SHORT = {"quote requested": "Request", "quoted": "Quoted", "approved": "Approved", "modeling": "Model",
         "printing": "Print", "shipped": "Shipped", "paid": "Paid", "lost": "Lost"}

# What "moving it forward" means at each stage, for the one-tap button.
NEXT_ACTION = {
    "quote requested": "Quote sent", "quoted": "Customer approved", "approved": "Start modeling",
    "modeling": "Start printing", "printing": "Shipped", "shipped": "Paid",
}

# A job is "stuck" when it has sat in a stage this long with nothing sent to the customer.
STUCK_DAYS = {
    "quote requested": 2,   # someone is waiting for a price
    "quoted": 5,            # they've gone quiet: follow up
    "approved": 3,
    "modeling": 7,
    "printing": 7,
    "shipped": 14,          # payment?
}

# Email categories that are customer work. Cold outreach and newsletters never become jobs.
JOB_CATEGORIES = ("quote/sales", "client", "project")


def next_stage(stage: str) -> Optional[str]:
    if stage not in STAGES:
        return None
    i = STAGES.index(stage)
    return STAGES[i + 1] if i + 1 < len(STAGES) else None


def _parse(iso: Optional[str]) -> Optional[dt.datetime]:
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def days_since(iso: Optional[str], now: Optional[dt.datetime] = None) -> Optional[int]:
    d = _parse(iso)
    return None if d is None else max(0, ((now or utcnow()) - d).days)


def stuck_reason(job: Dict[str, Any], now: Optional[dt.datetime] = None) -> Optional[str]:
    """Why this job needs a nudge, or None. Quiet time counts from the later of the stage
    change and the last email you sent the customer."""
    limit = STUCK_DAYS.get(job.get("stage"))
    if limit is None:
        return None
    marks = [d for d in (_parse(job.get("stage_changed_at")), _parse(job.get("last_sent"))) if d]
    if not marks:
        return None
    quiet = ((now or utcnow()) - max(marks)).days
    if quiet < limit:
        return None
    if job["stage"] == "quoted":
        return f"No answer to your quote for {quiet} days: follow up?"
    if job["stage"] == "quote requested":
        return f"Waiting {quiet} days for a quote"
    if job["stage"] == "shipped":
        return f"Shipped {quiet} days ago: paid yet?"
    return f"No update to the customer in {quiet} days"


def stuck_jobs(store: Store, now: Optional[dt.datetime] = None) -> List[Dict[str, Any]]:
    out = []
    for job in store.jobs():
        reason = stuck_reason(job, now)
        if reason:
            out.append({**job, "stuck": reason})
    return out


def nudges(store: Store, now: Optional[dt.datetime] = None) -> List[Dict[str, Any]]:
    """Stuck jobs that aren't already on your reply list (where the customer has an
    unanswered email waiting, that email is the reminder)."""
    return [j for j in stuck_jobs(store, now) if not j.get("waiting_since")]


def job_title(subject: str) -> str:
    """'Re: Quote request: D-shaped mezuzah cap' -> 'D-shaped mezuzah cap'."""
    t = norm_subject(subject or "")
    for prefix in ("quote request:", "quote request -", "request for quote:", "rfq:", "part quote —",
                   "part quote -", "part quote:"):
        if t.startswith(prefix):
            t = t[len(prefix):].strip()
    # norm_subject lowercases; take the same span from the original to keep its capitals.
    original = (subject or "").strip()
    pos = original.lower().rfind(t) if t else -1
    title = original[pos:pos + len(t)] if pos >= 0 else t
    title = (title or subject or "New job").strip()[:80]
    return title[:1].upper() + title[1:]


def assign(store: Store, email: Dict[str, Any]) -> Optional[int]:
    """Put a summarized email into the right job, creating one for a new customer request.

    - Already placed (or ruled out with job_id = -1): left alone.
    - From a customer with an open job: added to it.
    - Customer work (quote/sales, client, project) with no open job: a new job, at
      "quote requested" when they want a price, else "approved" work in progress.
    Returns the job id, or None.
    """
    current = email.get("job_id")
    if current is not None or email.get("history"):
        return current if current and current > 0 else None
    if not email.get("summary"):
        return None
    job = store.open_job_for(email.get("sender_email") or "")
    if job:
        store.link_email(email["id"], job["id"])
        store.add_job_event(job["id"], "email", f"Email: {email.get('subject') or ''}",
                            email.get("received_at"))
        return job["id"]
    if email.get("category") not in JOB_CATEGORIES or email.get("priority") == "low":
        return None
    stage = "quote requested" if email.get("category") == "quote/sales" else "approved"
    job_id = store.create_job(job_title(email.get("subject")), email.get("sender_name") or "",
                              email.get("sender_email") or "", stage, now=email.get("received_at"))
    store.link_email(email["id"], job_id)
    return job_id


def assign_pending(store: Store) -> int:
    """Place every summarized email that hasn't been placed yet, oldest first, so a
    customer's first request creates the job and later emails join it."""
    n = 0
    for email in store.unassigned_job_candidates():
        if assign(store, email):
            n += 1
    return n


def specs_for(store: Store, job_id: int) -> List[str]:
    """Measurements, quantities and part numbers quoted from the job's emails, oldest first,
    without repeats."""
    seen, out = set(), []
    for e in reversed(store.job_emails(job_id)):
        for s in e.get("specs") or []:
            key = s.strip().lower()
            if key and key not in seen:
                seen.add(key)
                out.append(s.strip())
    return out


def facts_for_draft(job: Dict[str, Any], now: Optional[dt.datetime] = None) -> str:
    """The job's real state, as true facts the reply may use. Only what the owner set."""
    lines = [f"Stage: {LABELS.get(job['stage'], job['stage'])}"]
    days = days_since(job.get("stage_changed_at"), now)
    if days is not None:
        lines[0] += f" (for {days} day{'s' if days != 1 else ''})"
    if (job.get("note") or "").strip():
        lines.append(f"Owner's note on where it stands: {job['note'].strip()}")
    return "\n".join(lines)
