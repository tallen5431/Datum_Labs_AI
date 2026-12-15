"""The AI side: triage an email and draft a reply, using the local Ollama model."""

from __future__ import annotations

import datetime as dt
import re
import time
from typing import Any, Callable, Dict, List, Optional

from jobs import STAGES
from ollama_client import OllamaClient, parse_json_reply

PRIORITIES = ("urgent", "high", "normal", "low")
CATEGORIES = ("client", "quote/sales", "project", "billing", "vendor", "cold outreach",
              "scheduling", "admin", "newsletter", "spam", "other")

# Bump when the prompts change: open emails summarized by an older version are
# summarized again in the background so they pick up the improvement.
PROMPT_VERSION = 7

TRIAGE_PROMPT = """You sort email for the owner of Datum Labs, a small business.
{context}
The newest message is at the top; quoted older messages below it are only context.
Reply with ONLY a JSON object with these keys:
  "summary": 1-2 plain sentences: who wants what from us, and by when. Say so if they are
      chasing an earlier request or have been waiting. Refer to people by name or "they";
      never guess he or she.
  "priority": one of {priorities}.
      urgent = money owed to us, a customer blocked, or a deadline within 48 hours.
      high = a customer or prospective customer asking for a quote, an order or an update,
             or chasing an earlier request. Customers waiting on us are never "normal".
      normal = other genuine correspondence.
      low = cold outreach (someone selling us a service we did not ask for), newsletters,
            marketing and automated notices.
  "category": one of {categories}. "cold outreach" = an unsolicited sales pitch to us.
      Signs of cold outreach: they offer their own services or products; they mention
      unsubscribing or call it a "commercial follow-up"; a vendor following up on their own
      earlier pitch. A subject starting with Re: or 回复 does not mean we wrote to them: use
      the History line, which says whether we have ever emailed this sender.
  "needs_reply": true only if a customer, prospective customer, supplier we use or partner
      expects an answer. Cold outreach, newsletters and automated mail: false.
  "action_items": short tasks for us naming the person, e.g. "Send Wanda a quote for 4 center
      caps". If they are waiting on us, include giving them an update. Empty list if none.
  "due_date": a YYYY-MM-DD date only if the sender gives us a deadline, else null.
      How fast a vendor says they work is not a deadline.
  "specs": the concrete details of the work, copied exactly from the email: measurements,
      quantities, part or model numbers, materials, colors. Short items, e.g. "4 pieces",
      "23.8 mm inside width", "Helo HE844L160". Empty list if none.
  "reply_options": if needs_reply, 3 different replies the owner might realistically send to
      THIS email, each under 8 words, written as an instruction to our own assistant, from
      our side, e.g. "Ask for the insertion depth", never as the customer ("Please send your
      quote"). Never put a date or price in them. Fit them to the situation:
      a customer waiting on us gets options like giving a status update, a date, or asking for
      what we still need, never declining. Else an empty list.
Use only facts from the email."""

DRAFT_PROMPT = """You write email replies as the owner of Datum Labs.
{context}
You are replying TO the sender of the email below. Datum Labs is "we"; the sender is the
other party. Never describe the sender's company or product as ours, or ours as theirs.
Follow the owner's instructions for what to say. Be concise, warm and professional.
Never invent facts. Unless the owner's instructions give them, do not write:
- prices, costs or amounts: write [price]
- lead times, dates or how long anything takes: write [timeline]
- that anything is attached or enclosed (nothing is attached)
- that work has started, been checked, or made progress: write [status]
- requirements of ours, e.g. that we need a sample, drawing or deposit
Put a short [placeholder] like these wherever a fact is needed.
Return only the body: start with a greeting using their first name and end with your last
sentence. No subject line, no sign-off, no name; the signature is added automatically."""


def _context(business_context: str) -> str:
    return f"About the business: {business_context}\n" if business_context else ""


