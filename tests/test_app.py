import json
from email.message import EmailMessage

import pytest

import notify
from app import create_app
from assistant import PROMPT_VERSION, normalize_triage
from config import MailSettings, Settings
from mail import build_reply, extract_body, parse_message
from ollama_client import parse_json_reply
from store import Store


def ago(**kw):
    import datetime as _dt
    from email.utils import format_datetime
    return format_datetime(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(**kw))


def ago_iso(**kw):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kw)).isoformat()


def raw_email(subject="Need a quote", body="Can you quote 3 units by Friday?",
              mid="<abc@client.com>", html=None, date=None):
    m = EmailMessage()
    m["From"] = "Jane Client <Jane@Client.com>"
    m["To"] = "owner@datum.test"
    m["Subject"] = subject
    # 30 hours old: past the 24h reminder line, inside the 48h alert window.
    m["Date"] = date or ago(hours=30)
    m["Message-ID"] = mid
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    return m.as_bytes()


class FakeLLM:
    model = "fake:1b"

    def list_models(self):
        return ["fake:1b", "other:2b"]

    def with_model(self, model):
        other = FakeLLM(dict(self.triage), self.draft)
        other.model = model
        return other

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

    def chat(self, messages, json_mode=False, stats=None, **kw):
        if stats is not None:
            stats.update(model=self.model, tokens_in=120, tokens_out=40, tok_per_s=50.0)
        if json_mode:
            return json.dumps(self.chat_json(messages))
        return self.draft

    def reachable(self):
        return True


class FakeMail:
    def __init__(self, raws, folders=None, sent=None):
        self.raws = raws                  # INBOX
        self.folders = folders or {}      # other folder name -> raws, or an Exception
        self.sent = sent or []
        self.drafts = []

    def fetch_recent(self, skip=None, folder="INBOX"):
        raws = self.raws if folder == "INBOX" else self.folders.get(folder, [])
        if isinstance(raws, Exception):
            raise raws
        items = [parse_message(f"{folder}-{i}", r, folder) for i, r in enumerate(raws)]
        return [i for i in items if i.message_id not in (skip or set())]

    def fetch_sent(self):
        return list(self.sent)

    history = ()
    raw_by_uid = {}

    def fetch_history(self, skip, folder, limit=100, include_recent=False):
        items = [parse_message(f"{folder}-h{i}", r, folder) for i, r in enumerate(self.history)]
        return [i for i in items if i.message_id not in skip][:limit]

    def fetch_raw(self, folder, uid, message_id=""):
        return self.raw_by_uid[uid]

    def save_draft(self, original, body):
        self.drafts.append((original["subject"], body))


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: sent.append(a) or True)
    settings = Settings(db_path=str(tmp_path / "t.db"), ntfy_url="https://ntfy.example/x", notify_details=True,
                        mail=MailSettings(host="imap.test", user="u", password="p"))
    store = Store(settings.db_path)
    mail = FakeMail([raw_email()])
    llm = FakeLLM()
    app = create_app(settings, store, mail, llm, start_poller=False)
    app.config["TESTING"] = True
    return app, store, mail, llm, sent


def test_parse_message_and_html_fallback():
    item = parse_message("7", raw_email(date="Fri, 11 Dec 2026 09:30:00 -0500"))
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
                 "needs_reply": True, "action_items": ["Call back"], "due_date": None,
                 "reply_options": [], "specs": [], "version": PROMPT_VERSION}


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
    assert [a for a in sent if "Good morning" not in a[1]] == []   # the digest may be due today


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
    assert "Need a quote" not in c.get("/inbox?view=all").get_data(as_text=True)
    assert "Send quote" not in c.get("/tasks").get_data(as_text=True)
    assert c.get("/healthz").get_json()["ok"] is True
    assert json.loads(c.get("/manifest.webmanifest").get_data())["display"] == "standalone"


def test_basic_auth(tmp_path):
    s = Settings(db_path=str(tmp_path / "a.db"), auth_user="tj", auth_password="pw")
    app = create_app(s, Store(s.db_path), FakeMail([]), FakeLLM(), start_poller=False)
    c = app.test_client()
    assert c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/manifest.webmanifest").status_code == 200   # phones fetch it without the login
    import base64
    ok = {"Authorization": "Basic " + base64.b64encode(b"tj:pw").decode()}
    assert c.get("/", headers=ok).status_code == 200


def test_html_is_escaped(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(subject="<script>alert(1)</script>", mid="<x@y>")]
    app.config["POLLER"].sync_once()
    page = app.test_client().get("/inbox?view=all").get_data(as_text=True)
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


# --- phase 1 --------------------------------------------------------------
import datetime as dt
import sqlite3

from app import safe_next, snooze_until
from assistant import DEFAULT_REPLY_OPTIONS
from mail import parse_sent_headers
from poller import build_digest
from store import norm_subject


def sent_raw(subject="Re: Need a quote", to="jane@client.com", in_reply_to="<abc@client.com>",
             date=None):
    m = EmailMessage()
    m["From"] = "owner@datum.test"
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = date or ago(hours=1)
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m.set_content("ok")
    return m.as_bytes()


