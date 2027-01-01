"""RGPV watcher.

Checks the RGPV websites for new student updates (notices, timetables,
syllabus, academic calendar, results, diploma notices, forms, ordinances, fees,
admission), saves their files, sends Telegram alerts, and writes
docs/notices.json + docs/feed.xml (served by GitHub Pages as a free API).

Schedules (the GitHub workflow runs this every 10 min, when GitHub starts it):
    fast   every run         homepage notices, calendar, results, diploma, timetables (main programs)
    slow   every 2 hours     syllabus, timetables of every other program
    daily  once a day (7 AM) forms, ordinance, fees, admission, welfare
A source that has never been checked runs on the next run, whatever its schedule.

The first time a source is checked, what is already there is saved without
alerts (otherwise you'd get hundreds of messages). Alerts start after that.

Usage:
    python watcher.py                 # normal run
    python watcher.py --dry-run       # no Telegram messages
    python watcher.py --all           # every source, ignore schedules
    python watcher.py --only timetable,syllabus

    python watcher.py --test-post ID  # write the note for a saved item and post it (checks Telegram + Claude)
    python watcher.py --test-note ID  # same, but only print it

Needs: pypdf and anthropic (pip install -r requirements.txt). Python 3.9+.

Env (GitHub secrets): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (public channel),
TELEGRAM_EXTRA_CHAT_IDS (optional: more people or groups for the same alerts, comma-separated),
TELEGRAM_ARCHIVE_CHAT_ID (private channel that keeps every file), ANTHROPIC_API_KEY.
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

import enrich
import sources as S

UA = "Mozilla/5.0 (compatible; PaperwalaNoticeWatcher/1.0)"
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
FILES = DOCS / "files"
STATE = DOCS / "notices.json"
KB = DOCS / "kb"
IST = timezone(timedelta(hours=5, minutes=30))
DELAY = 3                          # seconds between requests: RGPV rate-limits fast clients
MAX_FILE = 40 * 1024 * 1024        # don't keep files bigger than this in the repo
MAX_TG_FILE = 49 * 1024 * 1024     # Telegram bot upload limit is 50 MB
MAX_NEW_PER_SOURCE = 25            # more than this at once = probably a site change, not news
MAX_ALERTS = 15                    # per run; the rest go in one summary message
MAX_ARCHIVE = 20                   # files copied to the archive channel per run (old ones catch up slowly)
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
# Telegram alerts only for exam matters (owner, 2026-12-28): exams, timetables (also revised),
# revaluation, results, admit cards, last dates. Everything is still saved to the site/JSON/RSS.
ALERT_SOURCES = {"timetable", "timetable_all", "results"}
ALERT_WORDS = re.compile(
    r"exam|time\s*-?\s*table|re-?\s*val|re-?\s*total|result|admit\s*-?\s*card|\badmit\b|hall\s*ticket|"
    r"persuasion|challenge|mercy\s*attempt|entrance\s*test|supplementary|atkt|back\s*paper|answer\s*key|"
    r"last\s*date|date\s*(is\s*)?extended|extension\s*of\s*(the\s*)?(last\s*)?date|"
    r"परीक्षा|समय\s*सा?रणी|परिणाम|पुनर्मूल्यांकन|प्रवेश\s*पत्र|अंतिम\s*ति[थत]ि",
    re.I)


def wanted_alert(n) -> bool:
    return n["source"] in ALERT_SOURCES or bool(ALERT_WORDS.search(n.get("title") or ""))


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
                # RGPV file links can contain spaces; encode them (already-encoded %xx is kept)
                url = urllib.parse.quote(url, safe=":/?&=%#+;,@!$'()*~")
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
    """Calls the Bot API. Returns the 'result' object (dict/True), or None on failure."""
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
            body = json.load(r)
            return body.get("result", True) if body.get("ok") else None
    except urllib.error.HTTPError as e:
        log(f"  telegram {method} failed: {e.code} {e.read()[:200]!r}")
        return None
    except Exception as e:
        log(f"  telegram {method} failed: {e}")
        return None


def telegram_ready():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def extra_chats():
    """More chats that get every alert. Their ids are never logged or saved: this repo is public."""
    main = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    ids = re.split(r"[\s,;]+", os.environ.get("TELEGRAM_EXTRA_CHAT_IDS", ""))
    return [c for c in dict.fromkeys(ids) if c and c != main]


def send_extra(send):
    """Calls send(chat) for each extra chat. A failure never affects the owner's alert."""
    for i, chat in enumerate(extra_chats(), 1):
        try:
            ok = send(chat)
        except Exception:
            ok = False
        if not ok:
            log(f"  telegram: extra chat {i} NOT sent (has this person pressed Start?)")


