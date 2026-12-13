import json
from email.message import EmailMessage

import pytest

import notify
from app import create_app
from assistant import normalize_triage
from config import MailSettings, Settings
from mail import build_reply, extract_body, parse_message
from ollama_client import parse_json_reply
from store import Store


def raw_email(subject="Need a quote", body="Can you quote 3 units by Friday?",
              mid="<abc@client.com>", html=None):
    m = EmailMessage()
    m["From"] = "Jane Client <Jane@Client.com>"
    m["To"] = "owner@datum.test"
    m["Subject"] = subject
    m["Date"] = "Fri, 11 Dec 2026 09:30:00 -0500"
    m["Message-ID"] = mid
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()


class FakeLLM:
    def __init__(self, triage=None, draft="Thanks Jane, happy to help."):
        self.triage = triage or {"summary": "Jane wants a quote for 3 units by Friday.",
                                 "priority": "high", "category": "quote/sales",
                                 "needs_reply": True, "action_items": ["Send quote"],
                                 "due_date": "2026-12-18"}
        self.draft = draft
        self.calls = 0

    def chat_json(self, messages):
        self.calls += 1
        return dict(self.triage)

    def chat(self, messages, **kw):
        return self.draft

    def reachable(self):
        return True


class FakeMail:
    def __init__(self, raws):
        self.raws = raws
        self.drafts = []

    def fetch_recent(self, skip=None):
        items = [parse_message(str(i), r) for i, r in enumerate(self.raws)]
        return [i for i in items if i.message_id not in (skip or set())]

    def save_draft(self, original, body):
        self.drafts.append((original["subject"], body))


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: sent.append(a) or True)
    settings = Settings(db_path=str(tmp_path / "t.db"), ntfy_url="https://ntfy.example/x",
                        mail=MailSettings(host="imap.test", user="u", password="p"))
    store = Store(settings.db_path)
    mail = FakeMail([raw_email()])
    llm = FakeLLM()
    app = create_app(settings, store, mail, llm, start_poller=False)
    app.config["TESTING"] = True
    return app, store, mail, llm, sent


def test_parse_message_and_html_fallback():
    item = parse_message("7", raw_email())
    assert item.sender_email == "jane@client.com"
    assert item.subject == "Need a quote"
    assert "3 units" in item.body
    assert item.date.startswith("2026-12-11T14:30")
    only_html = EmailMessage()
    only_html.set_content("<p>Hello <b>there</b></p><style>a{}</style>", subtype="html")
    assert extract_body(only_html) == "Hello there"


def test_build_reply_threads():
    msg = build_reply({"subject": "Need a quote", "sender_email": "jane@client.com",
                       "message_id": "<abc@client.com>", "references": "<abc@client.com>"},
                      "Hi", "owner@datum.test")
    assert msg["Subject"] == "Re: Need a quote"
    assert msg["In-Reply-To"] == "<abc@client.com>"
    assert build_reply({"subject": "RE: x"}, "b", "o")["Subject"] == "RE: x"


def test_normalize_triage_cleans_bad_values():
    t = normalize_triage({"priority": "CRITICAL", "category": "weird", "needs_reply": "yes",
                          "action_items": "Call back", "due_date": "null"})
    assert t == {"summary": "", "priority": "normal", "category": "other",
                 "needs_reply": True, "action_items": ["Call back"], "due_date": None}


def test_parse_json_reply_tolerates_fences():
    assert parse_json_reply('```json\n{"a": 1}\n```') == {"a": 1}


