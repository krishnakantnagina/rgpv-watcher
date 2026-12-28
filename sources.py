"""Where the watcher looks on the RGPV websites.

Each source returns a list of Found items. An item knows how to get its file:
either a plain URL, or an ASP.NET "postback" (pressing a button on the page),
which is only done for items that are new.
"""
from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Optional

RGPV = "https://www.rgpv.ac.in/"
DIPLOMA = "https://www.rgpvdiploma.in/"
RESULT = "http://result.rgpv.ac.in/result/programselect.aspx?id=$%25"
TT_PAGE = RGPV + "Uni/frm_ViewTT.aspx?id=$%25"
SCHEME_PAGE = RGPV + "Uni/frm_ViewScheme.aspx"

FILE_EXT = r"\.(?:pdf|docx?|xlsx?|pptx?|jpe?g|png|zip)$"
GENERIC_TEXT = re.compile(r"^(click here.*|download|view|here|read more|pdf|new)?$", re.I)


@dataclass
class Found:
    key: str                     # unique within the source
    title: str
    url: Optional[str] = None    # direct file URL, if known
    resolve: Optional[Callable[[], tuple]] = field(default=None, repr=False)  # -> (url, data, ctype)
    link: Optional[str] = None   # page to send people to when there is no file


# ---------------------------------------------------------------- helpers
def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def anchors(page: str):
    """(href, text, title-attribute) for every <a> on the page."""
    for attrs, text in re.findall(r"<a\b([^>]*)>(.*?)</a>", page, re.S | re.I):
        href = re.search(r'href\s*=\s*"([^"]*)"', attrs) or re.search(r"href\s*=\s*'([^']*)'", attrs)
        title = re.search(r'title\s*=\s*"([^"]*)"', attrs)
        yield (html.unescape(href.group(1)) if href else "", clean(text),
               clean(title.group(1)) if title else "")


def absolute(base: str, href: str) -> str:
    href = href.strip().replace("\\", "/")
    url = urllib.parse.urljoin(base, href)
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/")))


def is_file(url: str) -> bool:
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    return bool(re.search(FILE_EXT, path, re.I)) or "frm_download_file" in url


def best_title(text: str, title_attr: str, url: str) -> str:
    if text and not GENERIC_TEXT.match(text):
        return text
    if title_attr:
        return title_attr
    name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    return re.sub(r"[_-]+", " ", name.rsplit(".", 1)[0]).strip() or url


def form_fields(page: str) -> dict:
    """Hidden inputs plus the current value of every dropdown, as the browser would send."""
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page))
    for name, body in re.findall(r'<select name="([^"]+)"(.*?)</select>', page, re.S):
        m = (re.search(r'<option selected="selected" value="([^"]*)"', body)
             or re.search(r'<option[^>]*value="([^"]*)"', body))
        if m:
            fields[name] = html.unescape(m.group(1))
    return {k: html.unescape(v) for k, v in fields.items()}


def select_name(page: str, suffix: str) -> Optional[str]:
    m = re.search(r'<select name="([^"]*' + re.escape(suffix) + r')"', page)
    return m.group(1) if m else None


