# Datum Labs AI

A private, phone-friendly assistant for running Datum Labs. It starts with email.

**Today** is the home screen. It shows:
- who is waiting on you, longest wait first
- what is due this week
- what else came in today

**Inbox** has five views: Needs you, Open, All, Snoozed and Done.

**Jobs** tracks each piece of customer work from quote request to paid, with quotes and notes.
**Tasks** lists the to-dos pulled out of your emails.

**What it does:**
- **Reads your mail without changing it.** It watches INBOX plus Zoho's `Notification` and
  `Newsletter` folders (set by `MAIL_FOLDERS`). Nothing is marked as read, moved or deleted.
- **Summarizes and prioritizes with your local AI.** Summaries come from your own Ollama, so
  your mail never goes to a cloud AI. Each email gets a priority, a category, to-dos, a due date,
  and three quick reply ideas when it needs an answer.
- **Knows when you have replied.** It reads your Sent folder, so a reply sent from Outlook, your
  phone or Zoho's web mail closes the email and stops its waiting timer. If you reopen the email
  afterwards, it stays open.
- **Keeps people from waiting.** Each email you owe a reply shows a badge such as `waiting 5 min`, `3h` or `2 days`, which
  turns red after `REPLY_REMIND_HOURS` (24 by default). You also get one reminder notification.
