"""Retrieval (RAG) over the made-up training library in data/library/.

  sessions/<ID>.md   one card per session (P1-P15, C1-C20, F1-F30), written by
                     make_library.py: goal, space, partner, equipment, drills, versions
  handbook/*.md      the made-up club handbook: facilities, equipment, weather and
                     substitutes, feedback guide, contacts, plus two decoys (an outdated
                     2025 facilities guide and a wrestling-only page)

Chunking: a session card is one chunk (it is short and is always wanted whole); a
handbook file is one chunk per "## " section, starting with the document title and the
section name so it makes sense on its own. Each handbook file starts with "Status:",
"Year:" and "Sport:" lines, kept as metadata.

Search uses Chroma's built-in embedding model in a local database (capstone/chroma_db/,
git-ignored), rebuilt automatically when any library file changes. Searches only return
chunks whose status is "current", so the superseded 2025 guide is never used. Session
cards are also fetched directly by ID (no search) when the session is known.

Usage (from the top of the repository)
  .venv/bin/python capstone/library.py "where can we pitch in January"
"""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "data" / "library"
SESSIONS = LIBRARY / "sessions"
HANDBOOK = LIBRARY / "handbook"
DB_DIR = HERE / "chroma_db"
COLLECTION = "library"
FEEDBACK_FILE = "feedback-guide-2027.md"

PAIN_SECTION = "feedback-guide-2027#pain-soreness-or-an-injury"
PAIN_WORDS = re.compile(            # whole word forms only ("numb" must not match "number")
    r"\b(pain|pains|painful|hurt|hurts|hurting|sore|soreness|injury|injuries|injured|"
    r"swelling|swollen|numb|numbness|tingling|tingly|dizzy|dizziness|concussion|"
    r"concussed|sprain|sprained|broke|broken|fracture|fractured|bleeding|ache|aches|"
    r"aching|rolled|tweaked|pulled)\b", re.I)
SESSION_ID = re.compile(r"\b([PCF])(\d{1,2})\b", re.I)
SESSION_WORDS = re.compile(r"\b(pitching|catching|fitness)\s+(?:session\s+)?#?(\d{1,2})\b", re.I)


# ---------------------------------------------------------------- chunking

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _meta_lines(text: str) -> dict:
    meta = {}
    for line in text.splitlines()[:8]:
        m = re.match(r"^(Status|Year|Sport):\s*(.+)$", line)
        if m:
            meta[m.group(1).lower()] = m.group(2).strip()
    return meta


def card_fields(text: str) -> dict:
    """The header lines of a session card (Space, Partner, Equipment, ...)."""
    fields = {}
    for line in text.splitlines():
        if line.startswith("## "):
            break
        m = re.match(r"^(Program|Counts toward|Length|Space|Partner|Equipment):\s*(.+)$", line)
        if m:
            fields[m.group(1).lower()] = m.group(2).strip()
    return fields


def session_chunk(path: Path) -> dict:
    text = path.read_text()
    title = text.splitlines()[0].lstrip("# ").strip()
    return {"id": path.stem, "file": f"sessions/{path.name}", "section": "Session card",
            "title": title, "text": text.strip(),
            "meta": {"kind": "session", "session": path.stem, "status": "current",
                     "year": "2027", "sport": "baseball" if path.stem[0] in "PC" else "fitness"}}


def handbook_chunks(path: Path) -> list[dict]:
    text = path.read_text()
    title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), path.stem)
    meta = {"kind": "handbook", "session": "", "status": "current", "year": "", "sport": "all"}
    meta |= _meta_lines(text)
    chunks, section, lines = [], None, []

    def flush():
        body = "\n".join(lines).strip()
        if section and body:
            chunks.append({"id": f"{path.stem}#{slug(section)}", "file": f"handbook/{path.name}",
                           "section": section, "title": title,
                           "text": f"{title} > {section}\n{body}", "meta": dict(meta)})

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            section, lines = line[3:].strip(), []
        elif section:
            lines.append(line)
    flush()
    return chunks


def all_files() -> list[Path]:
    return sorted(SESSIONS.glob("*.md")) + sorted(HANDBOOK.glob("*.md"))


def all_chunks() -> list[dict]:
    return ([session_chunk(p) for p in sorted(SESSIONS.glob("*.md"))]
            + [c for p in sorted(HANDBOOK.glob("*.md")) for c in handbook_chunks(p)])


# ---------------------------------------------------------------- index