def option_value(page: str, select: str, label: str) -> Optional[str]:
    body = re.search(r'<select name="' + re.escape(select) + r'"(.*?)</select>', page, re.S)
    if not body:
        return None
    for value, text in re.findall(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', body.group(1), re.S):
        if clean(text).lower() == label.lower():
            return value
    return None


def postback(client, url, page, target, extra=None):
    fields = form_fields(page)
    fields.update(extra or {})
    fields["__EVENTTARGET"] = target
    fields["__EVENTARGUMENT"] = ""
    return client.post(url, fields)


OPEN_RE = re.compile(r"""window\.open\(\s*["']([^"']+)["']""")


def resolver(client, url, page, target, extra=None):
    """A function that presses a postback button and returns (file_url, data, ctype)."""
    def run():
        body, ctype = postback(client, url, page, target, extra)
        if "text/html" not in ctype:                  # the reply is the file itself
            return None, body, ctype
        text = body.decode("utf-8", "ignore")
        for cand in OPEN_RE.findall(text):
            if is_file(cand) or "Filepath" in cand:
                return absolute(url, html.unescape(cand)), None, None
        return None, None, None
    return run


def postback_links(page: str):
    """(target, text) for list links that work by postback, skipping the page's own buttons."""
    out = []
    for target, text in re.findall(
            r"href=\"javascript:__doPostBack\((?:'|&#39;)([^'&]+)(?:'|&#39;)[^\"]*\"[^>]*>(.*?)</a>", page, re.S):
        t = clean(text)
        if len(t) > 3 and not re.search(r"lnkSearch|lnkClose|lnkbtnClick$", target) and t.lower() != "search":
            out.append((target, t))
    return out


def dedupe_keys(items: list[Found]) -> list[Found]:
    """Same title twice in one list (RGPV does this) -> key#2, key#3."""
    seen: dict[str, int] = {}
    for it in items:
        n = seen.get(it.key, 0) + 1
        seen[it.key] = n
        if n > 1:
            it.key = f"{it.key}#{n}"
    return items


# ---------------------------------------------------------------- sources
NOTICE_RE = re.compile(
    r"<a id=\"UcImpNotice1_Repeater1_LbnTitle_(\d+)\"[^>]*"
    r"href=\"javascript:__doPostBack\((?:'|&#39;)([^'&]+)(?:'|&#39;)[^>]*>(.*?)</a>", re.S)


def home_notices(client, ctx):
    page = ctx["home"]
    out = []
    for _pos, target, title in NOTICE_RE.findall(page):
        out.append(Found(key=clean(title), title=clean(title),
                         resolve=resolver(client, RGPV, page, target)))
    if not out:
        raise RuntimeError("no notices found on the homepage; the layout may have changed")
    return out


def link_page(path, base=RGPV, use_common=True):
    """A page whose list is plain links to files. Menu/footer links are skipped."""
    def fetch(client, ctx):
        url = base + path
        page = client.get_text(url)
        out = []
        for href, text, title in anchors(page):
            if not href or href.startswith(("javascript", "#", "mailto")):
                continue
            full = absolute(url, href)
            if not is_file(full) or (use_common and full in ctx["common"]):
                continue
            out.append(Found(key=full, title=best_title(text, title, full), url=full))
        # lists that open files by postback (e.g. the ordinance page)
        for target, text in postback_links(page):
            out.append(Found(key=text, title=text, link=url, resolve=resolver(client, url, page, target)))
        return dedupe_keys(out)
    return fetch


def program_labels(page: str, select: str) -> list:
    """Every program in a dropdown, as shown (RGPV adds and renames programs)."""
    body = re.search(r'<select name="' + re.escape(select) + r'"(.*?)</select>', page, re.S)
    labels = []
    for value, text in re.findall(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', body.group(1) if body else "", re.S):
        label = clean(text)
        if value.strip() not in ("", "0", "-1") and label and not label.lower().startswith("select"):
            labels.append(label)
    return labels


def timetable(programs=None, exclude=()):
    """programs=None: every program in the page's dropdown except `exclude`."""
    def fetch(client, ctx):
        out = []
        first = client.get_text(TT_PAGE)
        sel = select_name(first, "drpProgram")
        if not sel:
            raise RuntimeError("timetable page: program list not found")
        wanted = programs
        if wanted is None:
            skip = {e.lower() for e in exclude}
            wanted = [p for p in program_labels(first, sel) if p.lower() not in skip]
        for prog in wanted:
            val = option_value(first, sel, prog)
            if not val:
                raise RuntimeError(f"timetable page: program {prog!r} not found")
            page = postback(client, TT_PAGE, first, sel, {sel: val})[0].decode("utf-8", "ignore")
            grid = re.search(r'id="ContentPlaceHolder1_gvViewAct"(.*?)</table>', page, re.S)
            body = grid.group(1) if grid else ""
            items = []
            for target, text in postback_links(body):
                items.append(Found(key=f"{prog}|{text}", title=f"{prog}: {text}", link=TT_PAGE,
                                   resolve=resolver(client, TT_PAGE, page, target, {sel: val})))
            for href, text, title in anchors(body):
                if href and not href.startswith("javascript"):
                    full = absolute(TT_PAGE, href)
                    t = best_title(text, title, full)
                    items.append(Found(key=f"{prog}|{t}", title=f"{prog}: {t}", url=full))
            if not items:  # rows without links: still worth knowing
                for row in re.findall(r"<tr.*?</tr>", body, re.S):
                    t = clean(row)
                    if t and "No Time Table Found" not in t:
                        items.append(Found(key=f"{prog}|{t}", title=f"{prog}: {t}", link=TT_PAGE))
            out += dedupe_keys(items)
        return out
    return fetch


def scheme(programs):
    def fetch(client, ctx):
        out = []
        for prog in programs:
            page = client.get_text(SCHEME_PAGE)
            sel = select_name(page, "drpProgram")
            typ = select_name(page, "drpUploadType")
            val = option_value(page, sel, prog)
            if not (sel and typ and val):
                raise RuntimeError(f"syllabus page: program {prog!r} not found")
            for kind, kval in (("Scheme", option_value(page, typ, "Scheme")),
                               ("Syllabus", option_value(page, typ, "Syllabus"))):
                extra = {sel: val, typ: kval}
                p = postback(client, SCHEME_PAGE, page, typ if kind == "Syllabus" else sel, extra)[0]
                p = p.decode("utf-8", "ignore")
                items = [Found(key=f"{prog}|{kind}|{t}", title=f"{prog} {kind.lower()}: {t}", link=SCHEME_PAGE,
                               resolve=resolver(client, SCHEME_PAGE, p, target, extra))
                         for target, t in postback_links(p) if "gvViewAct" in target]
                out += dedupe_keys(items)
        return out
    return fetch


def results(client, ctx):
    page = client.get_text(RESULT)
    out = []
    for label in re.findall(r"<label[^>]*>(.*?)</label>", page, re.S):
        t = clean(label)
        if t:
            out.append(Found(key=f"program|{t}", title=f"Results: program {t}", link=RESULT))
    for _target, t in postback_links(page) + [("", t) for h, t, _ in anchors(page) if "result" in t.lower()]:
        out.append(Found(key=f"link|{t}", title=f"Results page: {t}", link=RESULT))
    if not out:
        raise RuntimeError("results page: nothing found; the layout may have changed")
    return dedupe_keys(out)


# name -> (fetch function, schedule, default category, label shown to people)
TT_FAST = ["B.Tech", "B.Pharm.(PCI)", "B.Pharm", "Diploma", "MCA", "MCA Dual Degree", "MBA",
           "MBA Integrated", "M.Tech.", "M.Pharm. PCI", "Pharm D."]

SOURCES = {
    "home":      (home_notices, "fast", None, "Notice"),
    "calendar":  (link_page("Academics/frm_AcademicCalender.aspx"), "fast", "calendar", "Academic calendar"),
    "results":   (results, "fast", "result", "Results"),
    "diploma":   (link_page("", base=DIPLOMA, use_common=False), "fast", None, "Diploma (rgpvdiploma.in)"),
    # Fast: the big programs. RGPV files the B.Pharmacy exams under "B.Pharm.(PCI)", not "B.Pharm".
    "timetable": (timetable(TT_FAST), "fast", "timetable", "Time table"),
    # Every other program in RGPV's dropdown (M.Tech part time, Ph.D., B.Arch ...), every 2 hours.
    "timetable_all": (timetable(None, exclude=TT_FAST), "slow", "timetable", "Time table (other programs)"),
    "syllabus":  (scheme(["B.Tech"]), "slow", "syllabus", "Syllabus / scheme"),
    "forms":     (link_page("Exam/DownloadForms.aspx"), "daily", "forms", "Download forms"),
    "ordinance": (link_page("AboutRGTU/frm_ViewOrdinance.aspx"), "daily", "rules", "Ordinance"),
    "fees":      (link_page("AboutRGTU/fee_structures.aspx"), "daily", "admission", "Fee structure"),
    "admission": (link_page("Admission/UndergraduateAdmission.aspx"), "daily", "admission", "Admission"),
    "welfare":   (link_page("Stu/StudentWelfare.aspx"), "daily", "other", "Student welfare"),
}
