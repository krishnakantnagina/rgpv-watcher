"""Turns a saved RGPV item into knowledge: PDF text, a Claude-written note, key dates.

- pdf_text(): free text extraction with pypdf (scanned PDFs give little or nothing)
- analyse(): one Claude call that reads the PDF (scans included) and returns a
  Hinglish note for the Telegram post, an English summary for the knowledge base,
  key dates, tags, and whether the update deserves a video.

Needs ANTHROPIC_API_KEY (GitHub secret). Without it, analyse() returns None and
posts fall back to a plain template.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
MAX_PDF_BYTES = 20 * 1024 * 1024   # bigger PDFs go as extracted text instead
MAX_PDF_PAGES = 40
MAX_TEXT_CHARS = 60_000

SCHEMA = {
    "type": "object",
    "properties": {
        "note": {"type": "string", "description": "Telegram post body, Hinglish, max 500 characters"},
        "summary": {"type": "string", "description": "Plain English summary for the knowledge base, 2-6 sentences"},
        "key_dates": {"type": "array", "items": {
            "type": "object",
            "properties": {"date": {"type": "string"}, "what": {"type": "string"}},
            "required": ["date", "what"], "additionalProperties": False}},
        "audience": {"type": "string", "description": "Who it affects, e.g. 'B.Tech 7th sem', 'all students'"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "video_worthy": {"type": "boolean"},
        "video_angle": {"type": "string", "description": "One line: the hook for a short reel, or empty"},
        "questions": {"type": "array", "description": "3-5 questions a student might ask that this document answers, "
                      "each with a short answer taken from the document", "items": {
            "type": "object",
            "properties": {"q": {"type": "string"}, "a": {"type": "string"}},
            "required": ["q", "a"], "additionalProperties": False}},
    },
    "required": ["note", "summary", "key_dates", "audience", "tags", "video_worthy", "video_angle", "questions"],
    "additionalProperties": False,
}

SYSTEM = """You turn official RGPV (Rajiv Gandhi Proudyogiki Vishwavidyalaya, Bhopal) notices into
updates for students, posted by Paperwala on Telegram and WhatsApp.

Rules:
- Use only facts present in the document or the title. Never guess a date, fee, deadline or course.
  If the document is unreadable, say only what the title says.
- Dates: copy them exactly as written (e.g. 15/01/2027). Put every deadline/exam/event date in key_dates.
- note: Hinglish (Roman script), friendly and clear, max 500 characters, 2-5 short lines.
  Lead with what changed and who it affects, then the key date(s) and what to do.
  No links, no hashtags, no emojis at the start of lines (the post adds its own header).
- summary: plain English, factual, for a searchable knowledge base.
- video_worthy: true only if many students need to act on it or would want to know quickly
  (new timetable, result declared, exam form/fee deadline, admission/counselling dates, big rule change).
  Routine circulars, tenders, sports, single-college notices: false."""


def pdf_text(path: Path, max_pages=200) -> str:
    """Text from a PDF, or "" (scanned pages have no text layer)."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        parts = []
        for page in reader.pages[:max_pages]:
            parts.append(page.extract_text() or "")
        return "\n".join(p.strip() for p in parts if p.strip())
    except Exception:
        return ""


def page_count(path: Path) -> int:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages)
    except Exception:
        return 0


def ready() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def analyse(item: dict, file_path: Path | None, text: str, log=print) -> dict | None:
    """One Claude call. Returns the SCHEMA dict, or None if unavailable or it failed."""
    if not ready():
        return None
    import anthropic

    content = []
    is_pdf = file_path is not None and file_path.suffix.lower() == ".pdf"
    if is_pdf and file_path.stat().st_size <= MAX_PDF_BYTES and 0 < page_count(file_path) <= MAX_PDF_PAGES:
        content.append({"type": "document", "source": {
            "type": "base64", "media_type": "application/pdf",
            "data": base64.standard_b64encode(file_path.read_bytes()).decode()}})
    elif text:
        content.append({"type": "text", "text": "Document text:\n" + text[:MAX_TEXT_CHARS]})
    content.append({"type": "text", "text":
                    f"Section of the RGPV site: {item['label']}\nTitle: {item['title']}\n"
                    f"Category guess: {item['category']}\n"
                    + ("" if content else "(No document available: work from the title only.)\n")
                    + "Write the update."})

    client = anthropic.Anthropic()
    try:
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.BadRequestError as e:
        log(f"  claude: bad request ({e.message})")
        return None
    except anthropic.AuthenticationError:
        log("  claude: the API key was rejected")
        return None
    except anthropic.RateLimitError:
        log("  claude: rate limited, skipping the note")
        return None
    except anthropic.APIStatusError as e:
        log(f"  claude: API error {e.status_code}")
        return None
    except anthropic.APIConnectionError:
        log("  claude: network error")
        return None

    if resp.stop_reason in ("refusal", "max_tokens"):
        log(f"  claude: stopped ({resp.stop_reason}), no note")
        return None
    text_out = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        data = json.loads(text_out)
    except json.JSONDecodeError:
        log("  claude: reply was not valid JSON")
        return None
    u = resp.usage
    log(f"  claude: note written ({u.input_tokens} in / {u.output_tokens} out tokens)")
    return data
