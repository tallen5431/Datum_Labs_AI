#!/usr/bin/env python3
"""Plain-text report of recent AI calls, for pasting into a chat to judge the model.

Used by the /ai-log page's Copy button, and from a terminal:
    .venv/bin/python ai_report.py                   # last 10 calls
    .venv/bin/python ai_report.py 25 --no-email     # 25 calls, leave out email text
    .venv/bin/python ai_report.py --test 5          # run the model on 5 recent emails first
    .venv/bin/python ai_report.py --test 5 --model gemma4:e4b   # ...with another model
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List


def _real_flags(r: Dict[str, Any]) -> List[str]:
    return [f for f in r.get("flags") or [] if not f.startswith("info:")]


def summary_line(rows: List[Dict[str, Any]]) -> str:
    """One line of totals per model (several when comparing models)."""
    if not rows:
        return "No AI calls recorded yet."
    models = sorted({r["model"] or "?" for r in rows})
    if len(models) > 1:
        return "\n".join(_one_summary([r for r in rows if (r["model"] or "?") == m]) for m in models)
    return _one_summary(rows)


def _one_summary(rows: List[Dict[str, Any]]) -> str:
    models = sorted({r["model"] or "?" for r in rows})
    secs = [r["seconds"] for r in rows if r.get("seconds") is not None and not r.get("error")]
    speeds = [r["tok_per_s"] for r in rows if r.get("tok_per_s")]
    failed = sum(1 for r in rows if r.get("error"))
    flagged = sum(1 for r in rows if _real_flags(r))
    drafts = [r for r in rows if r["kind"].endswith("draft") and not r.get("error")]
    parts = [f"Model: {', '.join(models)}", f"calls: {len(rows)}"]
    if secs:
        parts.append(f"avg {sum(secs) / len(secs):.1f}s (max {max(secs):.1f}s)")
    if speeds:
        parts.append(f"{sum(speeds) / len(speeds):.0f} tok/s")
    parts.append(f"failed: {failed}")
    parts.append(f"flagged: {flagged}")
    real = [r for r in drafts if r["kind"] == "draft"]
    if real:
        parts.append(f"drafts saved: {len([r for r in real if (r.get('outcome') or '').startswith('saved')])} of {len(real)}")
    return " | ".join(parts)


def format_report(rows: List[Dict[str, Any]], include_email: bool = True) -> str:
    """rows newest first, as Store.ai_log returns them; printed oldest first."""
    out = [f"Datum Labs AI: model log, last {len(rows)} calls", summary_line(rows), ""]
    for r in reversed(rows):
        stats = [f"{r['seconds']:.1f}s" if r.get("seconds") is not None else ""]
        if r.get("tokens_out"):
            stats.append(f"{r['tokens_in'] or '?'}→{r['tokens_out']} tok")
        if r.get("tok_per_s"):
            stats.append(f"{r['tok_per_s']:.0f} tok/s")
        out.append(f"#{r['id']} {r['kind'].upper()}  {r['at']} UTC  {r['model'] or ''}  " + "  ".join(filter(None, stats)))
        out.append(f"Email: {r.get('sender') or ''} | {r.get('subject') or ''}")
        if include_email and r.get("email_excerpt"):
            excerpt = " ".join(r["email_excerpt"].split())
            out.append(f"Email text: {excerpt[:500]}{'…' if len(excerpt) > 500 else ''}")
        if r.get("instructions"):
            out.append(f"Instructions: {r['instructions']}")
        if r.get("error"):
            out.append(f"ERROR: {r['error']}")
        if r.get("raw_output"):
            raw = r["raw_output"].strip()
            if r["kind"] != "draft":
                try:  # compact JSON keeps the report short
                    raw = json.dumps(json.loads(raw), ensure_ascii=False)
                except (json.JSONDecodeError, TypeError):
                    pass
            out.append("Output:" + ("\n" + raw if "\n" in raw else " " + raw))
        flags = r.get("flags") or []
        out.append("Flags: " + ("; ".join(flags) if flags else "none"))
        if r.get("outcome"):
            out.append(f"Outcome: {r['outcome']}")
        out.append("---")
    return "\n".join(out)


def main() -> int:
    from config import load_env_file, load_settings
    from store import Store
    load_env_file()
    argv = sys.argv[1:]
    model = ""
    if "--model" in argv:
        i = argv.index("--model")
        model = argv[i + 1] if i + 1 < len(argv) else ""
        del argv[i:i + 2]
    nums = [a for a in argv if a.isdigit()]
    settings = load_settings()
    store = Store(settings.db_path)
    limit = int(nums[0]) if nums else 10
    if "--test" in argv:
        from ai_test import run_test
        from ollama_client import OllamaClient
        client = OllamaClient(settings.ollama_host, model or settings.ollama_model)
        record = lambda **kw: store.log_ai(model=client.model, **kw)
        print(run_test(store, client, settings, record, count=limit), file=sys.stderr)
        limit = limit * 2  # a summary and usually a draft per email
    print(format_report(store.ai_log(limit), include_email="--no-email" not in argv))
    return 0


if __name__ == "__main__":
    sys.exit(main())