def send_text(text, chat=None):
    return tg_call("sendMessage", {"chat_id": chat or os.environ["TELEGRAM_CHAT_ID"], "text": text,
                                   "parse_mode": "HTML", "disable_web_page_preview": "true"})


def sent_ref(chat, result):
    """What we keep about a sent Telegram message, so a bot can re-send it later."""
    if not isinstance(result, dict):
        return None
    ref = {"chat": chat, "message_id": result.get("message_id")}
    doc = result.get("document")
    if doc:
        ref["file_id"] = doc.get("file_id")
    return ref


def file_path(n):
    fp = DOCS / n["file"] if n.get("file") else None
    return fp if fp and fp.exists() and fp.stat().st_size < MAX_TG_FILE else None


def send_doc(chat, n, caption):
    """Sends the item's file (re-using an earlier upload if we have one) or, failing that, text."""
    known = (n.get("tg_archive") or n.get("tg_post") or {}).get("file_id")
    fields = {"chat_id": chat, "caption": caption[:1024], "parse_mode": "HTML"}
    if known:
        r = tg_call("sendDocument", {**fields, "document": known})
        if r:
            return r
    fp = file_path(n)
    if fp:
        r = tg_call("sendDocument", fields, fp)
        if r:
            return r
    return send_text(caption, chat)


def links_line(n):
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    links = []
    if n.get("official_url"):
        links.append(f'<a href="{html.escape(n["official_url"])}">Official link</a>')
    elif n.get("link"):
        links.append(f'<a href="{html.escape(n["link"])}">Open the page</a>')
    if pages and n.get("file"):
        links.append(f'<a href="{pages}/{n["file"]}">Saved copy</a>')
    return " · ".join(links)


def post_caption(n):
    head = f"{EMOJI.get(n['category'], '📢')} <b>RGPV: {html.escape(n['title'][:250])}</b>"
    tail = [links_line(n), f"#RGPV #{n['category']}"]
    note = (n.get("ai") or {}).get("note", "").strip()
    if not note:
        note = f"New {n['label'].lower()} on the RGPV website."
    room = 1000 - len(head) - sum(len(t) for t in tail) - 8
    if len(note) > room:
        note = note[:max(room - 1, 0)].rstrip() + "…"
    return "\n\n".join([head, html.escape(note)] + [t for t in tail if t])


def alert(n):
    chat = os.environ["TELEGRAM_CHAT_ID"]
    ref = sent_ref(chat, send_doc(chat, n, post_caption(n)))
    if ref:
        n["tg_post"] = ref
    send_extra(lambda c: send_doc(c, n, post_caption(n)))
    return bool(ref)


def archive_ready():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_ARCHIVE_CHAT_ID"))


def archive(n):
    """Keeps the file in the private archive channel; the caption carries the item id for lookups."""
    chat = os.environ["TELEGRAM_ARCHIVE_CHAT_ID"]
    cap = (f"<b>{html.escape(n['title'][:300])}</b>\n{html.escape(n['label'])} · {n['category']} · "
           f"{n['first_seen'][:10]}\n{links_line(n)}\n#id_{n['id']} #{n['source']}")
    ref = sent_ref(chat, send_doc(chat, n, cap))
    if ref:
        n["tg_archive"] = ref
    return bool(ref)


