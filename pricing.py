"""Quote calculator: turn a price list and a few numbers about a part into a price.

The owner keeps one price list (material per gram, printer time, their own time, setup,
minimum order, usual shipping, markup, rounding, usual lead time). For each job they enter
the quantity, grams and print hours per part, design hours and any extras; this works out a
consistent total and the lines a customer sees. Money is Decimal, never float.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

PRICE_KEY = "price_list"

# (key, label, hint). All money in dollars.
RATE_FIELDS = [
    ("material_per_g", "Material, per gram", "Filament or resin, e.g. 0.05"),
    ("print_per_hour", "Printer time, per hour", "Machine time: power, wear, failed prints"),
    ("labor_per_hour", "Your time, per hour", "Modeling, design, finishing"),
    ("setup_fee", "Setup fee, per order", "Slicing, bed prep, packing. 0 if none"),
    ("minimum", "Minimum order, before shipping", "0 if none"),
    ("shipping", "Usual shipping", "Filled in when a quote leaves shipping blank"),
    ("markup_pct", "Markup, %", "Added to material, printer time, your time and setup"),
    ("round_to", "Round the total up to the nearest", "e.g. 1 for whole dollars, 5, or 0 for cents"),
]
RATE_KEYS = [k for k, _, _ in RATE_FIELDS]
DEFAULT_LEAD_TIME = ""

# What the owner types in for one quote.
QUOTE_FIELDS = ("qty", "grams", "print_hours", "design_hours", "extras", "shipping", "lead_time", "itemize")

CENT = Decimal("0.01")
_MAX = Decimal("1000000")


def _dec(value: Any) -> Optional[Decimal]:
    """'$1,250.50' -> Decimal('1250.50'); '' -> None. Raises ValueError for junk or negatives."""
    if value is None:
        return None
    s = str(value).strip().replace("$", "").replace(" ", "")
    if s == "":
        return None
    if "," in s:
        if not re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s):
            raise ValueError(f"“{value}”: use a dot for decimals, e.g. 23.8")
        s = s.replace(",", "")
    if not re.fullmatch(r"\d*\.?\d+|\d+\.", s):
        raise ValueError(f"“{value}” is not a number" if not s.startswith(("-", "−")) else f"“{value}” must be zero or more")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"“{value}” is not a number")
    if not d.is_finite() or d < 0:
        raise ValueError(f"“{value}” must be zero or more")
    if d > _MAX:
        raise ValueError(f"“{value}” is too large")
    return d


def money(d: Decimal) -> str:
    """Decimal('1250.5') -> '$1,250.50'; whole amounts lose the cents: '$1,250'."""
    d = d.quantize(CENT, ROUND_HALF_UP)
    if d == d.to_integral_value():
        return f"${int(d):,}"
    return f"${d:,.2f}"


# --- the price list ------------------------------------------------------------
def get_rates(store) -> Dict[str, Any]:
    raw = store.get_kv(PRICE_KEY)
    data = json.loads(raw) if raw else {}
    rates = {k: str(data.get(k, "0")) for k in RATE_KEYS}
    rates["lead_time"] = data.get("lead_time", DEFAULT_LEAD_TIME)
    rates["is_set"] = bool(raw) and any(_dec(rates[k]) for k in ("material_per_g", "print_per_hour", "labor_per_hour"))
    return rates


def parse_rates(form: Dict[str, Any]) -> Tuple[Dict[str, str], List[str]]:
    out, errors = {}, []
    for key, label, _ in RATE_FIELDS:
        try:
            d = _dec(form.get(key))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            continue
        if key == "markup_pct" and d is not None and d > 1000:
            errors.append(f"{label}: more than 1000% looks like a typo")
            continue
        out[key] = str(d if d is not None else Decimal(0))
    out["lead_time"] = (form.get("lead_time") or "").strip()[:80]
    return out, errors


def save_rates(store, rates: Dict[str, str]) -> None:
    store.set_kv(PRICE_KEY, json.dumps(rates))


# --- one quote -------------------------------------------------------------------
_EXTRA = re.compile(r"^\s*(?P<label>.*?)[\s:=\-–]*\$?\s*(?P<amount>\d[\d,]*(?:\.\d+)?)\s*$")
_HONORIFICS = {"mr", "mrs", "ms", "miss", "dr", "prof", "mx", "sir"}


def parse_extras(text: str) -> Tuple[List[Tuple[str, Decimal]], List[str]]:
    """'Brass inserts: 4.50' per line -> [('Brass inserts', Decimal('4.50'))]."""
    items, errors = [], []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if re.search(r"(?:[-−]\$?\s*|−\s*\$?\s*)\d[\d,.]*\s*$", line) and not re.search(r"\s[-–]\s+\$?\d[\d,.]*\s*$", line):
            errors.append(f"Extra “{line.strip()}”: discounts can't go in extras; lower the hours or a rate instead")
            continue
        m = _EXTRA.match(line)
        if not m:
            errors.append(f"Extra “{line.strip()}” needs an amount at the end, e.g. “Brass inserts: 4.50”")
            continue
        label = m.group("label").strip() or "Extra"
        try:
            amount = _dec(m.group("amount"))
        except ValueError as exc:
            errors.append(f"Extra “{line.strip()}”: {exc}")
            continue
        items.append((label[:60], amount))
    return items, errors


def parse_quote(form: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """The owner's inputs, cleaned. Keeps the text as typed so the form can be refilled."""
    q: Dict[str, Any] = {k: (form.get(k) or "").strip() if isinstance(form.get(k), str) else form.get(k)
                         for k in QUOTE_FIELDS}
    q["itemize"] = str(form.get("itemize", "")).lower() in ("1", "on", "true", "yes")
    errors = []
    for key, label in (("qty", "Quantity"), ("grams", "Grams per part"), ("print_hours", "Print hours per part"),
                       ("design_hours", "Design hours"), ("shipping", "Shipping")):
        try:
            _dec(q.get(key))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
    try:
        qty = _dec(q.get("qty"))
        if qty is not None and (qty != qty.to_integral_value() or qty < 1):
            errors.append("Quantity: a whole number, 1 or more")
    except ValueError:
        pass
    errors += parse_extras(q.get("extras") or "")[1]
    q["lead_time"] = (q.get("lead_time") or "")[:80]
    q["extras"] = (q.get("extras") or "")[:1000]
    return q, errors


