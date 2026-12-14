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

from flask import (Flask, Response, abort, flash, redirect, render_template, request,
                   url_for)

import ai_test
from ai_report import format_report, summary_line
from assistant import DEFAULT_REPLY_OPTIONS, draft_reply, triage
from config import Settings, load_settings, logger
from mail import MailClient
from ollama_client import OllamaClient
from poller import Poller, wait_text
from store import Store

PAGE_SIZE = 50   # emails per page in All mail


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
        if request.path in ("/healthz",) or not (settings.auth_user and settings.auth_password):
            return None
        a = request.authorization
        if a and hmac.compare_digest(a.username or "", settings.auth_user) \
                and hmac.compare_digest(a.password or "", settings.auth_password):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Datum Labs AI"'})

    @app.template_filter("waiting")
    def _waiting(iso: str) -> str:
        """'3h', '2d 4h' since the email arrived."""
        return wait_text(iso)

    @app.template_filter("localtime")
    def _localtime(iso: str, fmt: str = "%a %b %-d, %-I:%M %p") -> str:
        try:
            when = dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return iso or ""
        if when.tzinfo is None:  # SQLite's datetime('now') is UTC without a zone
            when = when.replace(tzinfo=dt.timezone.utc)
        return when.astimezone().strftime(fmt)

    @app.template_test("overdue")
    def _overdue(iso: str) -> bool:
        try:
            age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return False
        return age.total_seconds() > settings.reply_remind_hours * 3600

    @app.context_processor
    def _globals():
        return {"last_sync": store.last_sync(), "mail_configured": settings.mail.configured}

    # --- pages ---------------------------------------------------------------
    @app.get("/")
    def today():
        now = dt.datetime.now().astimezone()
        return render_template(
            "today.html",
            waiting=store.waiting(),
            due=store.due_soon(now.date()),
            new=store.new_since(now - dt.timedelta(hours=24)),
            greeting="Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening",
            today_label=now.strftime("%A, %B %-d"))

    @app.get("/inbox")
    def inbox():
        view = request.args.get("view", "attention")
        if view == "mail":
            q = request.args.get("q", "").strip()
            page = max(0, request.args.get("page", 0, type=int))
            rows = store.all_mail(q, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE)
            return render_template("inbox.html", rows=rows[:PAGE_SIZE], view=view, q=q, page=page,
                                   more=len(rows) > PAGE_SIZE,
                                   snoozed_count=len(store.inbox("snoozed")))
        if view in ("done", "snoozed"):
            rows = store.inbox(view)
        else:
            rows = store.inbox("open")
            if view == "attention":
                rows = [r for r in rows if not r.get("summary") or (
                    r.get("priority") != "low" and r.get("category") != "cold outreach"
                    and (r.get("needs_reply") or r.get("priority") in ("urgent", "high")))]
        return render_template("inbox.html", rows=rows, view=view,
                               snoozed_count=len(store.inbox("snoozed")))

    @app.get("/email/<int:email_id>.txt")
    def email_text(email_id: int):
        """The whole email as plain text, for copy and paste (used by All mail)."""
        e = store.get(email_id) or abort(404)
        when = _localtime(e.get("received_at"), "%a %b %-d %Y, %-I:%M %p")
        text = (f"From: {e.get('sender_name') or ''} <{e.get('sender_email')}>\nDate: {when}\n"
                f"Subject: {e.get('subject')}\n\n{e.get('body') or ''}")
        return text, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.get("/email/<int:email_id>")
    def email_view(email_id: int):
        row = store.get(email_id) or abort(404)
        options = row.get("reply_options") or (DEFAULT_REPLY_OPTIONS if row.get("needs_reply") else [])
        return render_template("email.html", e=row, options=options)

    @app.post("/email/<int:email_id>/draft")
    def make_draft(email_id: int):
        row = store.get(email_id) or abort(404)
        try:
            drafter = llm.with_model(settings.draft_model) if settings.draft_model else llm
            text = draft_reply(drafter, row, request.form.get("instructions", ""),
                               settings.business_context, settings.signature, record=record)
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
        flash(f"Snoozed until {until.strftime('%a %-I:%M %p')}.", "ok")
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
                "ollama": llm.reachable()}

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
    """Only follow redirects back into this app."""
    return target if target and target.startswith("/") and not target.startswith("//") else ""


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