# ---------------------------------------------------------------- github notifications
# Each new item opens an issue in this repo. GitHub then emails the owner and pushes to the
# GitHub mobile app. Uses the workflow's own GITHUB_TOKEN, so there is nothing to set up.
def github_ready():
    # Off unless GITHUB_NOTIFY=1: issues make GitHub send emails, and the owner wants Telegram only.
    return bool(os.environ.get("GITHUB_NOTIFY") == "1" and os.environ.get("GITHUB_TOKEN")
                and os.environ.get("GITHUB_REPOSITORY"))


def gh_api(method, path, body=None):
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json", "User-Agent": UA,
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        log(f"  github {method} {path} failed: {e.code} {e.read()[:200]!r}")
    except Exception as e:
        log(f"  github {method} {path} failed: {e}")
    return None


def gh_issue(title, body, labels):
    r = gh_api("POST", "/issues", {"title": title[:250], "body": body, "labels": labels})
    if r is None:  # e.g. a label problem: try once more without labels
        r = gh_api("POST", "/issues", {"title": title[:250], "body": body})
    return r.get("number") if r else None


def mention():
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER")
    return f"\n\ncc @{owner}" if owner else ""


def md_links(n):
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    out = []
    if n.get("official_url"):
        out.append(f"[Official link]({n['official_url']})")
    if n.get("link"):
        out.append(f"[Open the page]({n['link']})")
    if pages and n.get("file"):
        out.append(f"[Saved copy]({pages}/{n['file']})")
    return " · ".join(out) or "(no link)"


def notify_github(n):
    ai = n.get("ai") or {}
    lines = [f"**{n['label']}** · `{n['category']}` · first seen {n['first_seen'][:16].replace('T', ' ')} IST", ""]
    if ai.get("note"):
        lines += [ai["note"], ""]
    if ai.get("key_dates"):
        lines += ["**Key dates**"] + [f"- {d['date']}: {d['what']}" for d in ai["key_dates"]] + [""]
    if ai.get("audience"):
        lines += [f"**For:** {ai['audience']}", ""]
    lines.append(md_links(n))
    if n.get("video"):
        lines += ["", f"🎬 Reel idea: {n['video'].get('angle') or 'worth a reel'}"]
    emoji = EMOJI.get(n["category"], "📢")
    labels = ["rgpv", n["category"]] + (["important"] if n.get("important") else [])
    num = gh_issue(f"{emoji} {n['title']}", "\n".join(lines) + mention(), labels)
    if num:
        n["gh_issue"] = num
    return bool(num)


def sync_failure_issues(failures, checked):
    """One open issue per broken source; closed again when the source works."""
    open_issues = gh_api("GET", "/issues?state=open&labels=watcher-error&per_page=100") or []
    by_source = {}
    for i in open_issues:
        m = re.match(r"Source failing: (\S+)", i.get("title", ""))
        if m:
            by_source[m.group(1)] = i["number"]
    for name, err in failures.items():
        if name not in by_source:
            gh_issue(f"Source failing: {name}",
                     f"The watcher could not read **{name}**:\n\n```\n{err[:1500]}\n```\n\n"
                     "The other sources keep working. RGPV may be down or the page layout changed. "
                     "This issue closes by itself when the source works again." + mention(),
                     ["watcher-error"])
    for name in checked:
        if name not in failures and name in by_source:
            gh_api("POST", f"/issues/{by_source[name]}/comments", {"body": "Working again."})
            gh_api("PATCH", f"/issues/{by_source[name]}", {"state": "closed"})


# ---------------------------------------------------------------- knowledge
def extract_text(n):
    """Saves the file's text to docs/kb/<id>.txt once. Free; scanned PDFs give nothing."""
    if n.get("text_checked") or not n.get("file") or not n["file"].endswith(".pdf"):
        return
    fp = DOCS / n["file"]
    if not fp.exists():
        return
    text = enrich.pdf_text(fp)
    n["text_checked"] = True
    if len(text) >= 40:
        KB.mkdir(exist_ok=True)
        (KB / f"{n['id']}.txt").write_text(text, encoding="utf-8")
        n["text_file"] = f"kb/{n['id']}.txt"


