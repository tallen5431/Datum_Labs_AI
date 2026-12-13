"""The AI side: triage an email and draft a reply, using the local Ollama model."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

from ollama_client import OllamaClient, parse_json_reply

PRIORITIES = ("urgent", "high", "normal", "low")
CATEGORIES = ("client", "quote/sales", "project", "billing", "vendor", "cold outreach",
              "scheduling", "admin", "newsletter", "spam", "other")

# Bump when the prompts change: open emails summarized by an older version are
# summarized again in the background so they pick up the improvement.
PROMPT_VERSION = 2

TRIAGE_PROMPT = """You sort email for the owner of Datum Labs, a small business.
{context}
The newest message is at the top; quoted older messages below it are only context.
Reply with ONLY a JSON object with these keys:
  "summary": 1-2 plain sentences: who wants what from us, and by when. Say so if they are
      chasing an earlier request or have been waiting.
  "priority": one of {priorities}.
      urgent = money owed to us, a customer blocked, or a deadline within 48 hours.
      high = a customer or prospective customer asking for a quote, an order or an update,
             or chasing an earlier request. Customers waiting on us are never "normal".
      normal = other genuine correspondence.
      low = cold outreach (someone selling us a service we did not ask for), newsletters,
            marketing and automated notices.
  "category": one of {categories}. "cold outreach" = an unsolicited sales pitch to us.
  "needs_reply": true only if a customer, prospective customer, supplier we use or partner
      expects an answer. Cold outreach, newsletters and automated mail: false.
  "action_items": short tasks for us naming the person, e.g. "Send Wanda a quote for 4 center
      caps". If they are waiting on us, include giving them an update. Empty list if none.
  "due_date": a YYYY-MM-DD date if the email names a deadline, else null.
  "reply_options": if needs_reply, 3 different replies the owner might realistically send to
      THIS email, each under 8 words, written as an instruction. Fit them to the situation:
      a customer waiting on us gets options like giving a status update, a date, or asking for
      what we still need, never declining. Else an empty list.
