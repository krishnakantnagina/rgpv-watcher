# Knowledge database (`rgpv.db`)

The watcher rebuilds a SQLite file, `docs/rgpv.db`, after every run, using the saved notices
(`docs/notices.json`) and the PDF text (`docs/kb/*.txt`). It needs no API keys. On GitHub, the
newest copy is published here:
`https://github.com/krishnakantnagina/rgpv-watcher/releases/download/knowledge/rgpv.db`

The database is fully *derived*, so changing its structure never needs a migration: edit
`kbdb.py`, and the next run builds the new layout from scratch.

## Why it is built this way

| Idea (from research) | What it means here |
|---|---|
| Dates and deadlines should come from a table, not a text guess (university chatbot papers: RMUTTOBot, URAG) | `dates`, `facets` |
| An FAQ tier answers most questions cheaply before text search (URAG) | `questions` (written by Claude, once per notice) |
| "Contextual" chunks: put the document's title and type in front of every chunk before indexing (Anthropic Contextual Retrieval: 35–49% fewer search misses) | `chunks.context` + the `search` index |
| Keyword (BM25) search catches exact codes such as "CS-503" or "ATKT" that meaning-based search misses | SQLite FTS5 `search` table |
| Stale information is the main cause of wrong answers, so keep freshness and source on every row | `first_seen`, `official_url`, `related` |
| Small knowledge bases can go straight into the prompt; ours is bigger (465 syllabus files), so search first | search first, then send only the top results to the model |

## Tables

| Table | One row per | Main columns |
|---|---|---|
| `notices` | notice / file | id, title, source, category, first_seen, is_old, official_url, page_url, file, has_text, summary, note, audience, telegram |
| `chunks` | ~1200-character piece of a PDF's text | notice_id, n, context (title · section · type · date), text |
| `dates` | date found in a notice | notice_id, day (YYYY-MM-DD), raw, what (nearby words, or Claude's description), origin (`text` or `claude`) |
| `facets` | label on a notice | notice_id, kind, value. Kinds: `program` (B.Tech/BE, MBA, Diploma, …), `branch`, `semester`, `exam` (ATKT, revaluation, …), `scheme`, `topic` (exam form, time table, result, fees, …), `category`, `tag` |
| `questions` | likely student question | notice_id, question, answer (needs the Claude key) |
| `related` | pair of near-identical notices | notice_id, other_id, why, score (to prefer the newest "revised" version) |
| `search` | FTS5 index over notices, chunks and questions | notice_id, kind, title, body |
| `meta` | setting | schema_version, counts |

## Example queries

```sql
-- upcoming dates
SELECT d.day, d.what, n.title, n.official_url FROM dates d JOIN notices n ON n.id = d.notice_id
WHERE d.day >= date('now') ORDER BY d.day;

-- everything for B.Tech 3rd semester
SELECT n.title, n.first_seen FROM notices n
JOIN facets p ON p.notice_id = n.id AND p.kind = 'program' AND p.value = 'B.Tech/BE'
JOIN facets s ON s.notice_id = n.id AND s.kind = 'semester' AND s.value = '3'
ORDER BY n.first_seen DESC;

-- keyword search (BM25), best first
SELECT notice_id, title, snippet(search, 3, '[', ']', '…', 12) FROM search
WHERE search MATCH '"atkt" OR "form"' ORDER BY bm25(search, 0, 0, 5.0, 1.0) LIMIT 10;
```

Or from the command line: `python kbdb.py search "btech exam form"`.

## How the bot will answer later (on hold)

1. Look for an exact answer: a matching `questions` row, or a `dates` / `facets` query.
2. Otherwise run a `search` (free) and take the top 5–8 chunks.
3. Only then call a small model with those chunks, and always reply with the official link.

## Later improvements

- Meaning-based search (embeddings with a free local model, stored with sqlite-vec), merged
  with BM25 by reciprocal rank fusion. This is worth adding once the bot has real questions to test with.
- OCR for the 52 scanned PDFs that have no text layer.
- A Claude "context line" for each chunk (Contextual Retrieval) instead of only the title prefix.