def test_old_database_is_upgraded(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE emails (id INTEGER PRIMARY KEY, message_id TEXT UNIQUE NOT NULL, "
                "subject TEXT, received_at TEXT, status TEXT DEFAULT 'open', action_items TEXT)")
    con.execute("INSERT INTO emails (message_id, subject) VALUES ('<o@x>', 'old')")
    con.commit(); con.close()
    store = Store(str(db))
    row = store._rows("SELECT * FROM emails")[0]
    assert row["folder"] == "INBOX" and row["reply_options"] == [] and row["replied_at"] is None


def test_reply_in_sent_folder_closes_email_once(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.sync_once()
    eid = store.inbox()[0]["id"]
    mail.sent = [parse_sent_headers(sent_raw())]
    poller.sync_once()
    row = store.get(eid)
    assert row["status"] == "done" and row["replied_at"] > row["received_at"]
    assert store.waiting() == []
    # Reopened by hand: stays open even though the sent reply is still there.
    store.set_status(eid, "open")
    poller.sync_once()
    assert store.get(eid)["status"] == "open"


def test_reply_matched_by_subject_when_headers_missing(ctx):
    app, store, mail, llm, sent = ctx
    mail.sent = [parse_sent_headers(sent_raw(subject="RE: need a quote", in_reply_to=None))]
    app.config["POLLER"].sync_once()
    assert store.inbox("done")[0]["subject"] == "Need a quote"


def test_sent_before_email_arrived_does_not_count(ctx):
    app, store, mail, llm, sent = ctx
    mail.sent = [parse_sent_headers(sent_raw(in_reply_to=None, date=ago(days=3)))]
    app.config["POLLER"].sync_once()
    assert store.inbox("done") == []


def test_other_folders_synced_and_missing_folder_not_fatal(ctx):
    app, store, mail, llm, sent = ctx
    app.config["SETTINGS"].mail.folders = ("INBOX", "Newsletter", "Gone")
    mail.folders = {"Newsletter": [raw_email("Weekly news", mid="<n@x>")],
                    "Gone": RuntimeError("No folder named 'Gone'")}
    r = app.config["POLLER"].sync_once()
    assert r["ok"] and r["fetched"] == 2 and "Gone" in r["message"]
    folders = {e["subject"]: e["folder"] for e in store.inbox()}
    assert folders == {"Need a quote": "INBOX", "Weekly news": "Newsletter"}


def test_inbox_failure_is_reported(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = RuntimeError("login refused")
    r = app.config["POLLER"].sync_once()
    assert not r["ok"] and "login refused" in r["message"]


def test_snooze_and_wake(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.sync_once()
    eid = store.inbox()[0]["id"]
    store.snooze(eid, dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3))
    assert store.waiting() == [] and len(store.inbox("snoozed")) == 1
    sent.clear()
    poller.sync_once(now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=4))
    assert store.get(eid)["status"] == "open"
    # Back from snooze and still owed: it gets one fresh reminder.
    assert [a[1] for a in sent if a[1].startswith("Still waiting")] == ["Still waiting on you: Jane Client"]


def test_snooze_times():
    fri = dt.datetime(2026, 12, 18, 16, 0).astimezone()
    assert snooze_until("later", fri) == fri + dt.timedelta(hours=3)
    assert snooze_until("tomorrow", fri).strftime("%a %H:%M") == "Sat 08:00"
    assert snooze_until("monday", fri).strftime("%Y-%m-%d %H:%M") == "2026-12-21 08:00"


def test_digest_once_per_weekday_morning(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    local = lambda y, mo, d, h, mi: dt.datetime(y, mo, d, h, mi).astimezone()
    poller.sync_once(local(2026, 12, 13, 6, 0))     # a Sunday, so the sync itself sends no digest
    sent.clear()
    assert not poller.maybe_send_digest(local(2026, 12, 14, 7, 0))    # Monday, too early
    assert poller.maybe_send_digest(local(2026, 12, 14, 7, 35))       # Monday 7:35
    assert not poller.maybe_send_digest(local(2026, 12, 14, 9, 0))    # already sent today
    assert not poller.maybe_send_digest(local(2026, 12, 19, 8, 0))    # Saturday
    assert len(sent) == 1 and "1 waiting on you" in sent[0][1] and "Jane Client" in sent[0][2]


def test_digest_text_when_nothing_waiting(tmp_path):
    title, body = build_digest(Store(str(tmp_path / "d.db")), dt.datetime.now().astimezone())
    assert "nobody is waiting" in title and "0 new" in body


def test_reply_options_and_today_and_email_pages(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage["reply_options"] = ["Yes, send the quote", "Ask which model", "Decline", "extra"]
    app.config["POLLER"].sync_once()
    row = store.inbox()[0]
    assert row["reply_options"] == ["Yes, send the quote", "Ask which model", "Decline"]
    c = app.test_client()
    today = c.get("/").get_data(as_text=True)
    assert "waiting on you" in today and "Need a quote" in today
    page = c.get(f"/email/{row['id']}").get_data(as_text=True)
    assert 'data-idea="Ask which model"' in page and "Snooze" in page


def test_default_reply_options_for_older_emails(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    page = app.test_client().get(f"/email/{store.inbox()[0]['id']}").get_data(as_text=True)
    assert f'data-idea="{DEFAULT_REPLY_OPTIONS[0]}"' in page


def test_snooze_route_and_reply_options_dropped_when_no_reply_needed(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"]
    c = app.test_client()
    c.post(f"/email/{eid}/snooze", data={"until": "later"})
    assert store.get(eid)["status"] == "snoozed"
    assert "back " in c.get("/inbox?view=snoozed").get_data(as_text=True)
    assert normalize_triage({"needs_reply": False, "reply_options": ["x"]})["reply_options"] == []


def test_helpers():
    assert norm_subject("RE: Fwd:  Need a quote") == "need a quote"
    assert safe_next("/inbox?view=all") == "/inbox?view=all"
    assert safe_next("//evil.example") == "" and safe_next("https://evil.example") == ""


class FakeIMAP:
    """Just enough of imaplib.IMAP4_SSL for MailClient."""
    def __init__(self, folders):
        self.folders = folders  # name -> list of raw messages
        self.selected = None
        self.appended = []

    def login(self, u, p):
        return "OK", [b"ok"]

    def select(self, name, readonly=False):
        name = name.strip('"')
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def uid(self, cmd, *args):
        msgs = self.folders[self.selected]
        if cmd == "search":
            return "OK", [" ".join(str(i + 1) for i in range(len(msgs))).encode()]
        uids, spec = args
        out = []
        for u in uids.split(","):
            raw = msgs[int(u) - 1]
            out += [(f"{u} (UID {u} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        return "OK", out

    def append(self, folder, flags, date, raw):
        self.appended.append(folder)
        return "OK", [b"done"]

    def logout(self):
        pass


def test_mail_client_against_fake_imap():
    from mail import MailClient
    box = FakeIMAP({"INBOX": [raw_email()], "Sent": [sent_raw(), sent_raw(subject="Other")],
                    "Drafts": []})
    mc = MailClient(MailSettings(host="h", user="u", password="p"), imap_factory=lambda h, p: box)
    items = mc.fetch_recent(set(), "INBOX")
    assert [i.subject for i in items] == ["Need a quote"] and items[0].folder == "INBOX"
    assert mc.fetch_recent({"<abc@client.com>"}, "INBOX") == []
    sent = mc.fetch_sent()
    assert len(sent) == 2 and "<abc@client.com>" in sent[0]["ids"] and "jane@client.com" in sent[0]["to"]
    with pytest.raises(RuntimeError):
        mc.fetch_recent(set(), "Missing")
    mc.save_draft({"subject": "Need a quote", "sender_email": "jane@client.com"}, "Hi")
    assert box.appended == ["Drafts"]


def test_old_mail_arrives_quietly(ctx):
    """A first sync reading back a month must not push a burst of old alerts."""
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email("Old quote", mid="<old@x>", date=ago(days=10)),
                 raw_email("Ancient", mid="<anc@x>", date=ago(days=25))]
    app.config["POLLER"].sync_once()
    assert len(store.inbox()) == 2
    assert [a for a in sent if a[1].startswith("[")] == []           # no new-mail alerts
    reminders = [a[1] for a in sent if a[1].startswith("Still waiting")]
    assert len(reminders) == 1                                        # 10-day one only; 25-day is past the cap
    assert len(store.waiting()) == 2                                  # both still shown as owed


# --- AI quality log -------------------------------------------------------
from ai_report import format_report


def test_ai_log_records_triage_and_draft_with_flags(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage["priority"] = "CRITICAL"          # invalid -> flagged
    llm.draft = "Here is a draft:\nThanks Jane."   # chatter -> flagged
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"]
    c = app.test_client()
    c.post(f"/email/{eid}/draft", data={"instructions": "say yes"})
    c.post(f"/email/{eid}/draft/save", data={"body": "Thanks Jane, we can do it by Wednesday."})
    rows = store.ai_log()
    assert [r["kind"] for r in rows] == ["draft", "triage"]
    draft, tri = rows
    assert any("invalid priority" in f for f in tri["flags"]) and any("3 reply ideas" in f for f in tri["flags"])
    assert tri["tokens_out"] == 40 and tri["model"] == "fake:1b" and tri["parsed"]["priority"] == "normal"
    assert any("chatter" in f for f in draft["flags"]) and draft["instructions"].startswith("say yes")
    assert draft["outcome"].startswith("saved to Drafts,") and "% edited" in draft["outcome"]
    report = c.get("/ai-log.txt").get_data(as_text=True)
    assert "#1 TRIAGE" in report and "invalid priority" in report and "Instructions: say yes" in report
    assert "Email text: Can you quote" in report
    assert "Email text:" not in c.get("/ai-log.txt?email=0").get_data(as_text=True)
    page = c.get("/ai-log").get_data(as_text=True)
    assert "Copy for Claude" in page and "flagged: 2" in page


def test_ai_log_records_failures(ctx):
    app, store, mail, llm, sent = ctx
    llm.chat_json = lambda m: (_ for _ in ()).throw(RuntimeError("Could not reach Ollama"))
    app.config["POLLER"].sync_once()
    row = store.ai_log()[0]
    assert row["error"] and "Could not reach Ollama" in row["error"]
    assert "failed: 1" in format_report(store.ai_log())


def test_copied_draft_outcome(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"]
    c = app.test_client()
    c.post(f"/email/{eid}/draft", data={})
    assert c.post(f"/email/{eid}/draft/copied", data={"body": llm.draft}).status_code == 204
    assert store.ai_log()[0]["outcome"] == "copied, unchanged"


def test_ai_log_is_trimmed(tmp_path):
    import store as store_mod
    st = Store(str(tmp_path / "t.db"))
    for i in range(store_mod.AI_LOG_KEEP + 5):
        st.log_ai("triage", {"id": 1, "subject": "s"}, {}, 0.1)
    assert len(st.ai_log(1000)) == store_mod.AI_LOG_KEEP


def test_model_test_run_logs_without_changing_emails(ctx):
    import ai_test
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(), raw_email("FYI", mid="<fyi@x>")]
    app.config["POLLER"].sync_once()
    before = {e["id"]: (e["summary"], e["draft"]) for e in store.inbox()}
    n_before = len(store.ai_log())
    llm.triage["summary"] = "A different summary from the test"
    record = lambda **kw: store.log_ai(model="x", **kw)
    msg = ai_test.run_test(store, llm.with_model("other:2b"), app.config["SETTINGS"], record, count=5)
    assert "Tested other:2b on 2 emails" in msg
    rows = store.ai_log(50)[: len(store.ai_log(50)) - n_before]
    assert sorted(r["kind"] for r in rows) == ["test draft", "test draft", "test summary", "test summary"]
    assert {r["model"] for r in rows} == {"other:2b"}
    assert {e["id"]: (e["summary"], e["draft"]) for e in store.inbox()} == before  # untouched
    report = format_report(store.ai_log(50))
    assert "Model: fake:1b" in report and "Model: other:2b" in report   # one line per model


def test_model_test_route_and_page(ctx):
    import time, ai_test
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    c = app.test_client()
    page = c.get("/ai-log").get_data(as_text=True)
    assert "Run test" in page and 'value="other:2b"' in page and "(in use)" in page
    c.post("/ai-log/test", data={"model": "other:2b", "count": "3"})
    for _ in range(50):
        if not ai_test.is_running():
            break
        time.sleep(0.05)
    assert "Tested other:2b" in store.get_kv(ai_test.STATUS_KEY)
    assert any(r["kind"] == "test summary" for r in store.ai_log())


# --- prompt fixes from the first real log, and the reorganized pages -------
from assistant import PROMPT_VERSION, clean_draft
from config import business_context, signature


def test_clean_draft_removes_model_signoffs_and_chatter():
    assert clean_draft("Dear Jesse,\n\nThanks.\n\nBest regards,\n[Your Name]") == "Dear Jesse,\n\nThanks."
    assert clean_draft("Hi Chroe,\n\nSoon.\n\nBest regards,\nTJ Allen\nDatum Laboratories") == "Hi Chroe,\n\nSoon."
    assert clean_draft("Here is a draft reply:\n\nHi Lang,\n\nThanks.\n\nBest regards,\nThomas") == "Hi Lang,\n\nThanks."
    assert clean_draft("Hi Nora,\n\nThanks for reaching out.\n[Your Name]") == "Hi Nora,\n\nThanks for reaching out."
    body = "Hi Wanda,\n\nThanks again for the link, it helps."
    assert clean_draft(body) == body


def test_draft_gets_configured_signature_once(ctx):
    app, store, mail, llm, sent = ctx
    app.config["SETTINGS"].signature = "Best regards,\nTJ Allen\nDatum Labs"
    llm.draft = "Hi Jane,\n\nYes, we can.\n\nBest regards,\n[Your Name]"
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"]
    app.test_client().post(f"/email/{eid}/draft", data={})
    assert store.get(eid)["draft"] == "Hi Jane,\n\nYes, we can.\n\nBest regards,\nTJ Allen\nDatum Labs"
    assert any("sign-off" in f for f in store.ai_log()[0]["flags"])


def test_business_context_and_signature_settings():
    assert business_context("", "Datum Labs is a ... We serve ...") == ""
    assert business_context("TJ Allen", "We make custom parts.") == "The owner is TJ Allen. We make custom parts."
    assert signature("", "TJ Allen") == "Best regards,\nTJ Allen"
    assert signature("Thanks,\\nTJ", "TJ Allen") == "Thanks,\nTJ"


def test_open_emails_resummarized_after_prompt_change_without_new_alerts(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.sync_once()
    eid = store.inbox()[0]["id"]
    store._exec("UPDATE emails SET triage_version=1, summary='old summary', reminded=1 WHERE id=?", (eid,))
    done_id = store.add_email(parse_message("9", raw_email("Finished", mid="<f@x>")))
    store.set_triage(done_id, {"summary": "old", "version": 1}); store.set_status(done_id, "done")
    sent.clear()
    llm.triage["summary"] = "New and better summary"
    poller.sync_once()
    assert store.get(eid)["summary"] == "New and better summary"
    assert store.get(eid)["triage_version"] == PROMPT_VERSION
    assert store.get(done_id)["summary"] == "old"           # done emails are left alone
    assert sent == []                                       # no repeat alerts


def test_cold_outreach_kept_out_of_needs_you_and_folded_in_all(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(), raw_email("We sell cables", mid="<pitch@x>")]
    answers = iter([dict(llm.triage), {"summary": "Cable vendor pitch.", "priority": "low",
                    "category": "cold outreach", "needs_reply": False, "action_items": []}])
    llm.chat_json = lambda m: next(answers)
    app.config["POLLER"].sync_once()
    c = app.test_client()
    needs = c.get("/inbox").get_data(as_text=True)
    assert "Need a quote" in needs and "We sell cables" not in needs
    every = c.get("/inbox?view=all").get_data(as_text=True)
    assert "Waiting for your reply" in every and "sales pitches · 1" in every
    assert every.index("Need a quote") < every.index("We sell cables")


def test_layout_nav_header_and_email_page(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    c = app.test_client()
    today = c.get("/").get_data(as_text=True)
    assert 'aria-label="Check for new mail now"' in today          # refresh lives in the header
    assert today.count('<nav class="bottom">') == 1 and "Sync</button>" not in today
    page = c.get(f"/email/{store.inbox()[0]['id']}").get_data(as_text=True)
    order = [page.index(x) for x in ('id="summary-text"', 'id="draft"', "Original email", 'class="actionbar"')]
    assert order == sorted(order)
    assert "Snooze…" in page and "✓ Done" in page


# --- Guardrails from the second model log ---
from assistant import apply_rules, clean_draft, draft_flags, guard_facts


def test_guard_facts_replaces_made_up_prices_and_timescales():
    draft = ("We estimate around 4-6 weeks. A rough estimate of $2,500 for the prototype "
             "and $1,500 each for copies. Production starts from 10 days.")
    text, flags = guard_facts(draft, "Production starts from 10 days.", "")
    assert "$2,500" not in text and "$1,500" not in text and "4-6 weeks" not in text
    assert "[price] for the prototype" in text and "[timeline]" in text
    assert "10 days" in text           # it was in the email
    assert len(flags) == 3


def test_guard_facts_keeps_figures_the_owner_gave():
    text, flags = guard_facts("Quote is $450, ready in two weeks.", "email body",
                              "quote $450, ready in two weeks")
    assert text == "Quote is $450, ready in two weeks." and flags == []


def test_draft_flags_attachment_and_invented_progress():
    flags = draft_flags("Please find it attached. We're moving forward with production.")
    assert any("attached" in f for f in flags)
    assert any("progress" in f for f in flags)


def test_clean_draft_drops_trailing_company_line():
    out = clean_draft("Hi Cory,\n\nLooking forward to hearing back from you.\n\n Datum Labs",
                      "Best regards,\nTJ Allen\nDatum Labs")
    assert out.endswith("hearing back from you.")


def test_opt_out_from_stranger_is_cold_outreach():
    model = {"summary": "x", "priority": "high", "category": "quote/sales", "needs_reply": True,
             "action_items": ["a"], "reply_options": ["b"]}
    body = "Would that be useful? This is a commercial follow-up. To stop receiving these emails, reply unsubscribe."
    forced = apply_rules(model, {"body": body, "known_contact": False})
    assert forced["category"] == "cold outreach" and forced["priority"] == "low"
    assert not forced["needs_reply"] and forced["reply_options"] == []
    # Someone you have written to keeps the model's judgement, and so does "unknown history".
    assert apply_rules(model, {"body": body, "known_contact": True})["priority"] == "high"
    assert apply_rules(model, {"body": body, "known_contact": None})["priority"] == "high"


def test_chinese_and_fullwidth_reply_prefixes():
    assert norm_subject("回复：Setpoint — PCB assembly") == "setpoint — pcb assembly"
    assert norm_subject("答复: Re：Quote") == "quote"


def test_contacts_from_sent_folder_give_history(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.sync_once()
    eid = store.inbox()[0]["id"]
    assert store.get(eid)["known_contact"] is None          # Sent folder not seen yet
    mail.sent = [parse_sent_headers(sent_raw(subject="Other", to="someone@else.com", in_reply_to=""))]
    poller.sync_once()
    assert store.get(eid)["known_contact"] is False
    mail.sent.append(parse_sent_headers(sent_raw(subject="Unrelated", to="jane@client.com", in_reply_to="")))
    poller.sync_once()
    assert store.get(eid)["known_contact"] is True


def test_follow_up_in_same_thread_closes_older_one(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    mail.raws = [raw_email(subject="replacement part", mid="<a@x>", date=ago(days=5)),
                 raw_email(subject="Re: replacement part", mid="<b@x>", date=ago(days=1)),
                 raw_email(subject="Different thing", mid="<c@x>", date=ago(days=3))]
    poller.sync_once()
    open_ids = {r["message_id"] for r in store.inbox()}
    assert open_ids == {"<b@x>", "<c@x>"}
    old = [r for r in store.inbox("done") if r["message_id"] == "<a@x>"][0]
    # Reopened by hand: stays open.
    store.set_status(old["id"], "open")
    poller.sync_once()
    assert store.get(old["id"])["status"] == "open"


def test_draft_flags_name_only_ending_and_more_invented_progress():
    flags = draft_flags("Hi Chroe,\n\nI've been working on the model.\n\nTJ Allen\nDatum Labs")
    assert any("sign-off" in f for f in flags)
    assert any("progress" in f for f in flags)
    assert not any("sign-off" in f for f in draft_flags("Hi Jo,\n\nThanks for the photos."))


def test_rule_flag_only_when_the_model_actually_disagreed(tmp_path):
    from assistant import triage
    body = "A commercial follow-up. To stop receiving these emails, reply unsubscribe."
    row = {"id": 1, "subject": "x", "sender_email": "k@x.com", "body": body, "known_contact": False}
    for model_says, expect_flag in (({"priority": "low", "category": "cold outreach", "needs_reply": False}, False),
                                    ({"priority": "high", "category": "quote/sales", "needs_reply": True}, True)):
        llm = FakeLLM(); llm.triage.update(model_says); logged = []
        out = triage(llm, row, "", record=lambda **k: logged.append(k))
        assert out["category"] == "cold outreach"
        assert any("overruled" in f for f in logged[0]["flags"]) == expect_flag


def test_all_mail_lists_everything_searches_and_serves_text(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(subject="Center caps", mid="<1@x>", body="Four chrome caps please"),
                 raw_email(subject="Probe cables", mid="<2@x>", body="We make harnesses")]
    app.config["POLLER"].sync_once()
    done_id = store.all_mail("harnesses")[0]["id"]
    store.set_status(done_id, "done")
    c = app.test_client()
    page = c.get("/inbox?view=mail").get_data(as_text=True)
    assert "Center caps" in page and "Probe cables" in page and "✓ done" in page
    page = c.get("/inbox?view=mail&q=chrome").get_data(as_text=True)
    assert "Center caps" in page and "Probe cables" not in page
    txt = c.get(f"/email/{done_id}.txt")
    assert txt.mimetype == "text/plain" and "Subject: Probe cables" in txt.get_data(as_text=True)
    assert "We make harnesses" in txt.get_data(as_text=True)



def test_private_alerts_carry_no_client_details(ctx):
    app, store, mail, llm, sent = ctx
    app.config["SETTINGS"].notify_details = False
    poller = app.config["POLLER"]
    poller.sync_once(dt.datetime(2026, 12, 13, 6, 0).astimezone())   # Sunday: no digest
    store.set_triage(store.inbox()[0]["id"], {**llm.triage, "version": PROMPT_VERSION})
    poller.remind_overdue()
    title, body = build_digest(store, dt.datetime(2026, 12, 14, 8, 0).astimezone(), details=False)
    texts = [a[1] + " " + a[2] for a in sent] + [title + " " + body]
    assert sent and all("Jane" not in t and "quote" not in t.lower().replace("quote/sales", "") for t in texts)
    assert any("waiting on you" in t for t in texts)



def raw_with_photo(mid="<photo@x>"):
    m = EmailMessage()
    m["From"] = "Chroe <chroe@x.com>"; m["To"] = "owner@datum.test"
    m["Subject"] = "Part quote (2 photos)"; m["Date"] = ago(hours=30); m["Message-ID"] = mid
    m.set_content("Photos attached.")
    m.add_attachment(b"\x89PNG\r\n\x1a\nfakepng", maintype="image", subtype="png", filename="cap.png")
    m.add_attachment(b"%PDF-1.4 drawing", maintype="application", subtype="pdf", filename="drawing.pdf")
    m.add_attachment(b"<script>alert(1)</script>", maintype="text", subtype="html", filename="evil.html")
    return m.as_bytes()


def test_attachments_listed_shown_and_served_safely(ctx, tmp_path):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_with_photo()]
    app.config["POLLER"].sync_once()
    row = store.inbox()[0]
    assert [a["name"] for a in row["attachments"]] == ["cap.png", "drawing.pdf", "evil.html"]
    mail.raw_by_uid = {row["uid"]: raw_with_photo()}
    c = app.test_client()
    page = c.get(f"/email/{row['id']}").get_data(as_text=True)
    assert "3 attachments" in page and "<img" in page and "drawing.pdf" in page
    img = c.get(f"/email/{row['id']}/file/{row['attachments'][0]['i']}")
    assert img.mimetype == "image/png" and img.data.startswith(b"\x89PNG")
    html = c.get(f"/email/{row['id']}/file/{row['attachments'][2]['i']}")
    assert html.mimetype == "application/octet-stream" and "attachment" in html.headers["Content-Disposition"]
    assert html.headers["X-Content-Type-Options"] == "nosniff"
    # Served from the disk cache afterwards, even if Zoho can't be reached.
    mail.raw_by_uid = {}
    assert c.get(f"/email/{row['id']}/file/{row['attachments'][1]['i']}").status_code == 200


def test_older_emails_get_their_attachments_checked_on_open(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    row = store.inbox()[0]
    store._exec("UPDATE emails SET attachments=NULL WHERE id=?", (row["id"],))
    assert store.get(row["id"])["attachments"] is None
    mail.raw_by_uid = {row["uid"]: raw_with_photo(mid=row["message_id"])}
    assert "3 attachments" in app.test_client().get(f"/email/{row['id']}").get_data(as_text=True)
    assert len(store.get(row["id"])["attachments"]) == 3


def test_history_import_fills_all_mail_quietly(ctx):
    app, store, mail, llm, sent = ctx
    mail.history = [raw_email(subject=f"Old order {i}", mid=f"<old{i}@x>", date=ago(days=90 + i)) for i in range(3)]
    poller = app.config["POLLER"]
    poller.sync_once()
    sent.clear()
    olds = store.all_mail("Old order")
    assert len(olds) == 3 and all(r["status"] == "done" and r["history"] and not r["summary"] for r in olds)
    assert store.untriaged(version=PROMPT_VERSION) == []         # no AI spent on old mail
    assert all("Old order" not in r["subject"] for r in store.inbox())
    poller.sync_once()
    assert len(store.all_mail("Old order")) == 3 and not [a for a in sent if "Old order" in a[1]]
    page = app.test_client().get("/inbox?view=mail&q=Old").get_data(as_text=True)
    assert "Older email, not summarized" in page and "✨ Summarize" in page


def test_mail_client_history_skips_known(tmp_path):
    from mail import MailClient
    box = FakeIMAP({"Archive": [raw_email(mid="<a@x>"), raw_email(mid="<b@x>", subject="Second")]})
    mc = MailClient(MailSettings(host="h", user="u", password="p", history_days=365, lookback_days=30),
                    imap_factory=lambda h, p: box)
    items = mc.fetch_history({"<a@x>"}, "Archive")
    assert [i.message_id for i in items] == ["<b@x>"]


def test_made_up_dates_become_blanks_unless_given():
    text, flags = guard_facts("We aim to get your quote back by Friday. Ships on Dec 20th.", "email", "")
    assert text == "We aim to get your quote back [date]. Ships [date]." and len(flags) == 2
    assert guard_facts("Ready by Friday.", "email", "say ready by Friday")[0] == "Ready by Friday."


def test_pitch_has_no_due_date_and_ideas_are_from_our_side():
    t = normalize_triage({"summary": "x", "priority": "low", "category": "cold outreach", "due_date": "2026-12-16"})
    assert t["due_date"] is None
    t = normalize_triage({"summary": "x", "needs_reply": True, "category": "quote/sales",
                          "reply_options": ["Please send your quote by Friday.", "Ask for the insertion depth",
                                            "Quote $40 each"]})
    assert t["reply_options"] == ["Ask for the insertion depth"]


def test_comma_joined_ideas_and_todos_are_split():
    t = normalize_triage({"summary": "x", "needs_reply": True, "category": "quote/sales",
                          "action_items": "Send Wanda a quote update, Ask Wanda for more info",
                          "reply_options": ["Give a status update, Provide a date for completion, Ask for her part"]})
    assert t["action_items"] == ["Send Wanda a quote update", "Ask Wanda for more info"]
    assert t["reply_options"] == ["Give a status update", "Provide a date for completion", "Ask for her part"]
    assert normalize_triage({"summary": "x", "action_items": ["Make 4 caps, possibly more"]})["action_items"] == \
        ["Make 4 caps, possibly more"]


def test_copy_buttons_are_not_blocked(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    page = app.test_client().get(f"/email/{store.inbox()[0]['id']}").get_data(as_text=True)
    assert 'data-copy="full-email"' in page and "stopPropagation()\">" not in page


def test_friendly_names_dates_and_waits(ctx):
    from poller import wait_text
    now = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc)
    assert wait_text("2026-12-14T11:20:00+00:00", now) == "40 min"
    assert wait_text("2026-12-14T07:00:00+00:00", now) == "5h"
    assert wait_text("2026-12-13T10:00:00+00:00", now) == "1 day"
    assert wait_text("2026-11-24T10:00:00+00:00", now) == "20 days"
    app = ctx[0]
    who = app.jinja_env.filters["who"]
    assert who({"sender_name": "~wanda", "sender_email": "w@x.com"}) == "Wanda"
    assert who({"sender_name": "", "sender_email": "jane.doe@x.com"}) == "Jane doe"
    assert who({"sender_name": "Cory McHattie"}) == "Cory McHattie"
    day = app.jinja_env.filters["day"]
    today = dt.datetime.now().astimezone().date()
    assert day(today.isoformat()) == "today" and day((today + dt.timedelta(days=1)).isoformat()) == "tomorrow"
    assert day((today - dt.timedelta(days=3)).isoformat()).startswith("overdue")


# --- Jobs -----------------------------------------------------------------------
import jobs as jobs_mod


class RecordingLLM(FakeLLM):
    """Remembers the last draft request so tests can see what the model was told."""
    last_user = ""

    def chat(self, messages, json_mode=False, stats=None, **kw):
        if not json_mode:
            self.last_user = messages[-1]["content"]
        return super().chat(messages, json_mode, stats, **kw)


def test_quote_request_creates_a_job_and_follow_ups_join_it(ctx):
    app, store, mail, llm, sent = ctx
    mail.raws = [raw_email(subject="Quote request: Center caps", mid="<a@x>", date=ago(days=3))]
    poller = app.config["POLLER"]
    poller.sync_once()
    [job] = store.jobs()
    assert job["title"] == "Center caps" and job["stage"] == "quote requested"
    assert job["customer_email"] == "jane@client.com"
    # A reply in the same conversation joins the job.
    mail.raws.append(raw_email(subject="Re: Quote request: Center caps", mid="<b@x>", date=ago(days=2)))
    poller.sync_once()
    assert len(store.jobs()) == 1 and len(store.job_emails(job["id"])) == 2
    # Something else from the same customer, not a new request, joins their only open job.
    llm.triage.update(category="client", needs_reply=False, action_items=[])
    mail.raws.append(raw_email(subject="Different subject, same customer", mid="<c@x>", date=ago(days=1)))
    poller.sync_once()
    assert len(store.jobs()) == 1 and len(store.job_emails(job["id"])) == 3


def test_cold_outreach_and_history_never_become_jobs(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage.update(category="cold outreach", priority="low", needs_reply=False)
    mail.history = [raw_email(subject="Old quote", mid="<old@x>", date=ago(days=90))]
    app.config["POLLER"].sync_once()
    assert store.jobs() == []


def test_not_a_job_sticks_and_new_job_from_email(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"]
    [job] = store.jobs()
    c = app.test_client()
    # Rule it out: it leaves the job and isn't put back on the next sync.
    store.link_email(eid, None)
    c.post(f"/email/{eid}/job", data={"job": "none"})
    app.config["POLLER"].sync_once()
    assert store.get(eid)["job_id"] == -1
    # Make a fresh job from it by hand.
    r = c.post(f"/email/{eid}/job", data={"job": "new"})
    assert r.status_code == 302 and "/jobs/" in r.headers["Location"]
    assert store.get(eid)["job_id"] not in (None, -1, job["id"])


def test_stage_note_and_board_pages(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    c = app.test_client()
    c.post(f"/jobs/{job['id']}/stage", data={"stage": "modeling"})
    c.post(f"/jobs/{job['id']}/note", data={"note": "Model done, printing Thursday", "title": "Caps x3"})
    c.post(f"/jobs/{job['id']}/stage", data={"stage": "nonsense"})       # ignored
    j = store.get_job(job["id"])
    assert j["stage"] == "modeling" and j["note"] == "Model done, printing Thursday" and j["title"] == "Caps x3"
    assert [e["kind"] for e in store.job_events(job["id"])][:2] == ["note", "stage"]
    board = c.get("/jobs").get_data(as_text=True)
    assert "Modeling" in board and "Caps x3" in board and "printing Thursday" in board
    page = c.get(f"/jobs/{job['id']}").get_data(as_text=True)
    assert "Start printing" in page and "Draft a status update" in page
    email_page = c.get(f"/email/{store.inbox()[0]['id']}").get_data(as_text=True)
    assert "Caps x3" in email_page and 'data-has-facts="1"' in email_page


def test_status_update_is_written_from_the_job_facts(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "send", lambda *a, **k: True)
    settings = Settings(db_path=str(tmp_path / "t.db"), mail=MailSettings(host="h", user="u", password="p"))
    store = Store(settings.db_path)
    llm = RecordingLLM(draft="Hi Jane,\n\nThe caps print Thursday and ship Monday.")
    app = create_app(settings, store, FakeMail([raw_email()]), llm, start_poller=False)
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    store.set_job_stage(job["id"], "printing")
    store.set_job_note(job["id"], "Printing Thursday, ships Monday")
    r = app.test_client().post(f"/jobs/{job['id']}/update")
    assert r.status_code == 302 and "#draft" in r.headers["Location"]
    assert "Printing Thursday, ships Monday" in llm.last_user and "Stage: Printing" in llm.last_user
    draft = store.inbox()[0]["draft"]
    assert "Thursday" in draft and "[date]" not in draft      # a fact the owner gave: kept
    log = store.ai_log(1)[0]
    assert not any("progress" in f for f in log["flags"])


def test_without_job_facts_made_up_dates_still_blanked(ctx):
    text, flags = guard_facts("Ships by Friday.", "email", "")
    assert text == "Ships [date]."
    text, _ = guard_facts("Ships by Friday.", "email", "\nOwner's note on where it stands: ships by Friday")
    assert text == "Ships by Friday."


def test_stuck_jobs_on_today_and_digest(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    # While their email still needs a reply, that email is the reminder: no separate nudge.
    store._exec("UPDATE jobs SET stage_changed_at=? WHERE id=?", (ago_iso(days=3), job["id"]))
    assert jobs_mod.stuck_jobs(store) and jobs_mod.nudges(store) == []
    store.set_status(store.inbox()[0]["id"], "done")       # quote sent
    store.set_job_stage(job["id"], "quoted")
    store._exec("UPDATE jobs SET stage_changed_at=? WHERE id=?", (ago_iso(days=8), job["id"]))
    [stuck] = jobs_mod.nudges(store)
    assert "follow up" in stuck["stuck"]
    assert "Jobs that need a nudge" in app.test_client().get("/").get_data(as_text=True)
    title, body = build_digest(store, dt.datetime.now().astimezone(), details=False)
    assert "1 job need a nudge" in body and "Jane" not in body
    # Emailing the customer resets the clock.
    store.add_contacts([{"to": {"jane@client.com"}, "date": ago_iso(days=1)}])
    assert jobs_mod.nudges(store) == []


def test_specs_must_appear_in_the_email():
    from assistant import grounded_specs
    e = {"subject": "Cap", "body": "D-shaped opening 23.8125 mm wide, 4 pieces, Helo HE844L160 chrome"}
    assert grounded_specs(["23.8 mm wide", "4 pieces", "Helo HE844L160", "chrome finish", "12 mm deep",
                           "titanium alloy"], e) == ["23.8 mm wide", "4 pieces", "Helo HE844L160", "chrome finish"]


def test_job_title_from_subject():
    assert jobs_mod.job_title("Re: Quote request: D-shaped mezuzah cap") == "D-shaped mezuzah cap"
    assert jobs_mod.job_title("回复：Part quote — Personal Vehicle (6 photos)") == "Personal Vehicle (6 photos)"
    assert jobs_mod.job_title("") == "New job"


# --- Jobs: fixes from the review ------------------------------------------------
import datetime as _dt
import jobs as jobs_mod


def _iso(days=0):
    return (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).isoformat()


_N = [0]


def _put(store, subject="Quote request: Hinge", sender="bob@x.com", days=1, category="quote/sales",
         needs_reply=1, status="open", priority="normal", actions=("Send quote",), refs="", replied=None):
    _N[0] += 1
    mid = f"<m{_N[0]}@x>"
    store._exec("""INSERT INTO emails (message_id, subject, sender_name, sender_email, received_at, body, refs,
                   summary, priority, category, needs_reply, action_items, status, replied_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (mid, subject, "Bob", sender, _iso(days), "text", refs, "summary", priority, category,
                 needs_reply, json.dumps(list(actions)), status, replied))
    return store._rows("SELECT id FROM emails WHERE message_id=?", (mid,))[0]["id"], mid


def _store(tmp_path):
    s = Store(str(tmp_path / "j.db"))
    s.set_kv(jobs_mod.CUTOFF_KEY, _iso(30))   # pretend the board has existed for a month
    return s


def test_unrelated_and_older_mail_is_not_pulled_into_a_later_job(tmp_path):
    store = _store(tmp_path)
    billing, _ = _put(store, "Invoice question", category="billing", days=20)
    jobs_mod.assign_pending(store)
    assert store.get(billing)["job_id"] == 0            # decided once: not a job
    _put(store, "Quote request: Cap", days=1)
    jobs_mod.assign_pending(store)
    [job] = store.jobs()
    assert [e["subject"] for e in store.job_emails(job["id"])] == ["Quote request: Cap"]


def test_handled_or_old_mail_does_not_start_jobs(tmp_path):
    store = Store(str(tmp_path / "j.db"))               # first run: the cutoff is "now"
    _put(store, "Quote request: Done one", status="done", days=20)
    _put(store, "Quote request: Answered", days=10, replied=_iso(9))
    _put(store, "Quote request: Old FYI", days=12, needs_reply=0)
    _put(store, "Quote request: Still waiting", sender="cory@x.com", days=20)
    jobs_mod.assign_pending(store)
    assert [j["title"] for j in store.jobs()] == ["Still waiting"]   # a customer who really is waiting


def test_thanks_after_paid_joins_the_closed_job_and_opens_nothing(tmp_path):
    store = _store(tmp_path)
    _, mid = _put(store, "Quote request: Bracket", days=5)
    jobs_mod.assign_pending(store)
    [job] = store.jobs()
    store.set_job_stage(job["id"], "paid")
    thanks, _ = _put(store, "Re: Quote request: Bracket", category="client", needs_reply=0, refs=mid)
    other, _ = _put(store, "Thanks again!", category="client", needs_reply=1, days=0)
    jobs_mod.assign_pending(store)
    assert store.get(thanks)["job_id"] == job["id"] and store.get_job(job["id"])["stage"] == "paid"
    assert store.get(other)["job_id"] == 0 and store.jobs() == []


def test_courtesy_client_email_does_not_start_a_job(tmp_path):
    store = _store(tmp_path)
    eid, _ = _put(store, "Happy holidays", category="client", needs_reply=0, actions=())
    jobs_mod.assign_pending(store)
    assert store.jobs() == [] and store.get(eid)["job_id"] == 0


def test_no_sender_never_groups_into_one_job(tmp_path):
    store = _store(tmp_path)
    a, _ = _put(store, "Quote request: A", sender="")
    b, _ = _put(store, "Quote request: B", sender="")
    jobs_mod.assign_pending(store)
    assert store.jobs() == [] and store.get(a)["job_id"] == 0 and store.get(b)["job_id"] == 0
    assert store.open_jobs_for("") == []


def test_second_part_gets_its_own_job_and_replies_follow_their_thread(tmp_path):
    store = _store(tmp_path)
    _put(store, "Quote request: Hinge", days=5)
    jobs_mod.assign_pending(store)
    knob, knob_mid = _put(store, "Quote request: Knob", days=3)
    jobs_mod.assign_pending(store)
    jobs = {j["title"]: j for j in store.jobs()}
    assert set(jobs) == {"Hinge", "Knob"} and store.get(knob)["job_id"] == jobs["Knob"]["id"]
    store.set_job_stage(jobs["Hinge"]["id"], "quoted")            # Hinge is now the most recent
    reply, _ = _put(store, "Re: Quote request: Knob", category="client", days=1, refs=knob_mid)
    jobs_mod.assign_pending(store)
    assert store.get(reply)["job_id"] == jobs["Knob"]["id"]


def test_job_facts_do_not_vouch_for_timescales_or_prices():
    job = {"stage": "printing", "stage_changed_at": _iso(10), "note": "", "note_updated_at": None}
    shown, trusted = jobs_mod.facts_for_draft(job)
    assert "since" in shown and "10" not in trusted
    out, flags = guard_facts("Ready in 10 days, that's $10.", "email", trusted)
    assert out == "Ready in [timeline], that's [price]." and len(flags) == 2


def test_stale_note_is_not_used_after_a_stage_change():
    job = {"stage": "shipped", "stage_changed_at": _iso(0), "note": "printing Thursday",
           "note_updated_at": _iso(2)}
    assert not jobs_mod.note_is_current(job)
    assert "Thursday" not in jobs_mod.facts_for_draft(job)[0]
    job["note_updated_at"] = _iso(-0.001)
    assert jobs_mod.note_is_current(job) and "Thursday" in jobs_mod.facts_for_draft(job)[1]


def test_progress_claims_checked_against_the_job_stage():
    t = "Good news: we've finished printing your caps and they're on their way."
    assert any("progress" in f for f in draft_flags(t, job_stage="quote requested"))
    assert not any("progress" in f for f in draft_flags(t, job_stage="shipped"))
    assert not any("progress" in f for f in draft_flags("It will be a durable 3D printed plastic part.",
                                                         job_stage="quote requested"))


def test_attachment_claim_flagged_even_when_customer_sent_files():
    flags = draft_flags("I've attached photos of the finished caps.", owner_text="")
    assert any("attached" in f for f in flags)


def test_guard_catches_common_date_wording_and_keeps_owner_dates():
    for draft in ("It will ship next week.", "It should arrive tomorrow.", "Done in a week.",
                  "We expect delivery December 20."):
        out, flags = guard_facts(draft, "email text", "")
        assert flags and ("[date]" in out or "[timeline]" in out), draft
    assert guard_facts("We'll ship it on Friday.", "email", "ships Friday")[1] == []
    assert guard_facts("About two weeks left.", "email", "2 weeks left")[1] == []
    assert guard_facts("Thanks for writing today, have a great day.", "email", "")[1] == []


def test_specs_need_the_number_next_to_its_own_word():
    from assistant import grounded_specs
    e = {"subject": "x", "body": "Need 4 brackets, 12 mm thick. Material: PLA. Hole 0.5 mm, width 23,8 mm"}
    assert grounded_specs(["12 brackets", "4 mm thick", "Red PETG material", "4 brackets", "12 mm thick",
                           "PLA material", "0.50 mm hole", "23.8 mm width"], e) == \
        ["4 brackets", "12 mm thick", "PLA material", "0.50 mm hole", "23.8 mm width"]


def test_status_update_goes_to_the_customer_not_a_supplier(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    store.set_job_note(job["id"], "Printing now")
    vendor, _ = _put(store, "Parts for you", sender="sales@vendor.com", category="vendor", days=0)
    store.link_email(vendor, job["id"])
    store._exec("UPDATE emails SET status='done' WHERE sender_email='jane@client.com'")
    r = app.test_client().post(f"/jobs/{job['id']}/update")
    assert r.status_code == 302 and f"/email/{vendor}" not in r.headers["Location"]
    assert store.get(vendor)["draft"] in (None, "")


def test_new_job_by_hand_starts_today(ctx):
    app, store, mail, llm, sent = ctx
    llm.triage.update(category="vendor")
    mail.raws = [raw_email(subject="Old thing", mid="<old@x>", date=ago(days=40))]
    app.config["POLLER"].sync_once()
    eid = store.inbox()[0]["id"] if store.inbox() else store.all_mail()[0]["id"]
    app.test_client().post(f"/email/{eid}/job", data={"job": "new"})
    [job] = store.jobs()
    assert jobs_mod.stuck_reason(job) is None


# --- Quote calculator -------------------------------------------------------------
import pricing
from decimal import Decimal as D

RATES = {"material_per_g": "0.05", "print_per_hour": "2", "labor_per_hour": "60", "setup_fee": "5",
         "minimum": "25", "shipping": "8", "markup_pct": "20", "round_to": "1", "lead_time": "1–2 weeks"}


def test_quote_adds_up_and_lines_match_total():
    r = pricing.calculate(RATES, {"qty": "4", "grams": "30", "print_hours": "2.5", "design_hours": "1.5"})
    # cost: material 4*30*.05=6, print 4*2.5*2=20, design 90, setup 5 -> 121; *1.2 = 145.2 -> 146
    assert r["subtotal"] == D("146") and r["shipping"] == D("8") and r["total"] == D("154")
    assert sum(a for _, a in r["lines"]) == r["total"]
    assert [l for l, _ in r["lines"]] == ["Design and modeling", "Parts (4)", "Setup", "Shipping"]
    assert r["cost"] == D("121.00") and r["lead_time"] == "1–2 weeks"
    assert not any("Markup" in l for l, _ in r["lines"])      # the customer never sees the markup


def test_minimum_extras_shipping_override_and_cents():
    r = pricing.calculate({**RATES, "round_to": "0"}, {"qty": "1", "grams": "10", "extras": "Brass inserts: 4.50",
                                                       "shipping": "0"})
    # 10*.05*1.2=0.60 + setup 6.00 + inserts 4.50 = 11.10 -> minimum 25
    assert r["total"] == D("25.00") and r["shipping"] == D("0")
    assert ("Small-order minimum", D("13.90")) in r["lines"] and ("Brass inserts", D("4.50")) in r["lines"]
    assert sum(a for _, a in r["lines"]) == r["total"]


def test_bad_quote_input_is_refused_not_guessed():
    assert pricing.parse_quote({"qty": "2.5"})[1]
    assert pricing.parse_quote({"grams": "-3"})[1]
    assert pricing.parse_quote({"grams": "lots"})[1]
    assert pricing.parse_quote({"extras": "inserts"})[1]
    assert pricing.parse_rates({"material_per_g": "abc"})[1]
    assert pricing.parse_quote({"qty": "3", "grams": "$1,200.5", "extras": "Paint - 12"})[1] == []


def test_quote_email_is_written_from_the_numbers():
    r = pricing.calculate(RATES, {"qty": "4", "grams": "30", "print_hours": "2.5", "design_hours": "1.5"})
    text = pricing.quote_email({"title": "Center caps"}, r, True, "Wanda Roche", "Best regards,\nTJ")
    assert text.startswith("Hi Wanda,") and "Center caps" in text and "Total: $154" in text
    assert "- Shipping: $8" in text and "Lead time: 1–2 weeks" in text and text.endswith("TJ")
    short = pricing.quote_email({"title": "Cap"}, r, False, "", "")
    assert "Hi there," in short and "The total is $154 for 4 parts including shipping." in short


def test_quote_flow_in_the_app(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    c = app.test_client()
    assert b"Set prices" in c.get(f"/jobs/{job['id']}").data
    c.post("/prices", data=RATES)
    assert pricing.get_rates(store)["is_set"]
    form = {"qty": "4", "grams": "30", "print_hours": "2.5", "design_hours": "1.5", "itemize": "1"}
    assert c.post(f"/jobs/{job['id']}/quote/preview", data=form).get_json()["total"] == "$154"
    assert c.post(f"/jobs/{job['id']}/quote/preview", data={"qty": "x"}).get_json()["ok"] is False
    r = c.post(f"/jobs/{job['id']}/quote", data={**form, "action": "draft"})
    eid = store.job_emails(job["id"])[0]["id"]
    assert r.headers["Location"].endswith(f"/email/{eid}#draft")
    assert "Total: $154" in store.get(eid)["draft"]
    j = store.get_job(job["id"])
    assert j["latest_quote"]["total"] == "154.00" and j["stage"] == "quote requested"
    assert "$154" in c.get("/jobs").get_data(as_text=True)
    # Once it has gone out (Quoted), a status update may mention the price: it's a real fact.
    assert "Latest quote" not in jobs_mod.facts_for_draft(j)[1]
    store.set_job_stage(job["id"], "quoted")
    assert "Latest quote: $154" in jobs_mod.facts_for_draft(store.get_job(job["id"]))[1]


def test_zero_quote_is_not_saved(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    app.test_client().post(f"/jobs/{job['id']}/quote", data={"qty": "1", "action": "save"})
    assert store.quotes(job["id"]) == []


# --- Nightly backup -----------------------------------------------------------------
import backup as backup_mod
import gzip as _gzip
import sqlite3 as _sqlite3


def test_backup_is_a_working_copy_and_old_ones_are_pruned(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    store.set_kv("hello", "world")
    out = tmp_path / "bk"
    for i in range(4):
        backup_mod.make_backup(str(tmp_path / "b.db"), str(out), keep=2,
                               now=_dt.datetime(2026, 12, 10 + i, 2, 30))
    files = backup_mod.list_backups(str(out))
    assert len(files) == 2 and files[0].endswith("2026-12-13-0230.db.gz")
    raw = tmp_path / "restored.db"
    raw.write_bytes(_gzip.open(files[0]).read())
    assert _sqlite3.connect(raw).execute("SELECT value FROM kv WHERE key='hello'").fetchone()[0] == "world"


def test_backup_runs_once_a_day_after_its_time(ctx, tmp_path):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    local = _dt.datetime.now().astimezone()
    early = local.replace(hour=1, minute=0)
    late = local.replace(hour=3, minute=0)
    assert poller.maybe_backup(early)                                  # never backed up: catch up now
    assert poller.maybe_backup(early.replace(minute=30)) is None       # done since last night's 02:30
    first = poller.maybe_backup(late)                                  # today's 02:30 has passed
    assert first and store.get_kv("backup_last")
    assert poller.maybe_backup(late.replace(hour=4)) is None          # already done today
    c = app.test_client()
    assert "Backed up" in c.get("/").get_data(as_text=True)
    assert c.get("/backup/latest").status_code == 200
    assert c.post("/backup").status_code == 302


def test_backup_failure_is_reported_and_does_not_stop_sync(ctx, monkeypatch):
    app, store, mail, llm, sent = ctx
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(backup_mod, "make_backup", boom)
    late = _dt.datetime.now().astimezone().replace(hour=3, minute=0)
    assert app.config["POLLER"].sync_once(late)["ok"]
    assert "disk full" in store.get_kv("backup_error")
    assert "Last backup failed" in app.test_client().get("/").get_data(as_text=True)


def test_rounding_lands_on_the_parts_line_and_lines_always_sum():
    import itertools
    r = pricing.calculate(RATES, {"qty": "4", "grams": "30", "print_hours": "2.5", "design_hours": "1.5",
                                  "extras": "Brass inserts: 4.50"})
    assert ("Design and modeling", D("108.00")) in r["lines"] and r["total"] == D("158")
    for qty, g, h, dh, rnd in itertools.product(("1", "3", "7"), ("0", "13.3", "47"), ("0", "1.7"),
                                                ("0", "0.33"), ("0", "1", "5")):
        r = pricing.calculate({**RATES, "round_to": rnd}, {"qty": qty, "grams": g, "print_hours": h,
                                                            "design_hours": dh, "extras": "Paint: 3.33"})
        assert sum(a for _, a in r["lines"]) == r["total"], (qty, g, h, dh, rnd)
        assert all(a >= 0 for _, a in r["lines"])
        if rnd != "0":
            assert r["subtotal"] % D(rnd) == 0


# --- Fixes from the quote/backup review ---------------------------------------------
def test_discounts_and_decimal_commas_are_refused_not_misread():
    assert pricing.parse_extras("Discount: -5")[1] and pricing.parse_extras("Discount −5")[1]
    assert pricing.parse_extras("Paint - 12") == ([("Paint", D("12"))], [])
    assert pricing.parse_extras("M3 inserts x4: 2.50") == ([("M3 inserts x4", D("2.50"))], [])
    for bad in ("23,8", "1.234,56", "1e9", "NaN", "Infinity"):
        assert pricing.parse_quote({"grams": bad})[1], bad
    assert pricing.parse_quote({"grams": "1,250.5"})[1] == []


def test_customer_lines_never_negative_or_zero():
    import itertools
    rates = {"material_per_g": "0.03", "print_per_hour": "1.7", "labor_per_hour": "35", "setup_fee": "5",
             "markup_pct": "12.5", "round_to": "0"}
    for g, h, dh in itertools.product(("0", "0.05", "0.33", "7.7"), ("0", "0.01", "0.7"), ("0", "0.1", "0.37")):
        r = pricing.calculate(rates, {"qty": "1", "grams": g, "print_hours": h, "design_hours": dh,
                                      "extras": "Bit: 0.004"})
        assert all(a > 0 for _, a in r["lines"]) and sum(a for _, a in r["lines"]) == r["total"]


def test_rounding_never_changes_an_extra_or_the_design_rate():
    r = pricing.calculate({"round_to": "5"}, {"extras": "Reprint fee: 12.30"})
    assert ("Reprint fee", D("12.30")) in r["lines"] and r["total"] == D("15")
    r = pricing.calculate({"labor_per_hour": "35", "round_to": "5"}, {"design_hours": "1.1"})
    assert ("Design and modeling", D("38.50")) in r["lines"]


def test_greeting_names():
    assert [pricing.first_name(n) for n in ("Smith, John", "Dr. Jane Doe", "~wanda", "x@y.com", "")] == \
        ["John", "Jane", "wanda", "there", "there"]


def test_rejected_quote_keeps_what_was_typed(ctx):
    app, store, mail, llm, sent = ctx
    app.config["POLLER"].sync_once()
    [job] = store.jobs()
    store.set_job_stage(job["id"], "printing")
    r = app.test_client().post(f"/jobs/{job['id']}/quote", data={"qty": "4", "grams": "30 g", "print_hours": "2.5",
                                                                 "extras": "Inserts: 4", "action": "draft"})
    html = r.get_data(as_text=True)
    assert r.status_code == 422 and 'value="2.5"' in html and "Inserts: 4" in html and 'value="30 g"' in html
    assert 'id="quote" open' in html and "is not a number" in html


def test_price_list_back_link_is_never_a_script(ctx):
    app, store, mail, llm, sent = ctx
    html = app.test_client().post("/prices", data={"material_per_g": "abc", "next": "javascript:alert(1)"}).get_data(as_text=True)
    assert "javascript:" not in html


def test_quote_facts_match_whole_values_and_only_once_sent():
    trusted = "Latest quote: $154.00 total, lead time 12 business days"
    out, flags = guard_facts("Total $154, a $15 deposit, $54 shipping, ready in 12 business days or 2 business days.",
                             "email", trusted)
    assert "$154" in out and "12 business days" in out and out.count("[price]") == 2 and "[timeline]" in out
    job = {"stage": "quote requested", "stage_changed_at": _iso(1), "note": "", "note_updated_at": None,
           "latest_quote": {"total": "154.00", "lead_time": ""}}
    assert "154" not in jobs_mod.facts_for_draft(job)[1]          # saved, not sent
    job["stage"] = "quoted"
    assert "$154.00" in jobs_mod.facts_for_draft(job)[1]


def test_two_backups_at_once_both_good(tmp_path):
    import os
    import threading
    store = Store(str(tmp_path / "b.db"))
    store.set_kv("k", "v")
    out, errs = tmp_path / "Backups [NAS]", []
    when = _dt.datetime(2026, 12, 14, 2, 30)
    def run():
        try:
            backup_mod.make_backup(str(tmp_path / "b.db"), str(out), keep=1, now=when)
        except Exception as exc:  # pragma: no cover
            errs.append(exc)
    ts = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    files = backup_mod.list_backups(str(out))
    assert not errs and len(files) == 1 and len(os.listdir(out)) == 1     # glob chars in the path, no temp files left
    raw = tmp_path / "r.db"
    raw.write_bytes(_gzip.open(files[0]).read())
    assert _sqlite3.connect(raw).execute("SELECT value FROM kv WHERE key='k'").fetchone()[0] == "v"


def test_late_backup_time_still_runs_every_day(ctx):
    app, store, mail, llm, sent = ctx
    poller = app.config["POLLER"]
    poller.settings.backup_time = "23:58"
    start = _dt.datetime(2026, 12, 1, 0, 1).astimezone()
    days = set()
    for i in range(0, 10 * 24 * 60, 5 * 12 * 6):                   # every 6 hours for 10 days
        t = start + _dt.timedelta(minutes=i)
        if poller.maybe_backup(t):
            days.add(t.date())
    assert len(days) >= 9


# --- Cleanup review ---
def test_safe_next_refuses_tricks_browsers_treat_as_another_site():
    for bad in ["/\\evil.com", "/\t/evil.com", "/ /evil.com", "/\x00x", "//evil.com", "http://evil.com", ""]:
        assert safe_next(bad) == "", bad
    assert safe_next("/jobs/3?x=1") == "/jobs/3?x=1"


def test_odd_page_and_job_numbers_do_not_crash(ctx):
    app, store, mail, llm, sent = ctx
    c = app.test_client()
    assert c.get("/inbox?view=all&page=99999999999999999999").status_code == 200
    app.config["POLLER"].sync_once()
    eid = store.all_mail()[0]["id"]
    r = c.post(f"/email/{eid}/job", data={"job": "\u0663\u0664"})          # Arabic-Indic digits
    assert r.status_code in (302, 303)
    r = c.post(f"/email/{eid}/job", data={"job": "9" * 40})
    assert r.status_code in (302, 303)


def test_fmt_handles_dates_and_times():
    from config import fmt
    assert fmt(dt.date(2026, 12, 5), "%a %b %-d") == "Sat Dec 5"
    assert fmt(dt.datetime(2026, 12, 5, 0, 7), "%-I:%M %p") == "12:07 AM"