def test_sync_triages_notifies_once(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    r = poller.sync_once()
    assert r["ok"] and r["fetched"] == 1 and r["triaged"] == 1
    alerts = lambda: [a for a in sent if a[1].startswith("[")]
    assert len(alerts()) == 1 and "[HIGH]" in alerts()[0][1]
    # A second sync does not re-fetch, re-triage or re-notify.
    r = poller.sync_once()
    assert r["fetched"] == 0 and r["triaged"] == 0 and len(alerts()) == 1
    row = store.inbox()[0]
    assert row["action_items"] == ["Send quote"] and row["needs_reply"] == 1


def test_low_priority_not_notified(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage["priority"] = "low"
    llm.triage["needs_reply"] = False
    app.config["POLLER"].sync_once()
    assert sent == []


def test_model_down_keeps_email_for_later(ctx):
    app, store, mail, llm, sent = ctx

    def boom(_):
        raise RuntimeError("Could not reach Ollama")
    llm.chat_json = boom
    r = app.config["POLLER"].sync_once()
    assert r["fetched"] == 1 and r["triaged"] == 0
    assert store.untriaged()[0]["triage_error"]


def test_pages_draft_and_done(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    c = app.test_client()
    page = c.get("/").get_data(as_text=True)
    assert "Need a quote" in page and "Jane wants a quote" in page
    eid = store.inbox()[0]["id"]
    c.post(f"/email/{eid}/draft", data={"instructions": "say yes"})
    assert store.get(eid)["draft"] == "Thanks Jane, happy to help."
    c.post(f"/email/{eid}/draft/save", data={"body": "Edited reply"})
    assert mail.drafts == [("Need a quote", "Edited reply")]
    c.post(f"/email/{eid}/status", data={"status": "done"})
    assert "Need a quote" not in c.get("/?view=all").get_data(as_text=True)
    assert "Send quote" not in c.get("/tasks").get_data(as_text=True)
    assert c.get("/healthz").get_json()["ok"] is True
    assert json.loads(c.get("/manifest.webmanifest").get_data())["display"] == "standalone"


def test_basic_auth(tmp_path):
    s = Settings(db_path=str(tmp_path / "a.db"), auth_user="tj", auth_password="pw")
    app = create_app(s, Store(s.db_path), FakeMail([]), FakeLLM(), start_poller=False)
    c = app.test_client()
    assert c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    import base64
    ok = {"Authorization": "Basic " + base64.b64encode(b"tj:pw").decode()}
    assert c.get("/", headers=ok).status_code == 200


def test_html_is_escaped(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(subject="<script>alert(1)</script>", mid="<x@y>")]
    app.config["POLLER"].sync_once()
    page = app.test_client().get("/?view=all").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in page


def test_overdue_reply_reminder_once(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.sync_once()          # email dated 2026-12-11; well past 24h
    reminders = [a for a in sent if a[1].startswith("Still waiting")]
    assert len(reminders) == 1 and "Jane Client" in reminders[0][1]
    poller.sync_once()
    assert len([a for a in sent if a[1].startswith("Still waiting")]) == 1
    page = app.test_client().get(f"/email/{store.inbox()[0]['id']}").get_data(as_text=True)
    assert "waiting" in page and 'data-copy="full-email"' in page


def test_done_email_not_reminded(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage["priority"] = "low"
    poller = app.config["POLLER"]
    # Store + triage without the reminder pass, then mark done before the next pass.
    for item in mail.fetch_recent():
        store.add_email(item)
    poller.triage_pending()
    store.set_status(store.inbox()[0]["id"], "done")
    assert poller.remind_overdue() == 0


def test_clean_secret_strips_paste_markers():
    from config import clean_secret
    assert clean_secret("\x1b[200~abcd efgh ijkl\x1b[201~\r") == "abcdefghijkl"


def test_load_env_file_respects_existing(tmp_path, monkeypatch):
    from config import load_env_file
    f = tmp_path / ".env"
    f.write_text('\ufeffMAIL_USER = a@b.com\r\nPORT=1\nMAIL_PASSWORD="x y"\n# c\n')
    monkeypatch.setenv("PORT", "9")
    monkeypatch.setenv("MAIL_USER", "")
    monkeypatch.delenv("MAIL_PASSWORD", raising=False)
    assert load_env_file(str(f))
    import os
    assert (os.environ["PORT"], os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"]) == ("9", "a@b.com", "x y")
