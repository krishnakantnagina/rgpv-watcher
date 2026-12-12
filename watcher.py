"""RGPV notice watcher.

Checks the "Important Notice" box on https://www.rgpv.ac.in/, finds notices it
has not seen before, downloads their PDFs, sends a Telegram alert, and writes
docs/notices.json + docs/feed.xml (served by GitHub Pages as a free API).

Standard library only, so it runs anywhere Python 3.9+ runs.

Usage:
    python watcher.py            # normal run
    python watcher.py --dry-run  # find + download, but send no Telegram messages
    python watcher.py --no-download

Environment (optional):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   -> alerts go to this chat/channel
    PAGES_BASE_URL                         -> e.g. https://<user>.github.io/rgpv-watcher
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

BASE = "https://www.rgpv.ac.in/"
UA = "Mozilla/5.0 (compatible; PaperwalaNoticeWatcher/1.0)"
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
FILES = DOCS / "files"
STATE = DOCS / "notices.json"
IST = timezone(timedelta(hours=5, minutes=30))
DELAY = 3  # seconds between requests to RGPV: be gentle, they rate-limit
MAX_TG_FILE = 49 * 1024 * 1024  # Telegram bot upload limit is 50 MB

CATEGORIES = [  # first match wins
    ("timetable", r"time ?table|date ?sheet|schedule|revised dates?"),
    ("result", r"\bresults?\b|revaluation|re-?totall?ing|persuasion|challenge|marks? ?sheets?|degree|digilocker"),
    ("exam", r"exam|examination|entrance test|admit card|enrol?ment|practical|back ?paper|atkt|supplementary"),
    ("admission", r"admission|counsell?ing|counseling|registration"),
    ("scholarship", r"scholarship|fellowship|stipend"),
    ("sports", r"sports?|cultural|hockey|cricket|kho|basketball|competition|compitition|tournament"),
]
IMPORTANT = {"timetable", "result", "exam", "admission", "scholarship"}
EMOJI = {"timetable": "🗓", "result": "📊", "exam": "📝", "admission": "🎓",
         "scholarship": "💰", "sports": "🏅", "other": "📢"}


def log(*a):
    print(datetime.now(IST).strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- HTTP
class Client:
    def __init__(self):
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.last = 0.0

    def _open(self, url, data=None, tries=3):
        for i in range(tries):
            wait = DELAY - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
                with self.op.open(req, timeout=60) as r:
                    return r.read(), r.headers.get("Content-Type", "")
            except (urllib.error.URLError, TimeoutError) as e:
                log(f"  request failed ({e}); retry {i + 1}/{tries}")
                time.sleep(10 * (i + 1))
        raise RuntimeError(f"could not fetch {url}")

    def get(self, url):
        return self._open(url)

    def post(self, url, fields):
        return self._open(url, urllib.parse.urlencode(fields).encode())


# ---------------------------------------------------------------- parsing
NOTICE_RE = re.compile(
    r"<a id=\"UcImpNotice1_Repeater1_LbnTitle_(\d+)\"[^>]*"
    r"href=\"javascript:__doPostBack\((?:'|&#39;)([^'&]+)(?:'|&#39;)[^>]*>(.*?)</a>(.{0,400}?)</li>", re.S)
HIDDEN_RE = re.compile(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"')
OPEN_RE = re.compile(r"window\.open\(\"([^\"]*frm_download_file\.aspx\?Filepath=[^\"]+)\"")


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def parse_notices(page):
    out = []
    for pos, target, title, tail in NOTICE_RE.findall(page):
        out.append({"pos": int(pos), "target": target, "title": clean(title),
                    "marked_new": "new_icon_blink" in tail})
    return out


def notice_id(title):
    return hashlib.sha1(title.lower().encode()).hexdigest()[:12]


def categorise(title):
    t = title.lower()
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return "other"


def resolve_file(client, page, target):
    """Press the notice's ASP.NET postback button; the reply opens the file."""
    fields = dict(HIDDEN_RE.findall(page))
    fields["__EVENTTARGET"] = target
    fields["__EVENTARGUMENT"] = ""
    body, _ = client.post(BASE, fields)
    m = OPEN_RE.search(body.decode("utf-8", "ignore"))
    if not m:
        return None
    rel = html.unescape(m.group(1))
    path = rel.split("Filepath=", 1)[1]
    return BASE + "UC/frm_download_file.aspx?Filepath=" + urllib.parse.quote(path, safe="/")


def safe_name(nid, url):
    path = urllib.parse.unquote(url.split("Filepath=", 1)[1])
    ext = os.path.splitext(path)[1].lower() or ".pdf"
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        ext = ".bin"
    return f"{nid}{ext}"