def _email_text(e: Dict[str, Any]) -> str:
    history = ""
    if e.get("known_contact") is not None:
        history = ("History: we have emailed this sender before.\n" if e["known_contact"]
                   else "History: we have never emailed this sender.\n")
    files = ""
    if e.get("attachments"):
        names = ", ".join(a.get("name", "") for a in e["attachments"][:8])
        files = f"Attachments ({len(e['attachments'])}): {names}\n"
    return (f"From: {e.get('sender_name')} <{e.get('sender_email')}>\n"
            f"Date: {e.get('received_at')}\nSubject: {e.get('subject')}\n{history}{files}\n"
            f"{(e.get('body') or '')[:8000]}")


_OPT_OUT = re.compile(r"(?i)unsubscribe|opt[ -]?out|commercial (follow[ -]?up|message|email)|"
                      r"to stop receiving|remove you from (our|this) list")


_TOKEN = re.compile(r"\d+(?:[.,]\d+)?|[a-z]+|[^\sa-z\d]")
_SPEC_STOP = {"the", "and", "with", "for", "per", "each", "one", "of", "a", "an", "in", "on", "x", "by",
              "approx", "approximately", "about", "around", "inch", "inches", "mm", "cm",
              # descriptive words the model adds around a real value ("chrome finish")
              "finish", "material", "color", "colour", "size", "type", "part", "parts", "piece", "pieces",
              "quantity", "qty", "width", "wide", "depth", "deep", "height", "high", "length", "long",
              "thick", "thickness", "diameter", "opening", "hole", "number", "model"}


_COUNT_WORDS = {"piece", "pieces", "pcs", "pc", "unit", "units", "qty", "quantity", "part", "parts",
                "item", "items", "copy", "copies", "x"}


def _tokens(text: str) -> List[str]:
    t = re.sub(r"(?<=\d),(?=\d{1,2}\b)", ".", text.lower())   # 23,8 mm -> 23.8 mm
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)                  # 1,000 -> 1000
    return _TOKEN.findall(t)


def _num(tok: str) -> Optional[float]:
    try:
        return float(tok)
    except ValueError:
        return None


def _same_number(spec_tok: str, text_tok: str) -> bool:
    a, b = _num(spec_tok), _num(text_tok)
    if a is None or b is None:
        return False
    # Equal in value (0.50 = 0.5), or a rounded decimal standing for a longer one (23.8 ~ 23.8125).
    return a == b or ("." in spec_tok and text_tok.startswith(spec_tok.rstrip("0").rstrip(".")))


def grounded_specs(specs: List[str], e: Dict[str, Any]) -> List[str]:
    """Keep only specs the email really states. Each number must appear in the email with
    the same word next to it ("4 brackets" is not "12 brackets", "12 mm" is not "4 mm"), and
    a spec without numbers must use only words from the email ("PLA", not "red PETG")."""
    text = _tokens((e.get("subject") or "") + " " + (e.get("body") or ""))
    words = set(t for t in text if t.isalpha())

    def number_ok(spec_toks: List[str], i: int) -> bool:
        nxt = next((t for t in spec_toks[i + 1:i + 2] if t.isalpha() and t not in ("x", "by")), None)
        if nxt in _COUNT_WORDS:
            nxt = None   # "4 pieces" for "4 center caps": the count is what matters
        for j, t in enumerate(text):
            if not _same_number(spec_toks[i], t):
                continue
            if nxt is None or nxt in text[j + 1:j + 4]:
                return True
        return False

    keep = []
    for spec in specs:
        toks = _tokens(spec)
        nums = [i for i, t in enumerate(toks) if _num(t) is not None]
        distinctive = [t for t in toks if t.isalpha() and len(t) >= 3 and t not in _SPEC_STOP]
        if nums:
            if all(number_ok(toks, i) for i in nums):
                keep.append(spec)
        elif distinctive and all(w in words for w in distinctive):
            keep.append(spec)
    return keep


