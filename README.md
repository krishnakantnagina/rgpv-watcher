# RGPV watcher

It watches the RGPV websites for new student updates. For each new item it:

1. Finds the file behind it and downloads it to `docs/files/`.
2. Labels it: timetable, result, exam, admission, scholarship, syllabus, calendar, forms, rules, sports or other. The first seven are marked **important**.
3. Sends it to Telegram (the file itself, plus the official link).
4. Updates `docs/notices.json` (the free API), `docs/feed.xml` (RSS) and `docs/index.html` (a web page with filters).

## What it watches

| Source name | Page | How often |
|---|---|---|
| `home` | Homepage "Important Notice" box | every 30 min |
| `calendar` | Academic Calendar | every 30 min |
| `results` | result.rgpv.ac.in (programs and result links) | every 30 min |
| `diploma` | rgpvdiploma.in "Important Notices" | every 30 min |
| `timetable` | Time Table page for B.Tech, Diploma, MBA, MCA, B.Pharm | every 2 hours |
| `syllabus` | Scheme and Syllabus lists for B.Tech | every 2 hours |
| `forms`, `ordinance`, `fees`, `admission`, `welfare` | Download forms, ordinances, fee structure, UG admission, student welfare | daily, 7 AM IST |

To add a program, edit the lists at the bottom of `sources.py`.

**First check of a source:** what is already on the page is saved without alerts (otherwise you'd get hundreds of messages) and is marked `"backlog": true`. Plain-link files are downloaded then; syllabus and ordinance files are only downloaded when a new one appears, because each one costs extra requests to RGPV.

**Safety limits:** if more than 25 new items appear in one source at once, that's probably RGPV reorganising a page, so they're saved without alerts and you get one warning message instead. At most 15 alerts are sent per run; the rest come as one summary.

It runs free on GitHub Actions. It needs two libraries (`pip install -r requirements.txt`): `pypdf` to read PDF text and `anthropic` for the notes.

## Notifications
- **GitHub (works with no setup):** each new item opens an issue in this repo. GitHub emails you and pushes it to the GitHub mobile app. Open issues work as your "unread" list: close one when you've seen it. If a source breaks, a "Source failing" issue opens, and it closes by itself when the source works again.
  - To make sure they reach you: on the repo page, click **Watch → All Activity**. Then install the GitHub app and allow its notifications.
  - Test: Actions → Watch RGPV notices → Run workflow → tick **Send a test notification**.
- **Telegram:** once the secrets below are added.

## What happens to a new item
1. **Saved:** the file goes to `docs/files/`, and its text (when the PDF has a text layer) to `docs/kb/<id>.txt`.
2. **Claude note:** Claude reads the PDF (scanned ones too) and writes a short Hinglish note, an English summary, the key dates, who it affects, and whether it's worth a reel. This needs the `ANTHROPIC_API_KEY` secret; without it, posts use a plain template.
3. **Telegram post:** the file plus the note go to `TELEGRAM_CHAT_ID`.
4. **Archive:** the file is also sent to a private channel (`TELEGRAM_ARCHIVE_CHAT_ID`). Its Telegram `file_id` and message number are saved, so a bot can re-send it instantly. Files that were already saved go there too, 20 per run.
5. **Queues for the laptop:** `"whatsapp": "pending"` for the WhatsApp one-tap queue, and `"video": {"status": "pending"}` when Claude thinks it's reel-worthy.

## Using the data elsewhere
After setup, these addresses work from anywhere (website, app, n8n, Telegram agent, video agent):

| What | Address |
|---|---|
| Web page | `https://<github-user>.github.io/<repo>/` |
| JSON API | `https://<github-user>.github.io/<repo>/notices.json` |
| RSS | `https://<github-user>.github.io/<repo>/feed.xml` |
| A saved file | `https://<github-user>.github.io/<repo>/files/<id>.pdf` |
| Knowledge base (for bots) | `https://<github-user>.github.io/<repo>/knowledge.json` |
| A file's text | `https://<github-user>.github.io/<repo>/kb/<id>.txt` |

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
   - Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ARCHIVE_CHAT_ID` (a private channel with the bot as admin; its id looks like `-100…`), `ANTHROPIC_API_KEY` (from https://platform.claude.com, billed per use)
   - Variables: `PAGES_BASE_URL` = `https://<github-user>.github.io/<repo>`
4. **Pages.** Settings → Pages → Deploy from a branch → `main`, folder `/docs`.
5. **First run.** Actions → "Watch RGPV notices" → Run workflow. From then on it runs every 30 minutes by itself.

The first run saves the notices already on the site without alerting (otherwise you'd get about 19 messages at once). Alerts start from the next new notice.

## Running it on your PC
```powershell
python watcher.py --dry-run          # finds and downloads, sends nothing
python watcher.py --all --dry-run    # every source now, ignoring schedules
python watcher.py --only timetable   # one source
python watcher.py                    # sends alerts if TELEGRAM_* are set
python watcher.py --test-note <id>   # write the Claude note for a saved item and print it
python watcher.py --test-post <id>   # ...and post it to the channel
```

## Things to know
- **Be gentle with RGPV.** The watcher waits 3 seconds between requests. RGPV returns 403 errors to fast clients, so keep the 30-minute schedule.
- **GitHub schedules can run late**, by 5–20 minutes when GitHub is busy.
- **New items are spotted by title (or file address).** If RGPV re-uploads a file with the same title, it isn't caught. That's rare.
- **The timetable page is often empty.** RGPV takes timetables off the page after a while, even though the PDFs stay online. The watcher saves each one when it appears.
- **If a page's layout changes**, that source fails, the run turns red and GitHub emails you. The other sources keep working.
- **Repo size.** PDFs are stored in the repo. At RGPV's pace that's a few hundred MB a year, which is fine for GitHub (soft limit about 1 GB). Old files can move to Releases later.