# ---------------------------------------------------------------- telegram
def tg_call(method, fields, file_path=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    if file_path:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
                     f"filename=\"{file_path.name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode())
        parts.append(file_path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        data = b"".join(parts)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    else:
        data = urllib.parse.urlencode(fields).encode()
        headers = {}
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r).get("ok", False)
    except urllib.error.HTTPError as e:
        log(f"  telegram {method} failed: {e.code} {e.read()[:200]!r}")
        return False


def alert(n, file_path):
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (chat and os.environ.get("TELEGRAM_BOT_TOKEN")):
        return False
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    lines = [f"{EMOJI.get(n['category'], '📢')} <b>RGPV: new notice</b>", "",
             html.escape(n["title"]), ""]
    if n.get("official_url"):
        lines.append(f'<a href="{html.escape(n["official_url"])}">Official PDF (rgpv.ac.in)</a>')
    if pages and n.get("file"):
        lines.append(f'<a href="{pages}/{n["file"]}">Saved copy</a>')
    text = "\n".join(lines)
    if file_path and file_path.exists() and file_path.stat().st_size < MAX_TG_FILE:
        ok = tg_call("sendDocument", {"chat_id": chat, "caption": text[:1024],
                                      "parse_mode": "HTML"}, file_path)
        if ok:
            return True
    return tg_call("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"})


# ---------------------------------------------------------------- outputs
def write_feed(notices):
    pages = os.environ.get("PAGES_BASE_URL", "").rstrip("/")
    items = []
    for n in notices[:50]:
        link = n.get("official_url") or BASE
        if pages and n.get("file"):
            link = f"{pages}/{n['file']}"
        when = datetime.fromisoformat(n["first_seen"])
        items.append(
            "<item>"
            f"<title>{html.escape(n['title'])}</title>"
            f"<link>{html.escape(link)}</link>"
            f"<guid isPermaLink=\"false\">{n['id']}</guid>"
            f"<category>{n['category']}</category>"
            f"<pubDate>{format_datetime(when)}</pubDate>"
            "</item>")
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
           "<title>RGPV notices (unofficial watcher)</title>"
           f"<link>{BASE}</link><description>New notices from rgpv.ac.in</description>"
           + "".join(items) + "</channel></rss>\n")
    (DOCS / "feed.xml").write_text(xml, encoding="utf-8")


def save_state(state):
    state["notices"].sort(key=lambda n: n["first_seen"], reverse=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_feed(state["notices"])


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="send no Telegram messages")
    ap.add_argument("--no-download", action="store_true", help="do not save files")
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    FILES.mkdir(exist_ok=True)
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"notices": []}
    known = {n["id"] for n in state["notices"]}
    first_run = not state["notices"]

    client = Client()
    body, _ = client.get(BASE)
    page = body.decode("utf-8", "ignore")
    found = parse_notices(page)
    if not found:
        log("ERROR: no notices found on the homepage. The page layout may have changed.")
        return 2
    log(f"{len(found)} notices on the homepage")

    new = [f for f in found if notice_id(f["title"]) not in known]
    if not new:
        log("nothing new")  # write nothing, so the repo only changes when RGPV does
        return 0
    log(f"{len(new)} new" + (" (first run: saving all, no alerts)" if first_run else ""))

    added = []
    for f in sorted(new, key=lambda x: x["pos"], reverse=True):  # oldest first
        nid = notice_id(f["title"])
        n = {"id": nid, "title": f["title"], "category": categorise(f["title"]),
             "first_seen": datetime.now(IST).isoformat(timespec="seconds"),
             "official_url": None, "file": None, "sha256": None, "alerted": False}
        n["important"] = n["category"] in IMPORTANT
        log(f"- [{n['category']}] {n['title']}")
        try:
            n["official_url"] = resolve_file(client, page, f["target"])
            if n["official_url"] and not args.no_download:
                data, ctype = client.get(n["official_url"])
                if data and "text/html" not in ctype:
                    name = safe_name(nid, n["official_url"])
                    (FILES / name).write_bytes(data)
                    n["file"] = f"files/{name}"
                    n["sha256"] = hashlib.sha256(data).hexdigest()
                    log(f"  saved {name} ({len(data) // 1024} KB)")
                else:
                    log("  download returned a web page, not a file; keeping the link only")
            elif not n["official_url"]:
                log("  text-only notice (no file)")
        except Exception as e:  # keep going: one bad notice must not stop the rest
            log(f"  could not get the file: {e}")
        state["notices"].append(n)
        added.append(n)
        save_state(state)  # save after each one, so a crash loses nothing

    if not first_run and not args.dry_run:
        for n in added:
            fp = DOCS / n["file"] if n["file"] else None
            n["alerted"] = alert(n, fp)
            log(f"  telegram: {'sent' if n['alerted'] else 'not sent'} - {n['title'][:60]}")
            time.sleep(1)

    state["checked_at"] = datetime.now(IST).isoformat(timespec="seconds")
    save_state(state)

    # Tell GitHub Actions / n8n / the video agent what happened.
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"new_count={len(added)}\n")
            fh.write(f"important_count={sum(n['important'] for n in added)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
