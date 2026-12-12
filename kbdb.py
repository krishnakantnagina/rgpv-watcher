"""Builds docs/rgpv.db: the knowledge database the future support bot will answer from.

Rebuilt from scratch on every run from notices.json and docs/kb/*.txt, so changing the
structure here never needs a migration. Everything is free (no API calls). Claude's notes,
when present, add a summary, key dates and likely student questions.

Design (from reading how university chatbots and RAG systems are built):
- Exact facts first: dates, programs, semesters live in their own tables, so "when is the
  B.Tech 3rd sem exam?" is a query, not a guess (table-augmented answers beat plain RAG
  for dates and deadlines).
- Questions tier: generated question/answer pairs per notice (the FAQ tier).
- Text tier: chunks of the PDF text, each with the notice's title, type and date
  written in front ("contextual" chunks), searched with SQLite FTS5 / BM25.
- Every row points back to its notice, so each answer can cite the official link.
- Freshness: each notice keeps when it was first seen, and related notices (revised,
  corrigendum, same title) are linked so the bot can prefer the newest one.

Use:  python kbdb.py            rebuild docs/rgpv.db
      python kbdb.py search "btech exam form"   try a search
"""
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
DB = DOCS / "rgpv.db"
SCHEMA_VERSION = 1
CHUNK_CHARS = 1200

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE notices (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT, source_label TEXT, category TEXT,
  first_seen TEXT, is_old INTEGER, important INTEGER,
  official_url TEXT, page_url TEXT, file TEXT, text_file TEXT, has_text INTEGER,
  summary TEXT, note TEXT, audience TEXT, telegram TEXT
);
CREATE TABLE chunks (
  id INTEGER PRIMARY KEY, notice_id TEXT REFERENCES notices(id), n INTEGER,
  context TEXT, text TEXT
);
CREATE TABLE dates (
  notice_id TEXT REFERENCES notices(id), day TEXT, raw TEXT, what TEXT, origin TEXT
);
CREATE TABLE facets (notice_id TEXT REFERENCES notices(id), kind TEXT, value TEXT,
  PRIMARY KEY (notice_id, kind, value));