- **Sends push notifications through [ntfy](https://ntfy.sh):**
  - urgent and high-priority mail as it arrives
  - overdue-reply reminders
  - a morning digest at `DIGEST_TIME` (7:30 on weekdays by default)
- **Quick replies.** Tap one of the reply ideas, or type your own, to get a draft. You can edit
  it, copy it, or save it to your Zoho Drafts folder. **It never sends anything by itself.**
- **Snooze.** Snooze an email for 3 hours, until tomorrow 8 AM, or until Monday 8 AM. It comes
  back to the inbox on its own.
- **One-tap copy** for the summary, the reply, and the whole original email.
- **Works on any device.** Add it to your phone's home screen to use it like an app. It works in
  light and dark mode.


## Setup

1. On Ubuntu, install Python's venv support once: `sudo apt install python3-venv`.
   Then `cp .env.example .env`. `.env` is git-ignored, so keep secrets there.
2. **Set up Zoho Mail (your provider):**
   - In Zoho Mail on the web, open **Settings → Mail Accounts → IMAP Access** and turn IMAP
     **on**.
   - In your Zoho account (accounts.zoho.com), open **Security → App Passwords**, create one
     named "Datum Labs AI" and copy it with no spaces. Zoho only shows it once. This keeps your
     main password out of the app, and you can revoke it at any time.
   - In `.env`: `MAIL_IMAP_HOST=imappro.zoho.com` (use `.eu`, `.in` or `.com.au` if you log in
     to Zoho at one of those addresses), `MAIL_USER=` your full email address,
     `MAIL_PASSWORD=` the app password.
3. Run `./Start.sh` (or `Start.bat` on Windows). The first run installs everything. It uses
   port 8075 by default, so it can run next to Ollama Chat on 8070. You can also add it as a
   card in the HTTP Server Manager.
4. Check the mail login: `.venv/bin/python check_mail.py`. It also warns about any folder name
   in `.env` that Zoho doesn't have.
5. **Phone access:** open `http://<server-tailscale-name>:8075` on your phone, then use
   Add to Home Screen. Set `PUBLIC_URL` to that address so notification taps open the right email.
6. **Notifications:** install the ntfy app and subscribe to the topic in `NTFY_URL`. Pick a long
   random topic name, because anyone who knows the name can read it. For full privacy, self-host
   ntfy on the server.

If the app is reachable from outside your LAN or tailnet, set `DATUM_AUTH_USER` and
`DATUM_AUTH_PASSWORD`, and only serve it over HTTPS.

## Finding any email

**Inbox → All** lists every email, newest first, whatever its status, with a search box
(name, subject or any words in the email). Besides the last `MAIL_LOOKBACK_DAYS`, it fills in
older mail (`MAIL_HISTORY_DAYS`, default a year, plus the `Archive` folder) a batch at a time
in the background. Older mail gets no AI summary or alerts until you tap **✨ Summarize**. Tap an email to open it in place: the summary,
to-dos and the full original, with **Copy email** and **Copy summary** buttons.

## Photos and files

Attachments are listed on each email, with photos shown as thumbnails (tap for full size).
Each file is fetched from Zoho the first time you open it, then kept in `attachments/` next to
the database. Only photos and PDFs open in the browser; anything else downloads.

## Private notifications

By default (`NOTIFY_DETAILS=private`), push alerts say only things like "New high-priority
email · Quote/sales" or "Someone has waited 2d 4h for a reply", so no client names, subjects or
summaries pass through the ntfy server. Tap the alert to see the details in the app. Set
`NOTIFY_DETAILS=full` to include them.

## Checking how well the local model is doing

Open **AI quality log**, linked at the bottom of the Today screen, or go to `/ai-log`. It records
every summary and draft the model writes:
- the email it read
- the model's raw output
- how long it took, and its speed in tokens per second
- automatic warning flags: invalid JSON or values, the wrong number of reply ideas, drafts that
  start with "Here is…" or add a Subject line, and so on
- how much of each draft you edited before saving or copying it

**Copy for Claude** copies all of that as a plain-text report you can paste into a chat. Turn
"Email text" off if you'd rather not include the emails themselves.

**Run test** at the top of the page summarizes your most recent emails again, and drafts replies
for those that need one, so there's something to review straight away. You can pick any model
installed on your Ollama server to compare it with the one you use. Test results only go into the
log. Your emails, summaries and drafts are not changed.

From a terminal, the same report is available with:

```bash
.venv/bin/python ai_report.py 10
```

Add `--no-email` to leave out the email text. To run a test first, add `--test`, optionally with
another model:

```bash
.venv/bin/python ai_report.py --test 5 --model gemma4:e4b
```

### Guardrails on the model

Some rules are enforced in code, because a small model can't be relied on to follow them:

- **No made-up figures in drafts.** A price or timescale that appears in neither the email nor
  your instructions is replaced with `[price]` or `[timeline]`, and the AI log flags it. Claims of an
  attachment, or of work already done, are flagged too.
- **Sales pitches stay out of the way.** Unsubscribe or "commercial follow-up" wording from someone
  you have never emailed (judged from your Sent folder) is always low-priority cold outreach.
- **One item per conversation.** When someone writes again on the same subject, their older open
  message is closed; the newest one carries the thread. Reopen it by hand and it stays open.
- `DRAFT_MODEL` in `.env` lets drafts use a different model from summaries.

## Quotes

Set your prices once under **Jobs → Prices** (or *Price list* at the bottom of Today):
material per gram, printer time per hour, your hourly rate, setup fee, minimum order,
usual shipping, markup, rounding and usual lead time.

On a job, the **Quote** card takes the quantity, grams and print hours per part (from your
slicer), your design hours, any extras ("Brass inserts: 4.50") and shipping. The total updates
as you type; *How it's worked out* shows your cost and markup. **Draft quote email** writes
the quote on the customer's email from those numbers alone (no AI, so no invented prices).
Check it, send it from Zoho, then tap **✓ Quote sent** on the job. The customer never sees the
markup, and the lines they see always add up to the total.

## Backups

Every night at `BACKUP_TIME` (02:30 by default) the app copies its database (job notes,
stages, quotes, summaries, history) to `backups/datum-YYYY-MM-DD-HHMM.db.gz`, checks the copy
and keeps the newest `BACKUP_KEEP` (14). Your emails themselves stay in Zoho. Point
`BACKUP_DIR` at another disk or a synced folder so one dead drive can't take both. Today shows
when the last backup ran, with **Back up now** and **Download**.

To restore: stop the app, then

```bash
gunzip -c backups/datum-2026-12-14-0230.db.gz > datum.db
```

and start it again.

## How it behaves when things are down

- **Desktop or Ollama asleep:** new mail is still stored and shows "Waiting for the AI model…".
  It gets summarized on the next sync after the model is back.
- **Mail login fails:** the header shows "Sync failed" and the reason appears after tapping Sync.

## Settings

All settings are in `.env.example`. The main ones:

| Variable | Default | Purpose |
|---|---|---|
| `POLL_MINUTES` | 5 | How often to check mail |
| `MAIL_LOOKBACK_DAYS` | 30 | How far back to read; older mail arrives without push alerts |
| `NOTIFY_MIN_PRIORITY` | high | Push for `urgent`, `high` or `normal` and above |
| `REPLY_REMIND_HOURS` | 24 | When a reply counts as overdue (red badge and one reminder) |
| `MAIL_FOLDERS` | INBOX,Notification,Newsletter | Folders to watch; INBOX must come first |
| `MAIL_SENT_FOLDER` | Sent | Where your replies are found |
| `DIGEST_TIME` / `DIGEST_DAYS` | 07:30 / mon-fri | Morning summary push; empty time turns it off |
| `OWNER_NAME` | | Your name: the AI writes as you, and it's the default signature |
| `BUSINESS_CONTEXT` | | One line about Datum Labs, so summaries and drafts get it right |
| `EMAIL_SIGNATURE` | | Added to every draft (`\n` for new lines) |
| `MAIL_MAX_PER_SYNC` | 50 | Most new emails read per folder per sync |
| `DATUM_DB` | datum.db | Where the database lives |
| `POLLER_ENABLED` | true | Set false to stop background syncing (testing) |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

| File | What it does |
|---|---|
| `mail.py` | IMAP reading and saving drafts |
| `assistant.py` | AI prompts |
| `poller.py` | Background sync, alerts and reminders |
| `store.py` | SQLite storage |
| `app.py` | Web UI |
| `jobs.py` | Jobs board: stages, filing emails into jobs, facts for status updates |
| `pricing.py` | Quote calculator |
| `backup.py` | Nightly database backups |
| `config.py` | Settings from `.env` |
| `notify.py` | Push notifications (ntfy) |
| `ollama_client.py` | Talks to Ollama |
| `ai_report.py`, `ai_test.py` | AI quality log report and model test runs |
| `check_mail.py` | Tests the mail login |
