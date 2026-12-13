"""The AI side: triage an email and draft a reply, using the local Ollama model."""

from __future__ import annotations

from typing import Any, Dict

from ollama_client import OllamaClient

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


def triage(client: OllamaClient, email_row: Dict[str, Any], business_context: str = "") -> Dict[str, Any]:
    system = TRIAGE_PROMPT.format(context=_context(business_context),
                                  priorities=", ".join(PRIORITIES),
                                  categories=", ".join(CATEGORIES))
    data = client.chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": _email_text(email_row)}])
    return normalize_triage(data)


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
                business_context: str = "", signature: str = "") -> str:
    system = DRAFT_PROMPT.format(
        context=_context(business_context),
        signature_note="\nDo not add a signature; it is added automatically." if signature else "")
    user = _email_text(email_row)
    if instructions.strip():
        user += f"\n\n---\nOwner's instructions for the reply: {instructions.strip()}"
    body = client.chat([{"role": "system", "content": system},
                        {"role": "user", "content": user}], temperature=0.4)
    if signature:
        body = body.rstrip() + "\n\n" + signature.strip()
    return body


# Used when the model gave no ideas (or for emails summarized before this existed).
DEFAULT_REPLY_OPTIONS = ["Yes, confirm and give next steps",
                         "Ask for the details we need",
                         "Politely decline"]