CREATE TABLE questions (notice_id TEXT REFERENCES notices(id), question TEXT, answer TEXT);
CREATE TABLE related (notice_id TEXT, other_id TEXT, why TEXT, score REAL);
CREATE INDEX dates_day ON dates(day);
CREATE INDEX facets_kv ON facets(kind, value);
CREATE VIRTUAL TABLE search USING fts5(
  notice_id UNINDEXED, kind UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2'
);
"""

MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}

# what a notice is about: (kind, value, regex). Case-insensitive, matched on title + text.
FACETS = [
    ("program", "B.Tech/BE", r"\bb\.?\s?tech\b|(?-i:\bB\.?E\.?\b)(?=[\s/-])|bachelor of (?:technology|engineering)"),
    ("program", "M.Tech/ME", r"\bm\.?\s?tech\b|(?-i:\bM\.E\.?|\bME\b)(?=[\s/-]*(?:\(|in\b|program|course|degree))"),
    ("program", "MBA", r"\bmba\b"),
    ("program", "MCA", r"\bmca\b"),
    ("program", "BCA", r"\bbca\b"),
    ("program", "B.Pharm", r"\bb\.?\s?pharm"),
    ("program", "M.Pharm", r"\bm\.?\s?pharm"),
    ("program", "B.Arch", r"\bb\.?\s?arch"),
    ("program", "M.Arch", r"\bm\.?\s?arch"),
    ("program", "Diploma", r"\bdiploma\b|polytechnic"),
    ("program", "PhD", r"\bph\.?\s?d\b"),
    ("program", "Dual degree", r"dual degree"),
    ("exam", "Main", r"\bmain exam|\bregular (?:exam|student)"),
    ("exam", "ATKT/Supplementary", r"\ba\.?t\.?k\.?t\b|supplementary|\bex[- ]?student"),
    ("exam", "Revaluation", r"revaluation|re-?evaluation|retotal"),
    ("exam", "Practical", r"practical|\bviva\b"),
    ("exam", "Special", r"special exam|special examination"),
    ("scheme", "Grading/CBGS", r"\bcbgs\b|grading system"),
    ("scheme", "CBCS", r"\bcbcs\b"),
    ("scheme", "AICTE flexible", r"\baicte\b.*flexible|flexible curricul"),
    ("branch", "CSE", r"(?-i:\bCSE?\b)|computer science"),
    ("branch", "IT", r"(?-i:\bIT\b)|information technology"),
    ("branch", "AIML/DS", r"\bai\s?&?\s?ml\b|\baiml\b|artificial intelligence|data science"),
    ("branch", "EC", r"(?-i:\bEC\b)|electronics (?:&|and) comm"),
    ("branch", "EE/EX", r"(?-i:\bE[EX]\b)|electrical"),
    ("branch", "ME", r"(?-i:\bME\b)|mechanical"),
    ("branch", "CE", r"(?-i:\bCE\b)|civil"),
    ("topic", "Exam form", r"exam(?:ination)? form|form fill|filling of form"),
    ("topic", "Time table", r"time\s?-?table|date\s?sheet|schedule of exam"),
    ("topic", "Result", r"\bresults?\b"),
    ("topic", "Admit card", r"admit card|hall ticket|roll no"),
    ("topic", "Fees", r"\bfees?\b|payment|challan"),
    ("topic", "Scholarship", r"scholarship"),
    ("topic", "Admission", r"admission|counsell?ing"),
    ("topic", "Holiday", r"holiday|vacation|closed"),
    ("topic", "Syllabus", r"syllabus|scheme of (?:exam|study)"),
    ("topic", "Ragging", r"ragging"),
]
FACETS = [(k, v, re.compile(p, re.I)) for k, v, p in FACETS]

ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
SEM_RE = re.compile(r"\b(\d{1,2}|i{1,3}|iv|vi{0,3}|ix|x)(?:st|nd|rd|th)?\s*(?:sem(?:ester)?)\b"
                    r"|\bsem(?:ester)?\s*[-:]?\s*(\d{1,2}|i{1,3}|iv|vi{0,3}|ix|x)\b", re.I)

D_NUM = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{2})\b")
D_TXT = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?[\s.-]*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                   r"[a-z]*[\s.,-]*(\d{4})\b", re.I)
D_TXT2 = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)


def iso(y, m, d):
    y = int(y)
    if y < 100:
        y += 2000
    try:
        return date(y, int(m), int(d)).isoformat() if 2000 <= y <= 2100 else None
    except ValueError:
        return None


def find_dates(text):
    """(iso day, raw text, nearby words) for every date written in the text."""
    out, seen = [], set()
    for rx, order in ((D_NUM, "dmy"), (D_TXT, "dMy"), (D_TXT2, "Mdy")):
        for m in rx.finditer(text):
            a, b, c = m.groups()
            if order == "dmy":
                day = iso(c, b, a)
            elif order == "dMy":
                day = iso(c, MONTHS[b[:3].lower()], a)
            else:
                day = iso(c, MONTHS[a[:3].lower()], b)
            if not day or (day, m.start()) in seen:
                continue
            seen.add((day, m.start()))
            near = text[max(0, m.start() - 90): m.end() + 40]
            out.append((day, m.group(0), " ".join(near.split())))
    return out


def semesters(text):
    found = set()
    for m in SEM_RE.finditer(text):
        v = (m.group(1) or m.group(2)).lower()
        n = int(v) if v.isdigit() else ROMAN.get(v)
        if n and 1 <= n <= 10:
            found.add(n)
    return sorted(found)


def chunks(text):
    """Split on blank lines / line ends into pieces of about CHUNK_CHARS."""
    parts, cur = [], ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(cur) + len(line) > CHUNK_CHARS and cur:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


def norm_title(t):
    t = re.sub(r"\(?\b(revised|corrigendum|amended|updated|modified|new|final|notice|regarding)\b\)?", " ", t, flags=re.I)
    t = re.sub(r"\d+[./-]\d+[./-]\d+", " ", t)
    return set(w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 1)


def build(items, db_path=DB):
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    counts = {"notices": 0, "chunks": 0, "dates": 0, "facets": 0, "questions": 0, "related": 0}

    for n in items:
        ai = n.get("ai") or {}
        text = ""
        if n.get("text_file") and (DOCS / n["text_file"]).exists():
            text = (DOCS / n["text_file"]).read_text(encoding="utf-8", errors="replace")
        con.execute("INSERT INTO notices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            n["id"], n["title"], n["source"], n.get("label"), n["category"], n["first_seen"],
            int(bool(n.get("backlog"))), int(bool(n.get("important"))),
            n.get("official_url"), n.get("link"), n.get("file"), n.get("text_file"), int(bool(text)),
            ai.get("summary"), ai.get("note"), ai.get("audience"),
            json.dumps(n.get("tg_archive") or n.get("tg_post")) if (n.get("tg_archive") or n.get("tg_post")) else None))
        counts["notices"] += 1

        seen_day = n["first_seen"][:10]
        context = f"{n['title']} | {n.get('label') or n['source']} | {n['category']} | seen {seen_day}"
        head = " ".join(x for x in (ai.get("summary"), " ".join(ai.get("tags") or [])) if x)
        con.execute("INSERT INTO search VALUES (?,?,?,?)", (n["id"], "notice", n["title"], f"{context} {head}"))

        for i, part in enumerate(chunks(text)):
            con.execute("INSERT INTO chunks (notice_id, n, context, text) VALUES (?,?,?,?)",
                        (n["id"], i, context, part))
            con.execute("INSERT INTO search VALUES (?,?,?,?)", (n["id"], f"chunk:{i}", n["title"], f"{context}\n{part}"))
            counts["chunks"] += 1

        for kd in ai.get("key_dates") or []:
            m = D_NUM.search(kd.get("date", "")) or None
            day = iso(m.group(3), m.group(2), m.group(1)) if m else None
            con.execute("INSERT INTO dates VALUES (?,?,?,?,?)", (n["id"], day, kd.get("date"), kd.get("what"), "claude"))
            counts["dates"] += 1
        for day, raw, near in find_dates(f"{n['title']}\n{text}"):
            con.execute("INSERT INTO dates VALUES (?,?,?,?,?)", (n["id"], day, raw, near, "text"))
            counts["dates"] += 1

        blob = f"{n['title']}\n{text[:20000]}"
        facets = {(k, v) for k, v, rx in FACETS if rx.search(blob)}
        facets |= {("semester", str(s)) for s in semesters(blob)}
        facets |= {("tag", t.lower()) for t in ai.get("tags") or []}
        facets.add(("category", n["category"]))
        for k, v in facets:
            con.execute("INSERT OR IGNORE INTO facets VALUES (?,?,?)", (n["id"], k, v))
        counts["facets"] += len(facets)

        for qa in ai.get("questions") or []:
            con.execute("INSERT INTO questions VALUES (?,?,?)", (n["id"], qa.get("q"), qa.get("a")))
            con.execute("INSERT INTO search VALUES (?,?,?,?)", (n["id"], "question", n["title"], f"{qa.get('q')} {qa.get('a')}"))
            counts["questions"] += 1

    # related notices: same source and nearly the same title (revised / corrigendum / repeat)
    words = [(n["id"], n["source"], norm_title(n["title"])) for n in items]
    for i, (a, sa, wa) in enumerate(words):
        if len(wa) < 3:
            continue
        for b, sb, wb in words[i + 1:]:
            if sa != sb or len(wb) < 3:
                continue
            score = len(wa & wb) / len(wa | wb)
            if score >= 0.75:
                con.executemany("INSERT INTO related VALUES (?,?,?,?)",
                                [(a, b, "similar title", round(score, 2)), (b, a, "similar title", round(score, 2))])
                counts["related"] += 1

    con.executemany("INSERT INTO meta VALUES (?,?)", [
        ("schema_version", str(SCHEMA_VERSION)),
        ("built_from", "notices.json + kb/*.txt"),
        ("counts", json.dumps(counts)),
    ])
    con.commit()
    con.execute("VACUUM")
    con.close()
    tmp.replace(db_path)
    return counts


def search(query, limit=8, db_path=DB):
    """BM25 search over notices, text chunks and questions. Newest notice wins a tie."""
    con = sqlite3.connect(db_path)
    words = re.findall(r"\w+", query)
    if not words:
        return []
    fts = " OR ".join(f'"{w}"' for w in words)
    rows = con.execute(
        "SELECT s.notice_id, s.kind, n.title, n.first_seen, n.official_url, n.page_url, "
        "snippet(search, 3, '[', ']', ' … ', 14), bm25(search, 0, 0, 5.0, 1.0) AS score "
        "FROM search s JOIN notices n ON n.id = s.notice_id "
        "WHERE search MATCH ? ORDER BY score, n.first_seen DESC LIMIT ?", (fts, limit * 3)).fetchall()
    out, seen = [], set()
    for r in rows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        out.append(dict(zip(("id", "kind", "title", "first_seen", "official_url", "page_url", "snippet", "score"), r)))
        if len(out) == limit:
            break
    con.close()
    return out


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "search":
        for r in search(" ".join(sys.argv[2:])):
            print(f"{r['first_seen'][:10]}  {r['title'][:80]}\n    {r['snippet']}\n    {r['official_url'] or r['page_url']}")
    else:
        state = json.loads((DOCS / "notices.json").read_text(encoding="utf-8"))
        print(build(state["notices"]))