def calculate(rates: Dict[str, Any], q: Dict[str, Any]) -> Dict[str, Any]:
    """Work out a quote. Returns:
      owner_lines: how the price was built (cost, markup, minimum, rounding)
      lines:       what the customer sees; they always add up to total
      total, subtotal (before shipping), shipping, qty, lead_time, warnings
    Raises ValueError on bad input."""
    r = {k: _dec(rates.get(k)) or Decimal(0) for k in RATE_KEYS}
    qty = _dec(q.get("qty")) or Decimal(1)
    grams = _dec(q.get("grams")) or Decimal(0)
    hours = _dec(q.get("print_hours")) or Decimal(0)
    design_h = _dec(q.get("design_hours")) or Decimal(0)
    ship_in = _dec(q.get("shipping"))
    shipping = r["shipping"] if ship_in is None else ship_in
    extras, errs = parse_extras(q.get("extras") or "")
    if errs:
        raise ValueError(errs[0])
    m = 1 + r["markup_pct"] / 100
    warnings = []

    material = grams * r["material_per_g"] * qty
    printing = hours * r["print_per_hour"] * qty
    design = design_h * r["labor_per_hour"]
    setup = r["setup_fee"]
    owner = [("Material", f"{_n(qty)} × {_n(grams)} g × {money(r['material_per_g'])}", material),
             ("Printer time", f"{_n(qty)} × {_n(hours)} h × {money(r['print_per_hour'])}", printing),
             ("Your time", f"{_n(design_h)} h × {money(r['labor_per_hour'])}", design),
             ("Setup", "", setup)]
    cost = material + printing + design + setup
    marked = {"parts": (material + printing) * m, "design": design * m, "setup": setup * m}
    if r["markup_pct"]:
        owner.append((f"Markup {_n(r['markup_pct'])}%", "", cost * (m - 1)))
    for label, amount in extras:
        owner.append((label, "extra", amount))
    sub = sum(marked.values()) + sum(a for _, a in extras)
    minimum_add = Decimal(0)
    if r["minimum"] and Decimal(0) < sub < r["minimum"]:
        minimum_add = r["minimum"] - sub
        owner.append(("Small-order minimum", f"up to {money(r['minimum'])}", minimum_add))
    sub += minimum_add
    sub_cents = sub.quantize(CENT, ROUND_HALF_UP)
    if r["round_to"] > 0:
        rounded = (sub_cents / r["round_to"]).to_integral_value(ROUND_CEILING) * r["round_to"]
    else:
        rounded = sub_cents
    round_add = rounded - sub
    if rounded != sub_cents:
        owner.append((f"Rounded up to the nearest {money(r['round_to'])}", "", rounded - sub_cents))

    # Customer lines: markup is inside each line. Rounding goes into the parts line (their
    # price is a calculation anyway), so design time stays a clean hourly figure.
    lines: List[List[Any]] = []
    idx = {}
    if marked["design"]:
        idx["design"] = len(lines); lines.append(["Design and modeling", marked["design"]])
    if marked["parts"]:
        idx["parts"] = len(lines); lines.append([f"Parts ({_n(qty)})" if qty != 1 else "Part", marked["parts"]])
    if marked["setup"]:
        idx["setup"] = len(lines); lines.append(["Setup", marked["setup"]])
    for label, amount in extras:
        lines.append([label, amount])
    if minimum_add:
        idx["minimum"] = len(lines); lines.append(["Small-order minimum", minimum_add])
    # Rounding goes on a calculated line (parts, setup, minimum), never on the owner's own
    # extras or the hourly design figure; with none of those it gets a line of its own.
    if round_add:
        target = next((idx[k] for k in ("parts", "setup", "minimum") if k in idx), None)
        if target is None:
            idx["rounding"] = target = len(lines); lines.append(["Handling", Decimal(0)])
        lines[target][1] += round_add
    lines = [[label, amount.quantize(CENT, ROUND_HALF_UP)] for label, amount in lines]
    # Make the lines add up to the total exactly: the cent or two lost to rounding each line
    # goes on the largest line, so no line can be pushed below zero.
    drift = rounded - sum(a for _, a in lines)
    if lines and drift:
        max(lines, key=lambda l: l[1])[1] += drift
    lines = [l for l in lines if l[1] > 0]
    shipping = shipping.quantize(CENT, ROUND_HALF_UP)
    if shipping:
        lines.append(["Shipping", shipping])
    total = rounded + shipping

    if not rounded:
        warnings.append("The price is $0: fill in grams, print hours or design hours, or set your prices.")
    if grams and not r["material_per_g"]:
        warnings.append("Material price per gram is 0 in your price list.")
    if hours and not r["print_per_hour"]:
        warnings.append("Printer time per hour is 0 in your price list.")
    if design_h and not r["labor_per_hour"]:
        warnings.append("Your hourly rate is 0 in your price list.")
    return {
        "owner_lines": [(l, d, a.quantize(CENT, ROUND_HALF_UP)) for l, d, a in owner if a],
        "cost": cost.quantize(CENT, ROUND_HALF_UP),
        "lines": [(l, a) for l, a in lines],
        "subtotal": rounded, "shipping": shipping, "total": total, "qty": qty,
        "lead_time": (q.get("lead_time") or rates.get("lead_time") or "").strip(),
        "warnings": warnings,
    }


