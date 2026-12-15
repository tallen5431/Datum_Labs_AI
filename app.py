#!/usr/bin/env python3
"""Datum Labs AI — a phone-friendly web app for running the business.

Starts with email: read the inbox over IMAP, summarize and prioritize each
message with the local Ollama model, push urgent ones to your phone, and draft
replies into your Drafts folder for you to review and send.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hmac
import os
import threading

from flask import (Flask, Response, abort, flash, redirect, render_template, request, send_file,
                   url_for)

import ai_test
import backup as backup_mod
import jobs as jobs_mod
import pricing
from ai_report import format_report, summary_line
from assistant import DEFAULT_REPLY_OPTIONS, draft_reply, triage
from config import Settings, fmt, load_settings, logger
from mail import MailClient, get_attachments
from ollama_client import OllamaClient
from poller import Poller, wait_text
from store import Store

PAGE_SIZE = 50   # emails per page in Inbox → All


def attention(rows: list) -> list:
    """Open emails that need you: a reply owed or high priority, never sales pitches."""
    return [r for r in rows if not r.get("summary") or (
        r.get("priority") != "low" and r.get("category") != "cold outreach"
        and (r.get("needs_reply") or r.get("priority") in ("urgent", "high")))]


def create_app(settings: Settings | None = None, store: Store | None = None,
               mail: MailClient | None = None, llm: OllamaClient | None = None,
               start_poller: bool | None = None) -> Flask:
    settings = settings or load_settings()
    store = store or Store(settings.db_path)
    mail = mail or MailClient(settings.mail)
    llm = llm or OllamaClient(settings.ollama_host, settings.ollama_model)
    poller = Poller(settings, store, mail, llm, public_url=os.getenv("PUBLIC_URL", ""))

    def record(**kw):
        try:
            store.log_ai(model=settings.ollama_model, **kw)
        except Exception:  # the log must never break the feature it watches
            logger.exception("Could not write the AI log")
    poller.record = record

    app = Flask(__name__)
    app.secret_key = os.getenv("SECRET_KEY") or os.urandom(32)
    app.config.update(SETTINGS=settings, STORE=store, POLLER=poller, LLM=llm)

    # --- optional Basic Auth (turn on before exposing beyond your tailnet) ---
    @app.before_request
    def _auth():
        # The manifest and icon hold nothing private, and phones fetch them without the login.
        if request.path in ("/healthz", "/manifest.webmanifest", "/static/icon.svg") \
                or not (settings.auth_user and settings.auth_password):
            return None
        a = request.authorization
        if a and hmac.compare_digest(a.username or "", settings.auth_user) \
                and hmac.compare_digest(a.password or "", settings.auth_password):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Datum Labs AI"'})

    @app.template_filter("usd")
    def usd(value):
        from decimal import Decimal, InvalidOperation
        try:
            return pricing.money(Decimal(str(value)))
        except (InvalidOperation, ValueError):
            return ""

    @app.template_filter("waiting")
    def _waiting(iso: str) -> str:
        """'3h', '2d 4h' since the email arrived."""
        return wait_text(iso)

    @app.template_filter("stagelabel")
    def _stagelabel(stage: str) -> str:
        return jobs_mod.LABELS.get(stage, stage or "")

    @app.template_filter("day")
    def _day(iso_date: str) -> str:
        """'2026-12-17' -> 'today', 'tomorrow', 'Thu Dec 17', or 'overdue · Mon Dec 14'."""
        try:
            d = dt.date.fromisoformat(str(iso_date)[:10])
        except ValueError:
            return iso_date or ""
        delta = (d - dt.datetime.now().astimezone().date()).days
        if delta == 0:
            return "today"
        if delta == 1:
            return "tomorrow"
        label = fmt(d, "%a %b %-d")
        return f"overdue · {label}" if delta < 0 else label

    @app.template_filter("ago")
    def _ago(iso: str) -> str:
        """'just now', '5 min ago', '3h ago', else the time."""
        try:
            when = dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return ""
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        mins = int((dt.datetime.now(dt.timezone.utc) - when).total_seconds() // 60)
        if mins < 1:
            return "just now"
        if mins < 60:
            return f"{mins} min ago"
        if mins < 12 * 60:
            return f"{mins // 60}h ago"
        return fmt(when.astimezone(), "%a %-I:%M %p")

    @app.template_filter("who")
    def _who(e: dict) -> str:
        """A readable sender name: '~wanda' -> 'Wanda'; falls back to the address."""
        if isinstance(e, str):
            e = {"sender_name": e}
        name = (e.get("sender_name") or "").strip().strip("~'\" ").strip()
        if (not name or "@" in name) and e.get("sender_email"):
            name = e["sender_email"].split("@")[0].replace(".", " ").replace("_", " ")
        return name[:1].upper() + name[1:] if name.islower() else name

    @app.template_filter("filesize")
    def _filesize(n) -> str:
        n = int(n or 0)
        return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"

    @app.template_test("match")
    def _match(value, pattern) -> bool:
        import re
        return bool(re.match(pattern, value or ""))

    @app.template_filter("localtime")
    def _localtime(iso: str, pattern: str = "%a %b %-d, %-I:%M %p") -> str:
        try:
            when = dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return iso or ""
        if when.tzinfo is None:  # SQLite's datetime('now') is UTC without a zone
            when = when.replace(tzinfo=dt.timezone.utc)
        return fmt(when.astimezone(), pattern)

    @app.template_test("overdue")
    def _overdue(iso: str) -> bool:
        try:
            age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return False
        return age.total_seconds() > settings.reply_remind_hours * 3600

    @app.context_processor
    def _globals():
        return {"last_sync": store.last_sync(), "mail_configured": settings.mail.configured,
                "attention_count": len(attention(store.inbox("open")))}

    # --- pages ---------------------------------------------------------------
    @app.get("/")
    def today():
        now = dt.datetime.now().astimezone()
        waiting = store.waiting()
        waiting_ids = {r["id"] for r in waiting}
        return render_template(
            "today.html",
            stuck=jobs_mod.nudges(store),
            waiting=waiting,
            due=[r for r in store.due_soon(now.date()) if r["id"] not in waiting_ids],
            due_count=len(store.due_soon(now.date())),
            new=store.new_since(now - dt.timedelta(hours=24)),
            backup_last=store.get_kv("backup_last"), backup_error=store.get_kv("backup_error"),
            greeting="Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening",
            today_label=fmt(now, "%A, %B %-d"))

    @app.get("/inbox")
    def inbox():
        view = request.args.get("view", "attention")
        if view == "mail":
            q = request.args.get("q", "").strip()
            page = min(max(0, request.args.get("page", 0, type=int)), 10**6)
            rows = store.all_mail(q, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
            return render_template("inbox.html", rows=rows[:PAGE_SIZE], view=view, q=q, page=page,
                                   more=len(rows) > PAGE_SIZE,
                                   snoozed_count=len(store.inbox("snoozed")))
        if view in ("done", "snoozed"):
            rows = store.inbox(view)
        else:
            rows = store.inbox("open")
            if view == "attention":
                rows = attention(rows)
        return render_template("inbox.html", rows=rows, view=view,
                               snoozed_count=len(store.inbox("snoozed")))

    # --- attachments: listed from the email, fetched from Zoho once, then kept on disk ---
    files_dir = os.path.join(os.path.dirname(os.path.abspath(settings.db_path)), "attachments")
    files_lock = threading.Lock()

    def cache_files(row: dict) -> list:
        """Fetch the email from Zoho, save its attachments, return their list."""
        raw = mail.fetch_raw(row.get("folder") or "INBOX", row["uid"], row.get("message_id") or "")
        folder = os.path.join(files_dir, str(row["id"]))
        os.makedirs(folder, exist_ok=True)
        infos = []
        for info, data in get_attachments(raw):
            with open(os.path.join(folder, str(info["i"])), "wb") as f:
                f.write(data)
            infos.append(info)
        store.set_attachments(row["id"], infos)
        return infos

    def ensure_attachments(row: dict) -> dict:
        """Emails stored before attachments were tracked get checked the first time they're opened."""
        if row.get("attachments") is None and settings.mail.configured and row.get("uid"):
            try:
                with files_lock:
                    row["attachments"] = cache_files(row)
            except Exception as exc:
                logger.warning("Could not check attachments for email %s: %s", row["id"], exc)
        return row

    @app.get("/email/<int:email_id>/file/<int:index>")
    def attachment(email_id: int, index: int):
        row = store.get(email_id) or abort(404)
        info = next((a for a in row.get("attachments") or [] if a["i"] == index), None) or abort(404)
        path = os.path.join(files_dir, str(email_id), str(index))
        if not os.path.exists(path):
            try:
                with files_lock:
                    if not os.path.exists(path):
                        cache_files(row)
            except Exception as exc:
                return Response(f"Could not get this file from Zoho: {exc}", 502, {"Content-Type": "text/plain"})
        ctype = info.get("type") or "application/octet-stream"
        inline = ctype.startswith("image/") and ctype != "image/svg+xml" or ctype == "application/pdf"
        resp = send_file(path, mimetype=ctype if inline else "application/octet-stream",
                         as_attachment=not inline, download_name=info.get("name") or f"file-{index}",
                         max_age=86400)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "sandbox"
        return resp

    @app.get("/email/<int:email_id>.txt")
    def email_text(email_id: int):
        """The whole email as plain text, for copy and paste (used by Inbox → All)."""
        e = store.get(email_id) or abort(404)
        when = _localtime(e.get("received_at"), "%a %b %-d %Y, %-I:%M %p")
        text = (f"From: {e.get('sender_name') or ''} <{e.get('sender_email')}>\nDate: {when}\n"
                f"Subject: {e.get('subject')}\n\n{e.get('body') or ''}")
        return text, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.get("/email/<int:email_id>")
    def email_view(email_id: int):
        row = ensure_attachments(store.get(email_id) or abort(404))
        options = row.get("reply_options") or (DEFAULT_REPLY_OPTIONS if row.get("needs_reply") else [])
        job = store.get_job(row["job_id"]) if (row.get("job_id") or 0) > 0 else None
        return render_template("email.html", e=row, options=options, job=job,
                               job_note_current=bool(job and jobs_mod.note_is_current(job)),
                               other_jobs=[j for j in store.jobs() if not job or j["id"] != job["id"]])

    @app.post("/email/<int:email_id>/job")
    def email_job(email_id: int):
        """Put this email in a job: a new one, an existing one, or 'not a job'."""
        row = store.get(email_id) or abort(404)
        choice = request.form.get("job", "")
        if choice == "new":
            job_id = store.create_job(jobs_mod.job_title(row.get("subject")), row.get("sender_name") or "",
                                      row.get("sender_email") or "",
                                      jobs_mod.initial_stage(row))
            store.link_email(email_id, job_id)
            return redirect(url_for("job_view", job_id=job_id))
        if choice == "none":
            store.link_email(email_id, -1)
            flash("Not a job: it won't be added to one again.", "ok")
        elif choice.isascii() and choice.isdigit() and len(choice) < 10 and store.get_job(int(choice)):
            store.link_email(email_id, int(choice))
            store.add_job_event(int(choice), "email", f"Email: {row.get('subject') or ''}", row.get("received_at"))
        return redirect(url_for("email_view", email_id=email_id))

    # --- jobs ------------------------------------------------------------------
    @app.get("/jobs")
    def jobs_board():
        open_jobs = store.jobs()
        for j in open_jobs:
            j["stuck"] = jobs_mod.stuck_reason(j) or ""
        by_stage = [(st, jobs_mod.LABELS[st], [j for j in open_jobs if j["stage"] == st])
                    for st in jobs_mod.STAGES if st not in jobs_mod.CLOSED]
        return render_template("jobs.html", by_stage=by_stage, stuck=[j for j in open_jobs if j["stuck"]],
                               open_count=len(open_jobs), closed=store.jobs(closed=True)[-30:][::-1],
                               labels=jobs_mod.LABELS)

    def quote_prefill(job):
        last = job.get("latest_quote")
        if last:
            return {**last["inputs"], "itemize": last["inputs"].get("itemize", True)}
        return {"qty": "1", "itemize": True}

    @app.get("/jobs/<int:job_id>")
    def job_view(job_id: int):
        return render_job(job_id)

    def render_job(job_id: int, quote_in=None, open_quote: bool = False):
        job = store.get_job(job_id) or abort(404)
        emails = store.job_emails(job_id)
        photos = [(e, a) for e in emails for a in (e.get("attachments") or [])
                  if (a.get("type") or "").startswith("image/") and a.get("type") != "image/svg+xml"]
        return render_template("job.html", job=job, emails=emails, photos=photos,
                               specs=jobs_mod.specs_for(store, job_id), events=store.job_events(job_id),
                               stages=jobs_mod.ALL_STAGES, labels=jobs_mod.LABELS, short=jobs_mod.SHORT,
                               next_stage=jobs_mod.next_stage(job["stage"]),
                               next_action=jobs_mod.NEXT_ACTION.get(job["stage"]),
                               stuck=jobs_mod.stuck_reason(job), note_current=jobs_mod.note_is_current(job),
                               rates=pricing.get_rates(store), quote_in=quote_in or quote_prefill(job),
                               open_quote=open_quote,
                               quotes=store.quotes(job_id))

    @app.post("/jobs/<int:job_id>/stage")
    def job_stage(job_id: int):
        job = store.get_job(job_id) or abort(404)
        stage = request.form.get("stage", "")
        if stage in jobs_mod.ALL_STAGES and stage != job["stage"]:
            store.set_job_stage(job_id, stage)
            flash(f"Moved to {jobs_mod.LABELS[stage]}.", "ok")
        return redirect(url_for("job_view", job_id=job_id))

    @app.post("/jobs/<int:job_id>/note")
    def job_note(job_id: int):
        store.get_job(job_id) or abort(404)
        store.set_job_note(job_id, request.form.get("note", "")[:1000])
        if request.form.get("title", "").strip():
            store.set_job_title(job_id, request.form["title"][:80])
        flash("Saved.", "ok")
        return redirect(url_for("job_view", job_id=job_id))

    def customer_email_for(job):
        """The customer's own email to reply on: one waiting for an answer, else their latest."""
        theirs = [e for e in store.job_emails(job["id"])
                  if (e.get("sender_email") or "").lower() == job["customer_email"]]
        return next((e for e in theirs if e.get("status") == "open" and e.get("needs_reply")), None) \
            or next(iter(theirs), None)

    # --- quotes and the price list -----------------------------------------------
    @app.route("/prices", methods=["GET", "POST"])
    def prices():
        if request.method == "POST":
            rates, errors = pricing.parse_rates(request.form)
            if errors:
                for e in errors:
                    flash(e, "error")
                return render_template("prices.html", rates={**pricing.get_rates(store), **request.form.to_dict()},
                                       fields=pricing.RATE_FIELDS, back=safe_next(request.form.get("next")))
            pricing.save_rates(store, rates)
            flash("Prices saved.", "ok")
            return redirect(safe_next(request.form.get("next")) or url_for("prices"))
        return render_template("prices.html", rates=pricing.get_rates(store), fields=pricing.RATE_FIELDS,
                               back=safe_next(request.args.get("next")))

    @app.post("/jobs/<int:job_id>/quote/preview")
    def quote_preview(job_id: int):
        store.get_job(job_id) or abort(404)
        q, errors = pricing.parse_quote(request.form)
        if errors:
            return {"ok": False, "errors": errors}
        try:
            return {"ok": True, **pricing.to_json(pricing.calculate(pricing.get_rates(store), q))}
        except ValueError as exc:
            return {"ok": False, "errors": [str(exc)]}

    @app.post("/jobs/<int:job_id>/quote")
    def job_quote(job_id: int):
        """Save a quote, and with action=draft also write the quote email on the customer's email."""
        job = store.get_job(job_id) or abort(404)
        q, errors = pricing.parse_quote(request.form)
        rates = pricing.get_rates(store)
        result = None
        if not errors:
            try:
                result = pricing.calculate(rates, q)
            except ValueError as exc:
                errors = [str(exc)]
        if not errors and not result["total"]:
            errors = ["The quote comes to $0. Fill in the numbers or set your prices first."]
        if errors:
            # Show the form again with what was typed, so nothing has to be re-entered.
            for e in errors:
                flash(e, "error")
            return render_job(job_id, quote_in=q, open_quote=True), 422
        target = customer_email_for(job) if request.form.get("action") == "draft" else None
        if request.form.get("action") == "draft" and not target:
            flash("Saved, but this job has no email from the customer to draft the quote on.", "error")
        lines = [[label, str(amount)] for label, amount in result["lines"]]
        store.add_quote(job_id, q, lines, str(result["total"]), result["lead_time"],
                        target["id"] if target else None)
        store.add_job_event(job_id, "quote", f"Quote worked out: {pricing.money(result['total'])}")
        if target:
            text = pricing.quote_email(job, result, q["itemize"],
                                       app.jinja_env.filters["who"](job.get("customer_name") or ""),
                                       settings.signature)
            store.set_draft(target["id"], text)
            flash("Quote drafted. Check it, send it, then tap “✓ Quote sent” on the job.", "ok")
            return redirect(url_for("email_view", email_id=target["id"]) + "#draft")
        flash(f"Quote saved: {pricing.money(result['total'])}.", "ok")
        return redirect(url_for("job_view", job_id=job_id) + "#quote")

    # --- backups -------------------------------------------------------------------
    @app.post("/backup")
    def backup_now():
        path = poller.maybe_backup(force=True)
        flash("Backed up." if path else "Backup failed: " + (store.get_kv("backup_error") or "see the log"),
              "ok" if path else "error")
        return redirect(url_for("today"))

    @app.get("/backup/latest")
    def backup_latest():
        files = backup_mod.list_backups(backup_mod.backup_dir(settings.db_path, settings.backup_dir))
        if not files:
            abort(404)
        return send_file(files[0], mimetype="application/gzip", as_attachment=True,
                         download_name=os.path.basename(files[0]))

    @app.post("/jobs/<int:job_id>/update")
    def job_update(job_id: int):
        """Draft a status update to the customer from the job's real stage and note."""
        job = store.get_job(job_id) or abort(404)
        target = customer_email_for(job)
        if not target:
            flash("This job has no email from the customer to reply to.", "error")
            return redirect(url_for("job_view", job_id=job_id))
        try:
            drafter = llm.with_model(settings.draft_model) if settings.draft_model else llm
            text = draft_reply(drafter, target, "Give the customer a short status update on their job.",
                               settings.business_context, settings.signature, record=record,
                               job_facts=jobs_mod.facts_for_draft(job), job_stage=job["stage"])
            store.set_draft(target["id"], text)
        except Exception as exc:
            flash(f"Could not write a draft: {exc}", "error")
            return redirect(url_for("job_view", job_id=job_id))
        return redirect(url_for("email_view", email_id=target["id"]) + "#draft")

    @app.post("/email/<int:email_id>/draft")
    def make_draft(email_id: int):
        row = store.get(email_id) or abort(404)
        try:
            drafter = llm.with_model(settings.draft_model) if settings.draft_model else llm
            job = store.get_job(row["job_id"]) if (row.get("job_id") or 0) > 0 else None
            text = draft_reply(drafter, row, request.form.get("instructions", ""),
                               settings.business_context, settings.signature, record=record,
                               job_facts=jobs_mod.facts_for_draft(job) if job else ("", ""),
                               job_stage=job["stage"] if job else None)
            store.set_draft(email_id, text)
        except Exception as exc:
            flash(f"Could not write a draft: {exc}", "error")
        return redirect(url_for("email_view", email_id=email_id) + "#draft")

    @app.post("/email/<int:email_id>/draft/save")
    def save_draft(email_id: int):
        row = store.get(email_id) or abort(404)
        body = request.form.get("body", "").strip()
        if not body:
            flash("The draft is empty.", "error")
            return redirect(url_for("email_view", email_id=email_id))
        store.set_ai_outcome(email_id, "draft", "saved to Drafts, " + edit_note(row.get("draft"), body))
        store.set_draft(email_id, body)
        try:
            mail.save_draft(row, body)
            flash("Saved to your Drafts folder. Review and send it from your mail app.", "ok")
        except Exception as exc:
            flash(f"Could not save to Drafts: {exc}", "error")
        return redirect(url_for("email_view", email_id=email_id) + "#draft")

    @app.post("/email/<int:email_id>/draft/copied")
    def draft_copied(email_id: int):
        row = store.get(email_id) or abort(404)
        store.set_ai_outcome(email_id, "draft", "copied, " + edit_note(row.get("draft"),
                                                                        request.form.get("body", "")))
        return ("", 204)

    @app.post("/email/<int:email_id>/status")
    def set_status(email_id: int):
        store.get(email_id) or abort(404)
        try:
            store.set_status(email_id, request.form.get("status", "open"))
        except ValueError:
            abort(400)
        return redirect(safe_next(request.form.get("next")) or url_for("inbox"))

    @app.post("/email/<int:email_id>/snooze")
    def snooze(email_id: int):
        store.get(email_id) or abort(404)
        until = snooze_until(request.form.get("until", "tomorrow"))
        if not request.form.get("until"):
            return redirect(url_for("email_view", email_id=email_id))
        store.snooze(email_id, until)
        flash(f"Snoozed until {fmt(until, '%a %-I:%M %p')}.", "ok")
        return redirect(url_for("inbox"))

    @app.post("/email/<int:email_id>/retriage")
    def retriage(email_id: int):
        row = store.get(email_id) or abort(404)
        try:
            store.set_triage(email_id, triage(llm, row, settings.business_context,
                                              record=record, kind="retriage"))
        except Exception as exc:
            flash(f"Could not summarize: {exc}", "error")
        return redirect(url_for("email_view", email_id=email_id))

    @app.get("/tasks")
    def tasks():
        return render_template("tasks.html", tasks=store.open_action_items())

    @app.post("/sync")
    def sync():
        result = poller.sync_once()
        flash(result["message"], "ok" if result["ok"] else "error")
        return redirect(safe_next(request.form.get("next")) or url_for("inbox"))

    @app.get("/ai-log")
    def ai_log_page():
        limit = min(max(request.args.get("n", 10, type=int), 1), 100)
        rows = store.ai_log(limit)
        include_email = request.args.get("email", "1") != "0"
        running = ai_test.is_running()
        models = llm.list_models() if not running else []
        if settings.ollama_model not in models:
            models.insert(0, settings.ollama_model)
        return render_template("ai_log.html", rows=rows, limit=limit, include_email=include_email,
                               summary=summary_line(rows),
                               report=format_report(rows, include_email=include_email),
                               running=running, test_status=store.get_kv(ai_test.STATUS_KEY),
                               models=models, current_model=settings.ollama_model)

    @app.post("/ai-log/test")
    def ai_log_test():
        model = request.form.get("model") or settings.ollama_model
        count = min(max(request.form.get("count", 5, type=int), 1), 20)
        client = llm if model == settings.ollama_model else llm.with_model(model)
        if ai_test.start_in_background(store, client, settings, record, count=count):
            store.set_kv(ai_test.STATUS_KEY, f"Starting {model}…")
        else:
            flash("A test is already running.", "error")
        return redirect(url_for("ai_log_page", n=max(10, count * 2)))

    @app.get("/ai-log.txt")
    def ai_log_text():
        limit = min(max(request.args.get("n", 10, type=int), 1), 100)
        return app.response_class(format_report(store.ai_log(limit), request.args.get("email", "1") != "0"),
                                  mimetype="text/plain; charset=utf-8")

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "mail_configured": settings.mail.configured,
                "ollama": llm.reachable(), "last_backup": store.get_kv("backup_last")}

    # --- installable app (PWA) ----------------------------------------------
    @app.get("/manifest.webmanifest")
    def manifest():
        return app.response_class(render_template("manifest.json"),
                                  mimetype="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        return app.send_static_file("sw.js")

    if start_poller if start_poller is not None else settings.poller_enabled:
        poller.start()
    return app


def edit_note(ai_text: str | None, final: str) -> str:
    """'unchanged' / '35% edited': how much of the AI's draft you rewrote."""
    if not ai_text:
        return "no AI draft"
    ratio = difflib.SequenceMatcher(None, ai_text.strip(), (final or "").strip()).ratio()
    changed = round((1 - ratio) * 100)
    return "unchanged" if changed == 0 else f"{changed}% edited"


def safe_next(target: str | None) -> str:
    """Only follow redirects back into this app: a plain path like /jobs/3. Backslashes,
    tabs and other tricks that browsers turn into another site (//evil.com) are refused."""
    from urllib.parse import urlsplit
    if not target or not target.startswith("/") or target.startswith("//"):
        return ""
    if "\\" in target or any(ord(c) < 33 or c == "\x7f" for c in target):
        return ""
    parts = urlsplit(target)
    return target if not parts.scheme and not parts.netloc else ""


def snooze_until(choice: str, now: dt.datetime | None = None) -> dt.datetime:
    """Local times: 'later' = +3h, 'tomorrow' = 8am tomorrow, 'monday' = 8am next Monday."""
    now = (now or dt.datetime.now()).astimezone()
    eight = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if choice == "later":
        return now + dt.timedelta(hours=3)
    if choice == "monday":
        return eight + dt.timedelta(days=(7 - now.weekday()) or 7)
    return eight + dt.timedelta(days=1)


def main() -> None:
    from config import ENV_FILE, load_env_file
    if load_env_file():
        logger.info("Loaded settings from %s", ENV_FILE)
    else:
        logger.warning("No .env file at %s - copy .env.example to .env and fill it in", ENV_FILE)
    settings = load_settings()
    app = create_app(settings)
    logger.info("Datum Labs AI on %s:%s", settings.host, settings.port)
    logger.info("Mail: %s  Model: %s", "configured" if settings.mail.configured
                else "NOT configured (set MAIL_IMAP_HOST/MAIL_USER/MAIL_PASSWORD)",
                settings.ollama_model)
    logger.info("Auth: %s", "ON" if settings.auth_user and settings.auth_password else "OFF (LAN only)")
    from waitress import serve
    serve(app, host=settings.host, port=settings.port, threads=8)


if __name__ == "__main__":
    main()
