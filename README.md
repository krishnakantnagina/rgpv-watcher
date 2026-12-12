# RGPV notice watcher

Every 30 minutes it checks the **Important Notice** box on https://www.rgpv.ac.in/ for new notices. For each new one it:

1. Finds the PDF behind it and downloads it to `docs/files/`.
2. Labels it: timetable, result, exam, admission, scholarship, sports or other. The first five are marked **important**.
3. Sends it to Telegram (the PDF itself, plus the official link).
4. Updates `docs/notices.json` (the free API), `docs/feed.xml` (RSS) and `docs/index.html` (a web page with filters).

It runs free on GitHub Actions. It uses only Python's standard library, so there's nothing to install.

## Using the data elsewhere
After setup, these addresses work from anywhere (website, app, n8n, Telegram agent, video agent):

| What | Address |
|---|---|
| Web page | `https://<github-user>.github.io/<repo>/` |
| JSON API | `https://<github-user>.github.io/<repo>/notices.json` |
| RSS | `https://<github-user>.github.io/<repo>/feed.xml` |
| A saved file | `https://<github-user>.github.io/<repo>/files/<id>.pdf` |

Each notice in `notices.json` looks like this:
```json
{ "id": "a1b2c3d4e5f6", "title": "...", "category": "exam", "important": true,
  "first_seen": "2026-12-12T20:55:01+05:30",
  "official_url": "https://www.rgpv.ac.in/UC/frm_download_file.aspx?Filepath=...",
  "file": "files/a1b2c3d4e5f6.pdf", "sha256": "...", "alerted": true }
```

## Setup (one time, about 10 minutes)
1. **Telegram bot.** In Telegram, open @BotFather, send `/newbot` and copy the token. Add the bot to your channel as an admin that can post messages.
   The chat id is `@yourchannelname` for a public channel. For a private chat, message the bot once, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
2. **GitHub repo.** Create a new **public** repo (public repos get unlimited Actions minutes) and push this folder to it.
3. **Secrets.** In the repo, go to Settings → Secrets and variables → Actions:
   - Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
   - Variables: `PAGES_BASE_URL` = `https://<github-user>.github.io/<repo>`
4. **Pages.** Settings → Pages → Deploy from a branch → `main`, folder `/docs`.
5. **First run.** Actions → "Watch RGPV notices" → Run workflow. From then on it runs every 30 minutes by itself.

The first run saves the notices already on the site without alerting (otherwise you'd get about 19 messages at once). Alerts start from the next new notice.

## Running it on your PC
```powershell
python watcher.py --dry-run   # finds and downloads, sends nothing
python watcher.py             # sends alerts if TELEGRAM_* are set
```

## Things to know
- **Be gentle with RGPV.** The watcher waits 3 seconds between requests. RGPV returns 403 errors to fast clients, so keep the 30-minute schedule.
- **GitHub schedules can run late**, by 5–20 minutes when GitHub is busy.
- **New notices are spotted by title.** If RGPV re-uploads a notice with the same title and a new PDF, it isn't caught. That's rare.
- **If the homepage layout changes**, the run fails with "no notices found". GitHub emails you about failed runs.
- **Repo size.** PDFs are stored in the repo. At RGPV's pace that's a few hundred MB a year, which is fine for GitHub (soft limit about 1 GB). Old files can move to Releases later.