def apply_rules(result: Dict[str, Any], e: Dict[str, Any]) -> Dict[str, Any]:
    """Hard rules the model can't overrule. Opt-out wording from someone we have never
    written to is a sales pitch, however it is phrased."""
    if e.get("known_contact") is False and _OPT_OUT.search(e.get("body") or ""):
        result = {**result, "category": "cold outreach", "priority": "low",
                  "needs_reply": False, "reply_options": [], "action_items": [],
                  "rule": "opt-out wording from a sender we have never emailed"}
    return result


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
        model_result = normalize_triage(parse_json_reply(raw))
        model_result["specs"] = grounded_specs(model_result.get("specs") or [], email_row)
        result = apply_rules(model_result, email_row)
    except Exception as exc:
        if record:
            record(kind=kind, email=email_row, stats=stats, raw=raw, error=str(exc),
                   seconds=time.monotonic() - start, flags=["model call or JSON failed"])
        raise
    if record:
        flags = triage_flags(raw, model_result)
        if result.get("rule") and (model_result.get("needs_reply") or model_result.get("priority") != "low"
                                   or model_result.get("category") != "cold outreach"):
            flags.append(f"overruled the model: {result['rule']} → cold outreach")
        record(kind=kind, email=email_row, stats=stats, raw=raw, parsed=result,
               seconds=time.monotonic() - start, flags=flags)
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


def _as_list(value) -> list:
    """Models sometimes send a list as one string: "Do A, Do B, Ask C". Split it up.
    Splits on newlines, semicolons, and commas followed by a capital letter, so
    "4 caps, possibly more" stays whole."""
    if not value or isinstance(value, bool):
        return []
    if isinstance(value, dict):
        value = list(value.values())
    elif not isinstance(value, (list, tuple)):
        value = [value]   # a lone string, number or true: never crash on odd model output
    out = []
    for v in value:
        out += [p for p in re.split(r"\s*(?:\n|;|,\s*(?=[A-Z]))\s*", str(v).strip()) if p.strip()]
    return out


def normalize_triage(data: Dict[str, Any]) -> Dict[str, Any]:
    priority = str(data.get("priority") or "normal").lower().strip()
    if priority not in PRIORITIES:
        priority = "normal"
    category = str(data.get("category") or "other").lower().strip()
    if category not in CATEGORIES:
        category = "other"
    items = _as_list(data.get("action_items"))
    items = [str(i).strip() for i in items if str(i).strip()][:10]
    needs = data.get("needs_reply")
    if isinstance(needs, str):
        needs = needs.strip().lower() in ("true", "yes", "1")
    due = data.get("due_date")
    due = str(due).strip() if due and str(due).strip().lower() not in ("null", "none") else None
    options = _as_list(data.get("reply_options"))
    options = [str(o).strip().rstrip(".")[:60] for o in options if str(o).strip()] if needs else []
    # Ideas must come from our side and carry no commitments the owner hasn't made.
    options = [o for o in options if not re.search(
        r"(?i)\b(please send|send (me|us) your|your quote|by (mon|tues|wednes|thurs|fri|satur|sun)day|"
        r"by (tomorrow|next week|the end of))|\$\s?\d", o)][:3]
    specs = [str(x).strip()[:120] for x in _as_list(data.get("specs")) if str(x).strip()][:12]
    if due:
        try:
            due = dt.date.fromisoformat(due[:10]).isoformat()
        except ValueError:
            due = None   # "12/20/2026" or "Friday" would sort wrongly as text; the log flags it
    if category in ("cold outreach", "newsletter", "spam"):
        # The prompt defines these as low priority. A pitch that says "URGENT, reply today"
        # must not reach your phone as urgent, need a reply, or set our deadline.
        due, priority, needs, options = None, "low", False, []
    return {"summary": str(data.get("summary") or "").strip(), "priority": priority,
            "category": category, "needs_reply": bool(needs), "action_items": items,
            "due_date": due, "reply_options": options, "specs": specs, "version": PROMPT_VERSION}


