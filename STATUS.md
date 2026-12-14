# RGPV watcher: status and decisions

Last updated: 2026-12-13

## Goal
Watch official sites (RGPV first), notify on anything new, save files and links, and make the data
usable anywhere (website, Telegram, WhatsApp, a support bot, reels). Free where possible.

## Done and live
- **Repo:** https://github.com/krishnakantnagina/rgpv-watcher (public). Commits use the noreply address.
- **GitHub Actions** (`.github/workflows/watch.yml`) runs `watcher.py` every 10 min (cron-job.org triggers the run; GitHub cron `*/10` is a backup that had not fired as of 2026-12-13)
  and commits `docs/` back. Keep-alive commit after 30 quiet days.
- **GitHub Pages** serves `docs/`: https://krishnakantnagina.github.io/rgpv-watcher/
  - `notices.json` (everything), `feed.xml` (RSS), `knowledge.json` (compact index for bots),
    `files/<id>.pdf` (saved PDFs), `kb/<id>.txt` (PDF text)
- **11 sources** (`sources.py`), with three schedules:
  - Fast (every run): home notices, academic calendar, results, rgpvdiploma.in
  - Slow (every 2 hours, first 15 min): timetable, B.Tech scheme and syllabus
  - Daily (7:00-7:15 AM IST): forms, ordinances, fees, admission, student welfare
- **Seeded:** 710 items were saved on the first check without alerts (`backlog: true`), along with
  103 PDFs (126 MB). Alerts only fire for items found after that.
- **Notifications:**
  - **Telegram only (user's choice, 2026-12-13):** alerts go to the user's chat with @rgpvupdateBot
    (TELEGRAM_CHAT_ID 5902978732). Nothing is sent when nothing is new. Failed sources don't turn
    the run red (a red run emails the owner).
  - GitHub issues are OFF; set the repo variable `GITHUB_NOTIFY=1` to turn them back on.
  - Telegram post with PDF and note. Needs secrets.
  - A private archive channel that stores the file_id. Needs secrets.
- **Claude notes** (`enrich.py`): Hinglish note, English summary, key dates, audience, tags and
  video_worthy, for new items only. Model: `CLAUDE_MODEL` env, default `claude-opus-5-5`.
- **Knowledge database** (`kbdb.py`, details in `DATABASE.md`): SQLite `docs/rgpv.db`, rebuilt from
  `notices.json` + `kb/*.txt` after each save. Tables: notices, chunks (contextual), dates, facets
  (program/branch/semester/exam/topic), questions (from Claude), related, plus an FTS5 `search` index.
  It is not committed (too big for git history); the workflow publishes it as the release file
  `releases/download/knowledge/rgpv.db`. Try it: `python kbdb.py search "exam form"`.
- **Queues for the laptop:**
  - `whatsapp: "pending"` on items that got a note
  - `video: {status: "pending", angle}` on reel-worthy items

## Paused
- **On 2026-12-14 the user asked for Telegram alerts only; everything else waits.** Paused: Claude notes
  (ANTHROPIC_API_KEY env commented out), knowledge database build and release (BUILD_KB_DB), GitHub
  issues (GITHUB_NOTIFY), PDF archive. notices.json, kb/*.txt and files/ are still saved, because
  telegram_agent/updater.py reads them.
- **GitHub schedule is unreliable:** 2 scheduled runs in the first 36 hours (2026-12-13 11:53 and
  2026-12-14 03:21 UTC).
- **PDF archive** to the private channel "RGPV Database" (id in secret TELEGRAM_ARCHIVE_CHAT_ID):
  paused by the user on 2026-12-13 after 20 of 103 PDFs were sent. Restart by uncommenting the env
  line in watch.yml.
- **cron-job.org timer:** suggested because GitHub's schedule never fired; the user hasn't set it up.

## Waiting on the user
GitHub secrets (Settings → Secrets → Actions). Nothing breaks without them; those parts just skip.
- `TELEGRAM_BOT_TOKEN`: make the bot with @BotFather and add it as admin of @paperwala_official and
  of the archive channel.
- `TELEGRAM_CHAT_ID`: **for now the user's own chat with the bot** (personal alerts, 2026-12-13).
  Get it with Actions → Run workflow → "Show my Telegram chat ID", after pressing Start in the bot.
  Later switch it to `@paperwala_official` (the channel the user chose for public posts).
- `TELEGRAM_ARCHIVE_CHAT_ID`: a new private channel; its id looks like `-100…`.
- `ANTHROPIC_API_KEY` (platform.claude.com, billed separately from the Claude subscription).

## Decisions made by the user
- Notes are written by Claude, not a fixed template.
- Posts go to @paperwala_official, not a separate channel.
- Videos: Claude makes them, and the user reviews before posting.
- WhatsApp: a one-tap queue in Social Hub, not an unofficial auto-poster (ban risk).
- **Support bot: ON HOLD.** The proposed design is to answer from `knowledge.json` with keyword
  search and a cache first (0 tokens), and only call a cheap model (Claude Haiku 5.5) for unclear
  questions, with a daily cap. The user asked about free APIs: Gemini free tier, Groq, OpenRouter,
  local Ollama. My recommendation is Haiku 5.5, because free tiers change, may train on the data
  and get dates wrong. Not decided yet.
- Switching the notes to Haiku 5.5 to cut cost (about ₹0.1–0.5 per item instead of ₹2–10) was
  proposed but is not decided yet.

## Known facts and gotchas
- RGPV is ASP.NET WebForms: postbacks, `&#39;` quotes, 403 errors when requests come too fast
  (the watcher waits 3 s between requests). GitHub's servers can reach it.
- The timetable page currently shows "No Time Table Found" for every program, but the PDFs are
  still online.
- 52 of the 103 saved PDFs are scans with no text layer (Claude can read them; pypdf can't).
- Syllabus and ordinance items open only through a postback, so they link to the page and are not
  downloaded during the seed.

## Later
- Laptop side: support bot (on hold), video pipeline (explainer-reel skill to Social Hub, with
  review), WhatsApp queue in Social Hub.
- More sources: the rgpvdiploma.in timetable page, more programs for syllabus.
- Detect when an existing file changes (same item, new PDF).
