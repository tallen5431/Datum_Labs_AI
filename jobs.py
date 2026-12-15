"""Jobs: one per piece of customer work (a part to quote, model, print and ship).

Emails are summaries of what people *say*; a job is what is actually *happening*. Each job
moves through STAGES by hand, and carries a short note in the owner's own words ("printing
next week, 3 pieces"). Those two facts are what status-update drafts are written from, so the
AI never has to guess how the work is going.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional, Tuple

from store import Store, norm_subject, utcnow

# In order. "paid" closes a finished job; "lost" (only in ALL_STAGES) closes one that didn't go ahead.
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


def initial_stage(email: Dict[str, Any]) -> str:
    """Where a new job starts: waiting for a price, or already agreed work."""
    return "quote requested" if email.get("category") == "quote/sales" else "approved"


CUTOFF_KEY = "jobs_auto_since"
NOT_A_JOB = 0   # checked by the app and left out; -1 is the owner's own "Not a job"


def _is_new_work(email: Dict[str, Any]) -> bool:
    """Clearly a request for work: a quote request, or a client asking for something."""
    if email.get("priority") == "low" or email.get("category") not in JOB_CATEGORIES:
        return False
    if email.get("category") == "quote/sales":
        return True
    return bool(email.get("needs_reply")) and bool(email.get("action_items"))


def _still_open(email: Dict[str, Any]) -> bool:
    return email.get("status") in ("open", "snoozed") and not email.get("replied_at")


def assign(store: Store, email: Dict[str, Any], cutoff: Optional[str] = None) -> Optional[int]:
    """Put a summarized email into the right job, creating one for a new request.

    1. A reply in a job's conversation (same subject, or it answers a job email) joins that
       job, even a closed one, which stays closed.
    2. A new quote request gets its own job, even when the customer has another open job.
    3. Anything else from a customer with exactly one open job, sent since it started, joins it.
    4. Other clear work requests that are still waiting on you start a job, unless that
       customer's job closed recently (a thank-you after "Paid" is not new work).
    Every email is decided once: what isn't placed is marked 0 so it isn't looked at again.
    Mail from before the jobs board existed only starts a job if it still needs a reply.
    Returns the job id, or None.
    """
    current = email.get("job_id")
    if current is not None or email.get("history"):
        return current if current and current > 0 else None
    if not email.get("summary"):
        return None
    sender = (email.get("sender_email") or "").strip().lower()
    if not sender:
        store.link_email(email["id"], NOT_A_JOB)
        return None

    def join(job: Dict[str, Any]) -> int:
        store.link_email(email["id"], job["id"])
        store.add_job_event(job["id"], "email", f"Email: {email.get('subject') or ''}",
                            email.get("received_at"))
        return job["id"]

    job = store.thread_job(email)
    if job:
        return join(job)
    new_work = _is_new_work(email)
    if not new_work or email.get("category") != "quote/sales":
        open_jobs = store.open_jobs_for(sender)
        if (email.get("category") in JOB_CATEGORIES + ("billing", "scheduling")) and len(open_jobs) == 1 \
                and (email.get("received_at") or "") >= (open_jobs[0].get("created_at") or ""):
            return join(open_jobs[0])
    old = cutoff is not None and (email.get("received_at") or "") < cutoff
    if (not new_work or not _still_open(email) or (old and not email.get("needs_reply"))
            or (email.get("category") != "quote/sales" and store.recently_closed_job(sender))):
        store.link_email(email["id"], NOT_A_JOB)
        return None
    job_id = store.create_job(job_title(email.get("subject")), email.get("sender_name") or "",
                              sender, initial_stage(email), now=email.get("received_at"))
    store.link_email(email["id"], job_id)
    return job_id


def assign_pending(store: Store) -> int:
    """Place every summarized email that hasn't been placed yet, oldest first, so a
    customer's first request creates the job and later emails join it."""
    cutoff = store.get_kv(CUTOFF_KEY)
    if cutoff is None:
        cutoff = utcnow().isoformat()
        store.set_kv(CUTOFF_KEY, cutoff)
    n = 0
    for email in store.unassigned_job_candidates():
        if assign(store, email, cutoff):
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


def note_is_current(job: Dict[str, Any]) -> bool:
    """A note written before the last stage change may describe an earlier stage."""
    note = (job.get("note") or "").strip()
    if not note:
        return False
    return (job.get("note_updated_at") or "") >= (job.get("stage_changed_at") or "")


def facts_for_draft(job: Dict[str, Any], now: Optional[dt.datetime] = None) -> Tuple[str, str]:
    """The job's real state for a draft: (text shown to the model, text the fact guard may
    trust). The stage's age is context only; it is not a promise, so it never vouches for a
    timescale or price in the draft. Only a note written since the last stage change is used."""
    label = LABELS.get(job["stage"], job["stage"])
    shown = [f"Stage: {label}"]
    since = _parse(job.get("stage_changed_at"))
    if since:
        shown[0] += f" (since {since.strftime('%b')} {since.day})"
    trusted = [f"Stage: {label}"]
    q = job.get("latest_quote")
    # A quote is a fact only once it has gone out: the job has moved on to Quoted or later.
    sent = job.get("stage") in STAGES and STAGES.index(job["stage"]) >= STAGES.index("quoted")
    if q and q.get("total") and sent:
        line = f"Latest quote: ${q['total']} total" + (f", lead time {q['lead_time']}" if q.get("lead_time") else "")
        shown.append(line)
        trusted.append(line)
    if note_is_current(job):
        line = f"Owner's note on where it stands: {job['note'].strip()}"
        shown.append(line)
        trusted.append(line)
    return "\n".join(shown), "\n".join(trusted)