def draft_reply(client: OllamaClient, email_row: Dict[str, Any], instructions: str = "",
                business_context: str = "", signature: str = "", record: Recorder = None,
                job_facts: Any = "", job_stage: Optional[str] = None) -> str:
    """job_facts: (text for the model, text the fact guard may trust), or one string for both."""
    if isinstance(job_facts, (tuple, list)):
        job_facts, trusted_facts = job_facts
    else:
        trusted_facts = job_facts
    system = DRAFT_PROMPT.format(
        context=_context(business_context),
        signature_note="\nDo not add a signature; it is added automatically." if signature else "")
    user = _email_text(email_row)
    if job_facts.strip():
        user += ("\n\n---\nTrue facts about this job, set by the owner. Use them for any status or "
                 f"progress; do not add others:\n{job_facts.strip()}")
    if instructions.strip():
        user += f"\n\n---\nOwner's instructions for the reply: {instructions.strip()}"
    known = instructions + "\n" + trusted_facts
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
    body = clean_draft(raw, signature)
    body, fixes = guard_facts(body, _email_text(email_row), known)
    if signature:
        body = body.rstrip() + "\n\n" + signature.strip()
    if record:
        record(kind="draft", email=email_row, stats=stats,
               instructions=instructions + (f"\n[job facts]\n{job_facts}" if job_facts.strip() else ""),
               raw=raw, seconds=time.monotonic() - start,
               flags=draft_flags(raw,
                                 owner_text=known, job_stage=job_stage) + fixes)
    return body



_CHATTER = re.compile(r"(?i)^\s*(here is|here's|sure|certainly|below is)\b[^\n]*\n+")
_SIGNOFF = re.compile(r"(?i)^\s*(best( regards| wishes)?|kind regards|warm regards|regards|sincerely|"
                      r"thanks( again)?|thank you|many thanks|cheers|all the best)\s*[,.!]?\s*$")


def clean_draft(text: str, signature: str = "") -> str:
    """Drop a leading 'Here is a draft:' line and the model's own sign-off and name,
    so every draft ends the same way: with the configured signature."""
    t = _CHATTER.sub("", text.strip(), count=1).strip()
    lines = t.splitlines()
    # A bare name or company line at the end ("Datum Labs", "TJ Allen"), with or without
    # a sign-off phrase before it.
    names = {l.strip().lower() for l in signature.splitlines() if l.strip()}
    def is_name_line(line: str) -> bool:
        l = line.strip().lower()
        return bool(l) and len(l.split()) <= 5 and not l.endswith((".", "?", "!")) and (
            l in names or "datum lab" in l)
    while lines and (not lines[-1].strip() or is_name_line(lines[-1])):
        lines.pop()
    for i in range(len(lines) - 1, max(len(lines) - 6, -1), -1):
        if _SIGNOFF.match(lines[i]):
            lines = lines[:i]
            break
    else:  # no sign-off phrase: still drop a bare trailing placeholder like [Your Name]
        while lines and re.fullmatch(r"\s*\[[^\]]*name[^\]]*\]\s*", lines[-1], re.I):
            lines.pop()
    return "\n".join(lines).strip()


_NUM_WORD = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|a few|a couple of|several|a|an)"
_DURATION = re.compile(rf"(?i)\b{_NUM_WORD}(?:\s*(?:-|–|to)\s*{_NUM_WORD})?\s+(?:business\s+|working\s+)?"
                       r"(?:days?|weeks?|months?|hours?)\b")
_MONEY = re.compile(r"(?i)(?:US\s?)?\$\s?\d+(?:,\d{3})*(?:\.\d+)?(?:[kK]\b)?|\b\d+(?:,\d{3})*(?:\.\d+)?\s?(?:USD|dollars)\b")