def enrich_item(n):
    """Claude note + summary + dates for a new item (costs one API call)."""
    if n.get("ai") or not enrich.ready():
        return
    fp = DOCS / n["file"] if n.get("file") else None
    text = (DOCS / n["text_file"]).read_text(encoding="utf-8") if n.get("text_file") else ""
    data = enrich.analyse(n, fp if fp and fp.exists() else None, text, log)
    if data:
        n["ai"] = data
        if data.get("video_worthy"):
            n["video"] = {"status": "pending", "angle": data.get("video_angle", "")}


def write_knowledge(items):
    """docs/knowledge.json: one compact record per item, for the support bot and other apps."""
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    out = []
    for n in items:
        ai = n.get("ai") or {}
        out.append({k: v for k, v in {
            "id": n["id"], "title": n["title"], "source": n["source"], "category": n["category"],
            "first_seen": n["first_seen"], "old": bool(n.get("backlog")),
            "summary": ai.get("summary"), "key_dates": ai.get("key_dates"),
            "audience": ai.get("audience"), "tags": ai.get("tags"),
            "official_url": n.get("official_url"), "page": n.get("link"),
            "file_url": f"{pages}/{n['file']}" if pages and n.get("file") else n.get("file"),
            "text_url": f"{pages}/{n['text_file']}" if pages and n.get("text_file") else n.get("text_file"),
            "telegram": n.get("tg_archive") or n.get("tg_post"),
        }.items() if v not in (None, [], "")})
    (DOCS / "knowledge.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                                         encoding="utf-8")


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
    write_knowledge(state["notices"])
    if os.environ.get("BUILD_KB_DB") != "1":  # paused by the owner; `python kbdb.py` still works by hand
        return
    try:
        import kbdb
        kbdb.build(state["notices"])
    except Exception as e:  # the database is a bonus; never lose notices over it
        log(f"knowledge db: {type(e).__name__}: {e}")


# ---------------------------------------------------------------- schedule
def due(schedule, now, last=None):
    """GitHub starts runs irregularly, so 'slow' and 'daily' go by time since the last check."""
    if schedule == "fast":
        return True
    if not last:
        return True
    gap = now - datetime.fromisoformat(last)
    if schedule == "slow":   # every 2 hours
        return gap >= timedelta(hours=2) - timedelta(minutes=5)
    if schedule == "daily":  # once a day, from 7 AM IST
        return now.hour >= 7 and datetime.fromisoformat(last).date() < now.date()
    return False


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="send no Telegram messages")
    ap.add_argument("--all", action="store_true", help="check every source now")
    ap.add_argument("--only", help="comma-separated source names")
    ap.add_argument("--test-note", metavar="ID", help="write the note for a saved item and print it")
    ap.add_argument("--test-post", metavar="ID", help="write the note for a saved item and post it")
    ap.add_argument("--find-chat", action="store_true", help="print chats that messaged the bot (to get TELEGRAM_CHAT_ID)")
    ap.add_argument("--test-notify", metavar="ID", help="send every notification for a saved item ('latest' = newest notice)")
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    FILES.mkdir(exist_ok=True)
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"notices": []}
    for n in state["notices"]:  # upgrade items from the first version
        n.setdefault("source", "home")
        n.setdefault("label", "Notice")
    if args.find_chat:
        return find_chat()
    if args.test_notify:
        return test_notify(state, args.test_notify)
    test_id = args.test_note or args.test_post
    if test_id:
        return test_item(state, test_id, post=bool(args.test_post))
    seeded = set(state.setdefault("sources_seeded", sorted({n["source"] for n in state["notices"]})))
    known = {n["id"] for n in state["notices"]}

    now = datetime.now(IST)
    if args.only:
        names = [s.strip() for s in args.only.split(",")]
    else:
        last = state.setdefault("last_check", {})
        names = [s for s, (_, sched, _, _) in S.SOURCES.items()
                 if args.all or s not in seeded or due(sched, now, last.get(s))]
    log("checking:", ", ".join(names))

    client = Client()
    to_alert, failures = [], {}
    try:
        home = client.get_text(S.RGPV)
    except Exception as e:  # RGPV down: one alert, and only the diploma site is checked
        log(f"[rgpv.ac.in] FAILED: {e}")
        failures["rgpv.ac.in"] = str(e)
        home = ""
        names = [n for n in names if n == "diploma"]
    ctx = {"home": home,
           "common": {S.absolute(S.RGPV, h) for h, _, _ in S.anchors(home) if h and not h.startswith("javascript")}}

    for name in names:
        fetch, _sched, default_cat, label = S.SOURCES[name]
        first = name not in seeded
        try:
            found = fetch(client, ctx)
        except Exception as e:
            log(f"[{name}] FAILED: {e}")
            failures[name] = str(e)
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
        if backlog and not first and github_ready() and not args.dry_run:
            gh_issue(f"⚠️ {len(new)} new items at once in {label}",
                     "Saved without separate alerts; the RGPV page may have been reorganised. "
                     f"See the [list]({os.environ.get('PAGES_BASE_URL', '')}/)." + mention(), ["rgpv"])
        if backlog and not first and telegram_ready() and not args.dry_run:
            send_text(f"⚠️ RGPV watcher: {len(new)} new items at once in <b>{html.escape(label)}</b>. "
                      "Saved without separate alerts; the page may have been reorganised.")
        seeded.add(name)
        state.setdefault("last_check", {})[name] = stamp
        state["sources_seeded"] = sorted(seeded)
        save_state(state)  # after each source, so a crash loses nothing

    for n in state["notices"]:  # free, local: pull text out of every saved PDF once
        extract_text(n)
    save_state(state)
    all_new = to_alert
    to_alert = [n for n in all_new if wanted_alert(n)]
    if len(to_alert) < len(all_new):
        log(f"not alerted (not exam-related, saved only): {len(all_new) - len(to_alert)}")
    if to_alert and not args.dry_run:
        for n in to_alert[:MAX_ALERTS]:
            enrich_item(n)
            if n.get("ai"):
                n["whatsapp"] = "pending"   # picked up by the Social Hub on the laptop
        save_state(state)

    if to_alert and github_ready() and not args.dry_run:
        for n in to_alert[:MAX_ALERTS]:
            log(f"  github: {'issue opened' if notify_github(n) else 'NOT opened'} - {n['title'][:60]}")
            time.sleep(2)  # GitHub limits how fast issues can be created
        rest = to_alert[MAX_ALERTS:]
        if rest:
            gh_issue(f"📢 {len(rest)} more RGPV updates",
                     "\n".join(f"- {n['title']} ({md_links(n)})" for n in rest[:60]) + mention(), ["rgpv"])
        save_state(state)
    if github_ready() and not args.dry_run:
        sync_failure_issues(failures, names + ([] if "rgpv.ac.in" in failures else ["rgpv.ac.in"]))

    if to_alert and telegram_ready() and not args.dry_run:
        for n in to_alert[:MAX_ALERTS]:
            n["alerted"] = alert(n)
            log(f"  telegram: {'sent' if n['alerted'] else 'NOT sent'} - {n['title'][:60]}")
            time.sleep(1)
        rest = to_alert[MAX_ALERTS:]
        if rest:
            more = (f"…and {len(rest)} more RGPV updates:\n" +
                    "\n".join(f"• {html.escape(n['title'][:120])}" for n in rest[:40]))
            send_text(more)
            send_extra(lambda c: send_text(more, c))
        save_state(state)
    elif to_alert:
        log(f"{len(to_alert)} new items; Telegram {'skipped (dry run)' if args.dry_run else 'not set up'}")

    if archive_ready() and not args.dry_run:
        # new items first, then the older saved files, a few per run
        fresh = {n["id"] for n in to_alert}
        waiting = [n for n in to_alert if n.get("file")] + \
                  [n for n in state["notices"] if n.get("file") and n["id"] not in fresh]
        done = 0
        for n in waiting:
            if done >= MAX_ARCHIVE:
                break
            if n.get("tg_archive") or not file_path(n):
                continue
            ok = archive(n)
            done += 1
            if not ok:
                log(f"  archive: NOT sent - {n['title'][:60]}")
            time.sleep(3)  # Telegram allows ~20 messages a minute in one channel
        left = sum(1 for n in state["notices"] if n.get("file") and not n.get("tg_archive") and file_path(n))
        log(f"archive: {done} files sent, {left} still to send")
        save_state(state)

    log(f"done: {client.count} requests to RGPV, {len(all_new)} new ({len(to_alert)} alerted), failed: {', '.join(failures) or 'none'}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"new_count={len(all_new)}\n")
            fh.write(f"important_count={sum(n['important'] for n in all_new)}\n")
    # A failed source is only logged: a red run makes GitHub send an email, and RGPV
    # often refuses a request for a few minutes. The next run 5 minutes later tries again.
    if failures:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(f"Could not check: {', '.join(failures)}\n")
    return 0


def test_item(state, item_id_, post):
    n = next((x for x in state["notices"] if x["id"] == item_id_), None)
    if not n:
        log(f"no saved item with id {item_id_}")
        return 1
    if not enrich.ready():
        log("ANTHROPIC_API_KEY is not set: showing the plain template")
    extract_text(n)
    n2 = dict(n, ai=None)
    enrich_item(n2)
    print(post_caption(n2))
    print(json.dumps(n2.get("ai"), ensure_ascii=False, indent=2))
    if post:
        if not telegram_ready():
            log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
            return 1
        log("posted" if alert(n2) else "NOT posted")
    return 0


def find_chat():
    """List chats that messaged the bot, so the owner can copy the chat ID.
    Writes the answer to the run's summary page too. Never fails the run."""
    def say(text):
        log(text)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n\n")

    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        say("**No bot token.** Add the secret `TELEGRAM_BOT_TOKEN` (Settings -> Secrets and variables -> "
            "Actions), spelled exactly like that, then run this again.")
        return 0
    me = tg_call("getMe", {})
    if not me:
        say("**The bot token was rejected by Telegram.** Copy it again from @BotFather (the whole "
            "`123456:ABC...` line, no spaces) and update the `TELEGRAM_BOT_TOKEN` secret.")
        return 0
    say(f"Bot found: @{me.get('username')}")
    tg_call("deleteWebhook", {})  # getUpdates returns nothing while a webhook is set
    updates = tg_call("getUpdates", {"limit": "100"}) or []
    chats = {}
    for u in updates:
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            c = (u.get(key) or {}).get("chat")
            if c:
                name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) \
                    or c.get("username")
                chats[c["id"]] = f"{name} ({c['type']})"
    if not chats:
        say(f"**No messages yet.** In Telegram open @{me.get('username')}, press Start, send `hi`, "
            "then run this again within a day.")
        return 0
    if telegram_ready():  # the run page is public, so names and ids go to the owner's chat only
        lines = [f"<code>{cid}</code> - {html.escape(str(name))}" for cid, name in chats.items()]
        if send_text("Chats that messaged this bot:\n" + "\n".join(lines)):
            say(f"Found {len(chats)} chat(s). The ids were sent to your Telegram chat with the bot.")
        else:
            say("Found chats, but could not send the ids to your Telegram chat.")
        return 0
    for cid, name in chats.items():
        say(f"chat id `{cid}`  ->  {name}")
    return 0


def test_notify(state, item_id_):
    """Sends one saved item through every channel that is set up, marked as a test."""
    pool = [x for x in state["notices"] if x["source"] == "home"] or state["notices"]
    n = pool[0] if item_id_ == "latest" else next((x for x in state["notices"] if x["id"] == item_id_), None)
    if not n:
        log(f"no saved item with id {item_id_}")
        return 1
    n = dict(n, title="[TEST] " + n["title"], ai=None)
    extract_text(n)
    enrich_item(n)
    ok = True
    if github_ready():
        r = notify_github(n)
        log(f"github issue: {'#' + str(n.get('gh_issue')) if r else 'FAILED'}")
        ok &= r
    else:
        log("github: not available (runs only inside GitHub Actions)")
    if telegram_ready():
        r = alert(n)
        log(f"telegram post: {'sent' if r else 'FAILED'}")
        ok &= r
    else:
        log("telegram: not set up (no TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