Use only facts from the email."""

DRAFT_PROMPT = """You write email replies as the owner of Datum Labs.
{context}
You are replying TO the sender of the email below. Datum Labs is "we"; the sender is the
other party. Never describe the sender's company or product as ours, or ours as theirs.
Follow the owner's instructions for what to say. Be concise, warm and professional.
Never invent facts: do not state prices, dates, progress on work, or commitments that are
not in the email or the instructions. Put a short [placeholder] instead, e.g. [ready date].
Return only the body: start with a greeting using their first name and end with your last
sentence. No subject line, no sign-off, no name; the signature is added automatically."""


def _context(business_context: str) -> str:
    return f"About the business: {business_context}\n" if business_context else ""


def _email_text(e: Dict[str, Any]) -> str:
    return (f"From: {e.get('sender_name')} <{e.get('sender_email')}>\n"
            f"Date: {e.get('received_at')}\nSubject: {e.get('subject')}\n\n"
            f"{(e.get('body') or '')[:8000]}")


Recorder = Optional[Callable[..., Any]]


def triage(client: OllamaClient, email_row: Dict[str, Any], business_context: str = "",
           record: Recorder = None, kind: str = "triage") -> Dict[str, Any]:
    system = TRIAGE_PROMPT.format(context=_context(business_context),
                                  priorities=", ".join(PRIORITIES),
                                  categories=", ".join(CATEGORIES))
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": _email_text(email_row)}]
    stats: Dict[str, Any] = {}
    start = time.monotonic()
    raw = ""
    try:
        raw = client.chat(messages, json_mode=True, stats=stats)
        result = normalize_triage(parse_json_reply(raw))
    except Exception as exc:
        if record:
            record(kind=kind, email=email_row, stats=stats, raw=raw, error=str(exc),
                   seconds=time.monotonic() - start, flags=["model call or JSON failed"])
        raise
    if record:
        record(kind=kind, email=email_row, stats=stats, raw=raw, parsed=result,
               seconds=time.monotonic() - start, flags=triage_flags(raw, result))
    return result


def triage_flags(raw: str, result: Dict[str, Any]) -> List[str]:
    """Signs the model did not follow the instructions. Empty list = looked fine."""
    flags = []
    try:
        data = parse_json_reply(raw)
    except Exception:
        return ["output was not valid JSON"]
    if str(data.get("priority", "")).lower().strip() not in PRIORITIES:
        flags.append(f"invalid priority {data.get('priority')!r}, used 'normal'")
    if str(data.get("category", "")).lower().strip() not in CATEGORIES:
        flags.append(f"invalid category {data.get('category')!r}, used 'other'")
    if not isinstance(data.get("needs_reply"), bool):
        flags.append(f"needs_reply was {data.get('needs_reply')!r}, not true/false")
    if not result["summary"]:
        flags.append("empty summary")
    elif len(result["summary"]) > 400:
        flags.append(f"summary too long ({len(result['summary'])} chars)")
    opts = data.get("reply_options") or []
    if result["needs_reply"] and (not isinstance(opts, list) or len(opts) != 3):
        flags.append(f"expected 3 reply ideas, got {len(opts) if isinstance(opts, list) else opts!r}")
    if any(len(str(o)) > 60 for o in (opts if isinstance(opts, list) else [])):
        flags.append("a reply idea was over 60 chars")
    due = data.get("due_date")
    if due not in (None, "", "null") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(due)):
        flags.append(f"due_date not YYYY-MM-DD: {due!r}")
    missing = [k for k in ("summary", "priority", "category", "needs_reply", "action_items") if k not in data]
    if missing:
        flags.append("missing keys: " + ", ".join(missing))
    return flags


def normalize_triage(data: Dict[str, Any]) -> Dict[str, Any]:
    priority = str(data.get("priority") or "normal").lower().strip()
    if priority not in PRIORITIES:
        priority = "normal"
    category = str(data.get("category") or "other").lower().strip()
    if category not in CATEGORIES:
        category = "other"
    items = data.get("action_items") or []
    if isinstance(items, str):
        items = [items]
    items = [str(i).strip() for i in items if str(i).strip()][:10]
    needs = data.get("needs_reply")
    if isinstance(needs, str):
        needs = needs.strip().lower() in ("true", "yes", "1")
    due = data.get("due_date")
    due = str(due).strip() if due and str(due).strip().lower() not in ("null", "none") else None
    options = data.get("reply_options") or []
    if isinstance(options, str):
        options = [options]
    options = [str(o).strip().rstrip(".")[:60] for o in options if str(o).strip()][:3] if needs else []
    return {"summary": str(data.get("summary") or "").strip(), "priority": priority,
            "category": category, "needs_reply": bool(needs), "action_items": items,
            "due_date": due, "reply_options": options, "version": PROMPT_VERSION}


def draft_reply(client: OllamaClient, email_row: Dict[str, Any], instructions: str = "",
                business_context: str = "", signature: str = "", record: Recorder = None) -> str:
    system = DRAFT_PROMPT.format(
        context=_context(business_context),
        signature_note="\nDo not add a signature; it is added automatically." if signature else "")
    user = _email_text(email_row)
    if instructions.strip():
        user += f"\n\n---\nOwner's instructions for the reply: {instructions.strip()}"
    stats: Dict[str, Any] = {}
    start = time.monotonic()
    try:
        raw = client.chat([{"role": "system", "content": system},
                           {"role": "user", "content": user}], temperature=0.4, stats=stats)
    except Exception as exc:
        if record:
            record(kind="draft", email=email_row, stats=stats, instructions=instructions,
                   error=str(exc), seconds=time.monotonic() - start, flags=["model call failed"])
        raise
    body = clean_draft(raw)
    if signature:
        body = body.rstrip() + "\n\n" + signature.strip()
    if record:
        record(kind="draft", email=email_row, stats=stats, instructions=instructions, raw=raw,
               seconds=time.monotonic() - start, flags=draft_flags(raw, bool(signature)))
    return body


_CHATTER = re.compile(r"(?i)^\s*(here is|here's|sure|certainly|below is)\b[^\n]*\n+")
_SIGNOFF = re.compile(r"(?i)^\s*(best( regards| wishes)?|kind regards|warm regards|regards|sincerely|"
                      r"thanks( again)?|thank you|many thanks|cheers|all the best)\s*[,.!]?\s*$")


def clean_draft(text: str) -> str:
    """Drop a leading 'Here is a draft:' line and the model's own sign-off and name,
    so every draft ends the same way: with the configured signature."""
    t = _CHATTER.sub("", text.strip(), count=1).strip()
    lines = t.splitlines()
    for i in range(len(lines) - 1, max(len(lines) - 6, -1), -1):
        if _SIGNOFF.match(lines[i]):
            lines = lines[:i]
            break
    else:  # no sign-off phrase: still drop a bare trailing placeholder like [Your Name]
        while lines and re.fullmatch(r"\s*\[[^\]]*name[^\]]*\]\s*", lines[-1], re.I):
            lines.pop()
    return "\n".join(lines).strip()


def draft_flags(text: str, has_signature: bool) -> List[str]:
    flags = []
    t = text.strip()
    if not t:
        return ["empty draft"]
    if re.match(r"(?i)(here is|here's|sure|certainly|below is)\b", t):
        flags.append("starts with chatter (\"Here is…\") instead of the reply")
    if re.search(r"(?im)^subject:", t):
        flags.append("included a Subject line")
    tail = t.splitlines()[-5:]
    if any(_SIGNOFF.match(l) for l in tail) or any(re.search(r"\[[^\]]*name[^\]]*\]", l, re.I) for l in tail):
        flags.append("added its own sign-off or name (removed automatically)")
    words = len(t.split())
    if words > 250:
        flags.append(f"long draft ({words} words)")
    if "[" in t and "]" in t:
        flags.append("info: contains [placeholders] to fill in")
    return flags


# Used when the model gave no ideas (or for emails summarized before this existed).
DEFAULT_REPLY_OPTIONS = ["Yes, confirm and give next steps",
                         "Ask for the details we need",
                         "Politely decline"]