_DAYS = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_REL = r"(?:tomorrow|next (?:week|month)|this (?:week|weekend|month)|(?:the )?end of (?:the )?(?:day|week|month))"
_WHEN = re.compile(rf"(?i)\b(?:(?:by|on|until|before|next|this)\s+{_DAYS}"
                   rf"|(?:(?:by|on|until|before)\s+)?(?:{_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b|the\s+\d{{1,2}}(?:st|nd|rd|th))"
                   rf"|(?:(?:by|on|until|before)\s+)?\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?"
                   rf"|(?:by|until|before)\s+(?:today|tonight|{_REL})|{_REL})\b")
_WHEN_PREFIX = re.compile(r"(?i)^(?:by|on|until|before|next|this)\s+")
_NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
            "eight": "8", "nine": "9", "ten": "10", "a": "1", "an": "1"}


def _norm_span(text: str) -> str:
    """'Two to three weeks' -> '2-3 week': number words to digits, ranges with '-', no plurals."""
    t = text.lower().replace("–", "-")
    t = re.sub(r"\b(" + "|".join(_NUMBERS) + r")\b", lambda m: _NUMBERS[m.group(1)], t)
    t = re.sub(r"\s*(?:-|\bto\b)\s*", "-", t)
    t = re.sub(r"\b(day|week|month|hour)s\b", r"\1", t)
    return re.sub(r"\s+", " ", t)


def _value(text: str):
    """'1,250.00' -> Decimal('1250'); '2.5k' -> Decimal('2500'); junk -> None."""
    from decimal import Decimal, InvalidOperation
    t = text.lower().replace(",", "").strip(".")
    mult = 1
    if t.endswith("k"):
        t, mult = t[:-1], 1000
    try:
        return (Decimal(t) * mult).normalize()
    except InvalidOperation:
        return None


def guard_facts(draft: str, source: str, instructions: str = "") -> tuple:
    """Replace prices and timescales the model made up with [price] / [timeline].

    A figure is kept only if it appears in the email or in the owner's instructions.
    Returns (text, flags)."""
    known_words = (source + " " + (instructions or "")).lower()
    # Prices the draft may use, compared by value ($154 matches "154.00"; $15 does not):
    # every number the owner wrote, but from the email only amounts written as money or
    # next to a money word. A quantity ("4 caps"), a size, or the time in the Date header
    # never vouches for a price.
    known_values = set()

    def add(n: str) -> None:
        v = _value(n)
        if v is not None:
            known_values.add(v)

    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", (instructions or "")):
        add(n)
    email_text = re.sub(r"(?im)^(from|date|history|attachments( \(\d+\))?):.*$", " ", source)
    for m in _MONEY.finditer(email_text):
        add(re.sub(r"(?i)[^\d.,k]", "", m.group(0)))
    for m in re.finditer(r"(?i)\b(?:price|cost|costs|budget|total|pay|paid|fee|charge|rate|quote[ds]?|spend)"
                         r"\W+(?:\w+\W+){0,3}?\$?(\d[\d,]*(?:\.\d+)?)", email_text):
        add(m.group(1))
    for m in re.finditer(r"(?i)(\d[\d,]*(?:\.\d+)?)\s*(?:usd|dollars|bucks|each|per (?:piece|part|unit))\b", email_text):
        add(m.group(1))
    flags: List[str] = []

    def money(m):
        v = _value(re.sub(r"(?i)[^\d.,k]", "", m.group(0)))
        if v is not None and v in known_values:
            return m.group(0)
        flags.append(f"made-up price {m.group(0).strip()!r} replaced with [price]")
        return "[price]"

    norm_known = _norm_span(known_words)

    def duration(m):
        phrase = _norm_span(m.group(0))
        if re.search(r"(?<![\w.-])" + re.escape(phrase) + r"(?![\w])", norm_known):
            return m.group(0)
        flags.append(f"made-up timescale {m.group(0)!r} replaced with [timeline]")
        return "[timeline]"

    def when(m):
        core = _WHEN_PREFIX.sub("", m.group(0).lower()).strip()
        if re.search(r"(?<![a-z])" + re.escape(core) + r"(?![a-z])", known_words):
            return m.group(0)
        flags.append(f"made-up date {m.group(0)!r} replaced with [date]")
        return "[date]"

    text = _MONEY.sub(money, draft)
    text = _DURATION.sub(duration, text)
    text = _WHEN.sub(when, text)
    return text, flags