def _fingerprint(files: list[Path]) -> str:
    h = hashlib.sha256()
    for f in files:
        h.update(str(f.relative_to(LIBRARY)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


@lru_cache(maxsize=1)
def _collection(fingerprint: str):
    import chromadb
    name = f"{COLLECTION}-{fingerprint}"
    client = chromadb.PersistentClient(path=str(DB_DIR))
    existing = [c.name for c in client.list_collections()]
    if name in existing:
        return client.get_collection(name)
    for old in existing:                       # library changed: drop stale indexes
        client.delete_collection(old)
    col = client.create_collection(name, metadata={"hnsw:space": "cosine"})
    chunks = all_chunks()
    col.add(ids=[c["id"] for c in chunks], documents=[c["text"] for c in chunks],
            metadatas=[c["meta"] | {"file": c["file"], "section": c["section"],
                                    "title": c["title"]} for c in chunks])
    return col


def get_collection():
    return _collection(_fingerprint(all_files()))


def _row(i, doc, meta, dist=None) -> dict:
    r = {"id": i, "file": meta["file"], "section": meta["section"], "title": meta["title"],
         "kind": meta["kind"], "status": meta["status"], "text": doc}
    if dist is not None:
        r["similarity"] = round(1 - dist, 3)
    return r


# ---------------------------------------------------------------- lookups

def card(session_id: str) -> dict | None:
    """A session card by ID (read straight from disk: no search needed)."""
    path = SESSIONS / f"{session_id.upper()}.md"
    if not path.exists():
        return None
    c = session_chunk(path)
    return {"id": c["id"], "file": c["file"], "section": c["section"], "title": c["title"],
            "kind": "session", "status": "current", "text": c["text"],
            "fields": card_fields(c["text"])}


def chunk(chunk_id: str) -> dict | None:
    """Any chunk by ID (a session ID such as P4, or file-stem#section-slug)."""
    if "#" not in chunk_id:
        return card(chunk_id)
    res = get_collection().get(ids=[chunk_id])
    if not res["ids"]:
        return None
    return _row(res["ids"][0], res["documents"][0], res["metadatas"][0])


def search(query: str, k: int = 5, kind: str | None = None, file: str | None = None,
           include_superseded: bool = False) -> list[dict]:
    """Top-k chunks for a query, most similar first. Only current documents unless
    include_superseded is set (used by the evaluation to show the filter matters)."""
    filters = []
    if not include_superseded:
        filters.append({"status": "current"})
    if kind:
        filters.append({"kind": kind})
    if file:
        filters.append({"file": file})
    where = filters[0] if len(filters) == 1 else ({"$and": filters} if filters else None)
    res = get_collection().query(query_texts=[query], n_results=k, where=where)
    return [_row(i, d, m, dist) for i, d, m, dist in
            zip(res["ids"][0], res["documents"][0], res["metadatas"][0], res["distances"][0])]


def sessions_named(text: str) -> list[str]:
    """Session IDs mentioned in a question: 'P4', 'c10', 'fitness 12', 'pitching session 3'."""
    ids = [f"{p.upper()}{int(n)}" for p, n in SESSION_ID.findall(text)]
    prefix = {"pitching": "P", "catching": "C", "fitness": "F"}
    ids += [f"{prefix[w.lower()]}{int(n)}" for w, n in SESSION_WORDS.findall(text)]
    return [i for i in dict.fromkeys(ids) if (SESSIONS / f"{i}.md").exists()]


def related_to_card(session_id: str, k: int = 2) -> list[dict]:
    """Handbook sections about the space and equipment a session needs (for example
    the cage schedule for a mound session, or catcher's gear sign-out)."""
    c = card(session_id)
    if not c:
        return []
    f = c["fields"]
    query = f"{f.get('space', '')}. {f.get('equipment', '')}. {f.get('partner', '')}"
    return search(query, k=k, kind="handbook")


def mentions_pain(text: str) -> bool:
    return bool(PAIN_WORDS.search(text))


def feedback_guidance(notes: str, min_similarity: float = 0.30) -> list[dict]:
    """The section of the club feedback guide that best matches a session's feedback
    notes (if it is a close enough match). Notes that mention pain always get the
    "Pain, soreness or an injury" section first: a keyword rule, so it can't be missed
    by the search."""
    if not notes.strip():
        return []
    out = []
    if mentions_pain(notes):
        out.append(chunk(PAIN_SECTION))
    hits = [h for h in search(notes, k=2, file=f"handbook/{FEEDBACK_FILE}")
            if h["id"] != PAIN_SECTION]
    if hits and hits[0]["similarity"] >= min_similarity:
        out.append(hits[0])
    return [c for c in out if c]


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "where can we pitch in January"
    for c in search(q, k=6):
        print(f"[{c['similarity']:.3f}] {c['id']:<45} {c['title']} > {c['section']}")
