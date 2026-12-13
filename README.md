# Datum Labs AI

A private, phone-friendly assistant for running Datum Labs. It starts with email:

- **Reads your inbox** over IMAP. It's read-only: nothing is marked as read and nothing is deleted.
- **Summarizes and prioritizes** each email with your **local** AI model (the same Ollama server
  [Ollama_Assistant](https://github.com/tallen5431/Ollama_Assistant) uses), so your mail never
  goes to a cloud AI. Each email gets:
  - a priority (urgent / high / normal / low)
  - a category
  - whether it needs a reply
  - to-do items and a due date
- **Shows how long people have been waiting.** Every email that needs a reply shows a
  `⏱ waiting 2d 6h` badge, which turns red once it has waited longer than `REPLY_REMIND_HOURS`.
  Replies you owe sort to the top, longest-waiting first.
- **Push notifications to your phone** through the free [ntfy](https://ntfy.sh) app. You get one
  when an urgent or high-priority email arrives, and one "Still waiting on you" reminder when a
  reply is overdue. Tapping the notification opens that email.
- **Drafts replies.** You can add a hint ("yes, can start Monday, quote to follow"). You edit the
  draft, then tap **Save to Drafts folder**. It shows up in Outlook or your phone's mail app,
  threaded on the original, ready to send. **It never sends anything by itself.**
- **One-tap copy** for the summary, the reply, and the whole original email (with From, Date and
  Subject), for pasting into a text, a quote, or a ticket.
- **Tasks tab** that collects every to-do the AI pulled out of your open emails.
- **Works on every device.** It's a web app made for phones. Open it in Safari or Chrome and use
  "Add to Home Screen" to get an app icon. Works in light and dark mode.

## Setup

1. **Set up Zoho Mail (your provider):**
   - In Zoho Mail on the web, open **Settings → Mail Accounts → IMAP Access** and turn IMAP
     **on**.
   - In your Zoho account (accounts.zoho.com), open **Security → App Passwords**, create one
     named "Datum Labs AI" and copy it with no spaces. Zoho only shows it once. This keeps your
     main password out of the app, and you can revoke it at any time.
   - In `.env`: `MAIL_IMAP_HOST=imappro.zoho.com` (use `.eu`, `.in` or `.com.au` if you log in
     to Zoho at one of those addresses), `MAIL_USER=` your full email address,
     `MAIL_PASSWORD=` the app password.
   - Check it works: `.venv/bin/python check_mail.py`
2. `cp .env.example .env` and fill it in. `.env` is git-ignored, so keep secrets there.
3. Run `./Start.sh` (or `Start.bat` on Windows). It uses port 8075 by default, so it can run
   next to Ollama Chat on 8070. You can also add it as a card in the HTTP Server Manager.
4. **Phone access:** open `http://<server-tailscale-name>:8075` on your phone, then use
   Add to Home Screen. Set `PUBLIC_URL` to that address so notification taps open the right email.
5. **Notifications:** install the ntfy app and subscribe to the topic in `NTFY_URL`. Pick a long
   random topic name, because anyone who knows the name can read it. For full privacy, self-host
   ntfy on the server.

If the app is reachable from outside your LAN or tailnet, set `DATUM_AUTH_USER` and
`DATUM_AUTH_PASSWORD`, and only serve it over HTTPS.

## How it behaves when things are down

- **Desktop or Ollama asleep:** new mail is still stored and shows "Waiting for the AI model…".
  It gets summarized on the next sync after the model is back.
- **Mail login fails:** the header shows "Sync failed" and the reason appears after tapping Sync.

## Settings

All settings are in `.env.example`. The main ones:

| Variable | Default | Purpose |
|---|---|---|
| `POLL_MINUTES` | 5 | How often to check mail |
| `MAIL_LOOKBACK_DAYS` | 7 | How far back the first sync reads |
| `NOTIFY_MIN_PRIORITY` | high | Push for `urgent`, `high` or `normal` and above |
| `REPLY_REMIND_HOURS` | 24 | When a reply counts as overdue (red badge and one reminder) |
| `BUSINESS_CONTEXT` | | A few sentences about Datum Labs, so drafts sound right |
| `EMAIL_SIGNATURE` | | Added to every draft (`\n` for new lines) |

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