# Progress a draft may claim, and the job stage that makes the claim true.
_CLAIMS = [
    (re.compile(r"(?i)\b(has|have|was|were|been|it's|it is|they're|they are) (now )?(shipped|sent out|on (its|their) way)\b"
                r"|\b(we|I)(?:'ve| have) (shipped|sent (it|them) out|mailed)\b"), "shipped"),
    (re.compile(r"(?i)\b(is|are|has been|have been|it's|they're) (now )?(printed|printing|being printed)\b"
                r"|\b(we|I)(?:'ve| have|'re| are|'m| am) (now )?(printed|printing)\b|\bfinished printing\b"), "printing"),
    (re.compile(r"(?i)\bthe (3d |cad )?(model|design) (is|has been) (done|finished|complete|ready)\b"
                r"|\b(we|I)(?:'ve| have|'re| are|'m| am) (now )?(modeled|modelled|modeling|modelling|designing|designed)\b"
                r"|\bfinished (the )?(model|design)"), "modeling"),
    (re.compile(r"(?i)\b(I've|I have|we've|we have) (checked|started|begun|finished|completed|been working)|"
                r"\bmoving forward with\b|\bmade (good |some )?progress\b|\bbeen working on\b|\bwe(?:'ve| have)? reviewed\b"),
     "modeling"),
]


def draft_flags(text: str, owner_text: str = "",
                job_stage: Optional[str] = None) -> List[str]:
    flags = []
    t = text.strip()
    if not t:
        return ["empty draft"]
    if re.match(r"(?i)(here is|here's|sure|certainly|below is)\b", t):
        flags.append("starts with chatter (\"Here is…\") instead of the reply")
    if re.search(r"(?im)^subject:", t):
        flags.append("included a Subject line")
    tail = t.splitlines()[-5:]
    if any(_SIGNOFF.match(l) for l in tail) or (tail and len(tail[-1].split()) <= 4 and not tail[-1].strip().endswith((".", "?", "!", ":"))) or any(re.search(r"\[[^\]]*name[^\]]*\]", l, re.I) for l in tail):
        flags.append("added its own sign-off or name (removed automatically)")
    words = len(t.split())
    if words > 250:
        flags.append(f"long draft ({words} words)")
    # Drafts never carry attachments, so only the owner's own words can make this true.
    if (re.search(r"(?i)\b(I've|I have|we've|we have|I've also|we've also) attached\b|\bfind (it |them |the \w+ )?(attached|enclosed)\b|\battached (is|are|you'll find)\b|\b(see|as) (the )?attached\b|"
                  r"\b(I'm|I am|we're|we are) attaching\b|\benclosed (is|are)\b", t)
            and not re.search(r"(?i)attach|enclos", owner_text)):
        flags.append("says something is attached, but nothing is")
    from_stage = STAGES.index(job_stage) if job_stage in STAGES else -1
    for pattern, needs in _CLAIMS:
        if pattern.search(t) and from_stage < STAGES.index(needs) and not pattern.search(owner_text):
            flags.append("claims work or progress the model can't know about"
                         + (f" (the job is only at “{job_stage}”)" if job_stage else ""))
            break
    if "[" in t and "]" in t:
        flags.append("info: contains [placeholders] to fill in")
    return flags


# Used when the model gave no ideas (or for emails summarized before this existed).
DEFAULT_REPLY_OPTIONS = ["Yes, confirm and give next steps",
                         "Ask for the details we need",
                         "Politely decline"]