def _n(d: Decimal) -> str:
    """Decimal('2.50') -> '2.5', Decimal('4') -> '4'."""
    s = f"{d.normalize():f}"
    return s


def to_json(result: Dict[str, Any]) -> Dict[str, Any]:
    """For the live preview."""
    return {
        "lines": [[l, money(a)] for l, a in result["lines"]],
        "owner_lines": [[l, d, money(a)] for l, d, a in result["owner_lines"]],
        "cost": money(result["cost"]), "total": money(result["total"]),
        "lead_time": result["lead_time"], "warnings": result["warnings"],
    }


def first_name(display: str) -> str:
    """'Smith, John' -> 'John'; 'Dr. Jane Doe' -> 'Jane'; '' -> 'there'."""
    d = (display or "").strip()
    if "," in d:
        d = d.split(",", 1)[1].strip() or d.split(",", 1)[0].strip()
    for tok in d.split():
        t = tok.strip(".,;:'\"()<>~")
        if t and t.lower() not in _HONORIFICS and not "@" in t:
            return t
    return "there"


def quote_email(job: Dict[str, Any], result: Dict[str, Any], itemize: bool, greeting_name: str,
                signature: str = "") -> str:
    """The quote as an email, written from the numbers alone: no AI, so no made-up prices."""
    name = first_name(greeting_name)
    title = (job.get("title") or "your part").strip()
    out = [f"Hi {name},", "", f"Thanks for the details. Here's the quote for {title}:", ""]
    if itemize and len(result["lines"]) > 1:
        out += [f"- {label}: {money(amount)}" for label, amount in result["lines"]]
        out.append(f"Total: {money(result['total'])}")
    else:
        ship = " including shipping" if result["shipping"] else ""
        qty = f" for {_n(result['qty'])} parts" if result["qty"] != 1 else ""
        out.append(f"The total is {money(result['total'])}{qty}{ship}.")
    if result["lead_time"]:
        out += ["", f"Lead time: {result['lead_time']} from your go-ahead."]
    out += ["", "Let me know if you'd like to go ahead, or if anything should change."]
    if signature.strip():
        out += ["", signature.strip()]
    return "\n".join(out)
