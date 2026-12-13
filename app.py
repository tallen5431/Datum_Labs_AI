#!/usr/bin/env python3
"""Datum Labs AI — a phone-friendly web app for running the business.

Starts with email: read the inbox over IMAP, summarize and prioritize each
message with the local Ollama model, push urgent ones to your phone, and draft
replies into your Drafts folder for you to review and send.
"""

from __future__ import annotations

import datetime as dt
import hmac
import os

from flask import (Flask, Response, abort, flash, redirect, render_template, request,
                   url_for)

from assistant import draft_reply, triage
from config import Settings, load_settings, logger
from mail import MailClient
from ollama_client import OllamaClient
from poller import Poller
from store import Store


def create_app(settings: Settings | None = None, store: Store | None = None,
               mail: MailClient | None = None, llm: OllamaClient | None = None,
               start_poller: bool | None = None) -> Flask:
    settings = settings or load_settings()
    store = store or Store(settings.db_path)
    mail = mail or MailClient(settings.mail)
    llm = llm or OllamaClient(settings.ollama_host, settings.ollama_model)
    poller = Poller(settings, store, mail, llm, public_url=os.getenv("PUBLIC_URL", ""))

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
        try:
            then = dt.datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return ""
        mins = max(0, int((dt.datetime.now(dt.timezone.utc) - then).total_seconds() // 60))
        if mins < 60:
            return f"{mins}m"
        hours = mins // 60
        return f"{hours}h" if hours < 24 else f"{hours // 24}d {hours % 24}h"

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
    def inbox():
        view = request.args.get("view", "attention")
        if view == "done":
            rows = store.inbox("done")
        else:
            rows = store.inbox("open")
            if view == "attention":
                rows = [r for r in rows if r.get("needs_reply")
                        or r.get("priority") in ("urgent", "high") or not r.get("summary")]
        return render_template("inbox.html", rows=rows, view=view)

    @app.get("/email/<int:email_id>")
    def email_view(email_id: int):
        row = store.get(email_id) or abort(404)
        return render_template("email.html", e=row)

    @app.post("/email/<int:email_id>/draft")
    def make_draft(email_id: int):
        row = store.get(email_id) or abort(404)
        try:
            text = draft_reply(llm, row, request.form.get("instructions", ""),
                               settings.business_context, settings.signature)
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
        store.set_draft(email_id, body)
        try:
            mail.save_draft(row, body)
            flash("Saved to your Drafts folder. Review and send it from your mail app.", "ok")
        except Exception as exc:
            flash(f"Could not save to Drafts: {exc}", "error")
        return redirect(url_for("email_view", email_id=email_id) + "#draft")

    @app.post("/email/<int:email_id>/status")
    def set_status(email_id: int):
        store.get(email_id) or abort(404)
        try:
            store.set_status(email_id, request.form.get("status", "open"))
        except ValueError:
            abort(400)
        return redirect(request.form.get("next") or url_for("inbox"))

    @app.post("/email/<int:email_id>/retriage")
    def retriage(email_id: int):
        row = store.get(email_id) or abort(404)
        try:
            store.set_triage(email_id, triage(llm, row, settings.business_context))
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
        return redirect(request.form.get("next") or url_for("inbox"))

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
