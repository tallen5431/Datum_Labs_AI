"""The AI side: triage an email and draft a reply, using the local Ollama model."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

from ollama_client import OllamaClient, parse_json_reply

PRIORITIES = ("urgent", "high", "normal", "low")
CATEGORIES = ("client", "quote/sales", "project", "billing", "vendor", "scheduling",
              "admin", "newsletter", "spam", "other")

TRIAGE_PROMPT = """You are the email assistant for Datum Labs (a small business).
{context}
Read the email and reply with ONLY a JSON object with these keys:
  "summary":      1-3 plain sentences: who wants what, and by when.
  "priority":     one of {priorities}. urgent = money, a client blocked, or a deadline within 48h.
                  low = newsletters, marketing, automated notices.
  "category":     one of {categories}.
  "needs_reply":  true if a person expects an answer from us, else false.
  "action_items": list of short imperative tasks for us (empty list if none).
  "due_date":     a YYYY-MM-DD date if the email names a deadline, else null.
  "reply_options": if needs_reply, exactly 3 different directions a reply could take, each
                  under 7 words, written as an instruction (e.g. "Yes, send quote by Wednesday",
                  "Ask which model they need", "Politely decline this one"). Else an empty list.
Do not invent facts that are not in the email."""

DRAFT_PROMPT = """You write email replies on behalf of the owner of Datum Labs.
{context}
Write a reply to the email below. Be concise, professional and friendly.
Do not promise prices, dates or commitments that are not in the email or the owner's
instructions; leave a clear [placeholder] instead. Return only the reply body —
no subject line, no "Here is a draft".{signature_note}"""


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
            "due_date": due, "reply_options": options}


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
    body = raw
    if signature:
        body = body.rstrip() + "\n\n" + signature.strip()
    if record:
        record(kind="draft", email=email_row, stats=stats, instructions=instructions, raw=raw,
               seconds=time.monotonic() - start, flags=draft_flags(raw, bool(signature)))
    return body


def draft_flags(text: str, has_signature: bool) -> List[str]:
    flags = []
    t = text.strip()
    if not t:
        return ["empty draft"]
    if re.match(r"(?i)(here is|here's|sure|certainly|below is)\b", t):
        flags.append("starts with chatter (\"Here is…\") instead of the reply")
    if re.search(r"(?im)^subject:", t):
        flags.append("included a Subject line")
    if has_signature and re.search(r"(?im)^(best|kind|warm)?\s*regards,?$|^sincerely,?$|^thanks,?$", t.splitlines()[-1] if t.splitlines() else ""):
        flags.append("added its own sign-off (signature is added automatically)")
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
