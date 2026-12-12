"""RGPV watcher.

Checks the RGPV websites for new student updates (notices, timetables,
syllabus, academic calendar, results, diploma notices, forms, ordinances, fees,
admission), saves their files, sends Telegram alerts, and writes
docs/notices.json + docs/feed.xml (served by GitHub Pages as a free API).

Schedules (the GitHub workflow runs this every 30 min):
    fast   every run         homepage notices, calendar, results, diploma
    slow   every 2 hours     timetables, syllabus
    daily  once a day (7 AM) forms, ordinance, fees, admission, welfare
A source that has never been checked runs on the next run, whatever its schedule.

The first time a source is checked, what is already there is saved without
alerts (otherwise you'd get hundreds of messages). Alerts start after that.

Usage:
    python watcher.py                 # normal run
    python watcher.py --dry-run       # no Telegram messages
    python watcher.py --all           # every source, ignore schedules
    python watcher.py --only timetable,syllabus

Standard library only. Python 3.9+.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.cookiejar
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import sources as S

UA = "Mozilla/5.0 (compatible; PaperwalaNoticeWatcher/1.0)"
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
FILES = DOCS / "files"
STATE = DOCS / "notices.json"
IST = timezone(timedelta(hours=5, minutes=30))
DELAY = 3                          # seconds between requests: RGPV rate-limits fast clients
MAX_FILE = 40 * 1024 * 1024        # don't keep files bigger than this in the repo
MAX_TG_FILE = 49 * 1024 * 1024     # Telegram bot upload limit is 50 MB
MAX_NEW_PER_SOURCE = 25            # more than this at once = probably a site change, not news
MAX_ALERTS = 15                    # per run; the rest go in one summary message
SEED_DOWNLOAD = {"home", "calendar", "diploma", "forms", "fees", "admission", "welfare"}

CATEGORIES = [  # for titles of notices; first match wins
    ("timetable", r"time ?table|date ?sheet|schedule|revised dates?"),
    ("result", r"\bresults?\b|revaluation|re-?totall?ing|persuasion|challenge|marks? ?sheets?|degree|digilocker"),
    ("exam", r"exam|examination|entrance test|admit card|enrol?ment|practical|back ?paper|atkt|supplementary|mercy attempt"),
    ("admission", r"admission|counsell?ing|counseling|registration|affiliation"),
    ("scholarship", r"scholarship|fellowship|stipend"),
    ("syllabus", r"syllabus|scheme|curriculum"),
    ("calendar", r"academic calend[ae]r"),
    ("sports", r"sports?|cultural|hockey|cricket|kho|basketball|competition|compitition|tournament"),
]
IMPORTANT = {"timetable", "result", "exam", "admission", "scholarship", "syllabus", "calendar"}
EMOJI = {"timetable": "🗓", "result": "📊", "exam": "📝", "admission": "🎓", "scholarship": "💰",
         "syllabus": "📚", "calendar": "📅", "forms": "📄", "rules": "📜", "sports": "🏅", "other": "📢"}


def log(*a):
    print(datetime.now(IST).strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- HTTP
class Client:
    def __init__(self):
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.last = 0.0
        self.count = 0

    def _open(self, url, data=None, tries=3):
        for i in range(tries):
            wait = DELAY - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.count += 1
            try:
                req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
                with self.op.open(req, timeout=60) as r:
                    return r.read(), r.headers.get("Content-Type", "")
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                log(f"  request failed ({e}); retry {i + 1}/{tries}")
                time.sleep(10 * (i + 1))
        raise RuntimeError(f"could not fetch {url}")

    def get(self, url):
        return self._open(url)

    def get_text(self, url):
        return self._open(url)[0].decode("utf-8", "ignore")

    def post(self, url, fields):
        return self._open(url, urllib.parse.urlencode(fields).encode())


# ---------------------------------------------------------------- items
def item_id(source, key):
    if source == "home":  # same ids as the first version, so nothing is re-sent
        return hashlib.sha1(key.lower().encode()).hexdigest()[:12]
    return hashlib.sha1(f"{source}|{key}".encode()).hexdigest()[:12]


def categorise(title, default=None):
    if default:
        return default
    t = title.lower()
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return "other"


def file_ext(url, ctype):
    if url:
        path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
        if "Filepath=" in url:
            path = urllib.parse.unquote(url.split("Filepath=", 1)[1])
        ext = os.path.splitext(path)[1].lower()
        if re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
            return ext
    return mimetypes.guess_extension((ctype or "").split(";")[0].strip()) or ".bin"


def fetch_file(client, n, found):
    """Fill official_url/file/sha256 for item n. Errors are logged, never fatal."""
    try:
        data = ctype = None
        url = found.url
        if not url and found.resolve:
            url, data, ctype = found.resolve()
        n["official_url"] = url
        if data is None and url:
            data, ctype = client.get(url)
        if not data:
            log("  no file (text-only item)")
            return
        if "text/html" in (ctype or ""):
            log("  link opens a web page, not a file; keeping the link")
            return
        if len(data) > MAX_FILE:
            log(f"  file is {len(data) // 1048576} MB; keeping the link only")
            return
        name = n["id"] + file_ext(url, ctype)
        (FILES / name).write_bytes(data)
        n["file"] = f"files/{name}"
        n["sha256"] = hashlib.sha256(data).hexdigest()
        log(f"  saved {name} ({len(data) // 1024} KB)")
    except Exception as e:
        log(f"  could not get the file: {e}")


# ---------------------------------------------------------------- telegram
def tg_call(method, fields, file_path=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    if file_path:
        boundary = uuid.uuid4().hex
        parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
                 for k, v in fields.items()]
        ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
                     f"filename=\"{file_path.name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode())
        parts += [file_path.read_bytes(), f"\r\n--{boundary}--\r\n".encode()]
        data = b"".join(parts)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    else:
        data, headers = urllib.parse.urlencode(fields).encode(), {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=120) as r:
            return json.load(r).get("ok", False)
    except urllib.error.HTTPError as e:
        log(f"  telegram {method} failed: {e.code} {e.read()[:200]!r}")
        return False
    except Exception as e:
        log(f"  telegram {method} failed: {e}")
        return False


def telegram_ready():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_text(text):
    return tg_call("sendMessage", {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
                                   "parse_mode": "HTML", "disable_web_page_preview": "true"})


def alert(n):
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    lines = [f"{EMOJI.get(n['category'], '📢')} <b>RGPV: new {html.escape(n['label'].lower())}</b>", "",
             html.escape(n["title"]), ""]
    if n.get("official_url"):
        lines.append(f'<a href="{html.escape(n["official_url"])}">Official link</a>')
    elif n.get("link"):
        lines.append(f'<a href="{html.escape(n["link"])}">Open the page</a>')
    if pages and n.get("file"):
        lines.append(f'<a href="{pages}/{n["file"]}">Saved copy</a>')
    text = "\n".join(lines)
    fp = DOCS / n["file"] if n.get("file") else None
    if fp and fp.exists() and fp.stat().st_size < MAX_TG_FILE:
        if tg_call("sendDocument", {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "caption": text[:1024],
                                    "parse_mode": "HTML"}, fp):
            return True
    return send_text(text)


# ---------------------------------------------------------------- outputs
def write_feed(items):
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    out = []
    for n in items[:100]:
        link = n.get("official_url") or n.get("link") or S.RGPV
        if pages and n.get("file"):
            link = f"{pages}/{n['file']}"
        out.append("<item>"
                   f"<title>{html.escape(n['title'])}</title>"
                   f"<link>{html.escape(link)}</link>"
                   f"<guid isPermaLink=\"false\">{n['id']}</guid>"
                   f"<category>{n['category']}</category>"
                   f"<pubDate>{format_datetime(datetime.fromisoformat(n['first_seen']))}</pubDate>"
                   "</item>")
    (DOCS / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
        "<title>RGPV updates (unofficial watcher)</title>"
        f"<link>{S.RGPV}</link><description>New notices, timetables, syllabus and more from RGPV</description>"
        + "".join(out) + "</channel></rss>\n", encoding="utf-8")


def save_state(state):
    # newest first; items first seen together keep the site's order
    state["notices"].sort(key=lambda n: (n["first_seen"], n.get("order", 0)), reverse=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # The feed only lists real news, not the first-check backlog.
    write_feed([n for n in state["notices"] if not n.get("backlog")])


# ---------------------------------------------------------------- schedule
def due(schedule, now):
    if schedule == "fast":
        return True
    if schedule == "slow":   # the run in the first half of every even hour
        return now.hour % 2 == 0 and now.minute < 30
    if schedule == "daily":  # the run between 7:00 and 7:30 AM IST
        return now.hour == 7 and now.minute < 30
    return False


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="send no Telegram messages")
    ap.add_argument("--all", action="store_true", help="check every source now")
    ap.add_argument("--only", help="comma-separated source names")
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    FILES.mkdir(exist_ok=True)
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"notices": []}
    for n in state["notices"]:  # upgrade items from the first version
        n.setdefault("source", "home")
        n.setdefault("label", "Notice")
    seeded = set(state.setdefault("sources_seeded", sorted({n["source"] for n in state["notices"]})))
    known = {n["id"] for n in state["notices"]}

    now = datetime.now(IST)
    if args.only:
        names = [s.strip() for s in args.only.split(",")]
    else:
        names = [s for s, (_, sched, _, _) in S.SOURCES.items()
                 if args.all or s not in seeded or due(sched, now)]
    log("checking:", ", ".join(names))

    client = Client()
    home = client.get_text(S.RGPV)
    ctx = {"home": home,
           "common": {S.absolute(S.RGPV, h) for h, _, _ in S.anchors(home) if h and not h.startswith("javascript")}}

    to_alert, failures = [], []
    for name in names:
        fetch, _sched, default_cat, label = S.SOURCES[name]
        first = name not in seeded
        try:
            found = fetch(client, ctx)
        except Exception as e:
            log(f"[{name}] FAILED: {e}")
            failures.append(name)
            continue
        new = [f for f in found if item_id(name, f.key) not in known]
        backlog = first or len(new) > MAX_NEW_PER_SOURCE
        note = " (first check: saving without alerts)" if first else (
            f" (too many at once: saving without alerts)" if backlog else "")
        log(f"[{name}] {len(found)} items, {len(new)} new{note}")
        stamp = datetime.now(IST).isoformat(timespec="seconds")
        for order, f in enumerate(reversed(new)):  # sites list newest first
            n = {"id": item_id(name, f.key), "source": name, "label": label, "title": f.title,
                 "category": categorise(f.title, default_cat), "first_seen": stamp, "order": order,
                 "official_url": f.url, "link": f.link, "file": None, "sha256": None, "alerted": False}
            n["important"] = n["category"] in IMPORTANT
            if backlog:
                n["backlog"] = True
            log(f"- [{n['category']}] {n['title'][:90]}")
            if not backlog or (first and name in SEED_DOWNLOAD and (f.url or name == "home")):
                fetch_file(client, n, f)
            state["notices"].append(n)
            known.add(n["id"])
            if not backlog:
                to_alert.append(n)
        if backlog and not first and telegram_ready() and not args.dry_run:
            send_text(f"⚠️ RGPV watcher: {len(new)} new items at once in <b>{html.escape(label)}</b>. "
                      "Saved without separate alerts; the page may have been reorganised.")
        seeded.add(name)
        state["sources_seeded"] = sorted(seeded)
        save_state(state)  # after each source, so a crash loses nothing

    if to_alert and telegram_ready() and not args.dry_run:
        for n in to_alert[:MAX_ALERTS]:
            n["alerted"] = alert(n)
            log(f"  telegram: {'sent' if n['alerted'] else 'NOT sent'} - {n['title'][:60]}")
            time.sleep(1)
        rest = to_alert[MAX_ALERTS:]
        if rest:
            send_text(f"…and {len(rest)} more RGPV updates:\n" +
                      "\n".join(f"• {html.escape(n['title'][:120])}" for n in rest[:40]))
        save_state(state)
    elif to_alert:
        log(f"{len(to_alert)} new items; Telegram {'skipped (dry run)' if args.dry_run else 'not set up'}")

    log(f"done: {client.count} requests to RGPV, {len(to_alert)} new, failed: {failures or 'none'}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"new_count={len(to_alert)}\n")
            fh.write(f"important_count={sum(n['important'] for n in to_alert)}\n")
    # One broken source must not stop the others, but should still turn the run red.
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
