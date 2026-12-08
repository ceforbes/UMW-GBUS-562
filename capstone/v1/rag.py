"""Retrieval over the public guidance documents in data/guidance/ (RAG).

Each Markdown file is split into one chunk per "## " section. Every chunk starts
with the document title and section name so it makes sense on its own, and
records the file it came from (used for citations). Chunks are stored in a
local Chroma database (capstone/v1/chroma_db/, ignored by Git) with Chroma's
built-in embedding model. The database is rebuilt automatically whenever a
guidance file is added, removed or changed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUIDANCE_DIR = HERE / "data" / "guidance"
DB_DIR = HERE / "chroma_db"
COLLECTION = "guidance"


def chunk_file(path: Path) -> list[dict]:
    text = path.read_text()
    title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), path.stem)
    chunks, section, lines = [], None, []

    def flush():
        body = "\n".join(lines).strip()
        if section and body:
            chunks.append({"id": f"{path.name}#{len(chunks)}", "file": path.name,
                           "section": section, "text": f"{title} > {section}\n{body}"})

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            section, lines = line[3:].strip(), []
        elif section:
            lines.append(line)
    flush()
    return chunks


def _fingerprint(files: list[Path]) -> str:
    h = hashlib.sha256()
    for f in files:
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def get_collection():
    import chromadb
    files = sorted(GUIDANCE_DIR.glob("*.md"))
    name = f"{COLLECTION}-{_fingerprint(files)}"
    client = chromadb.PersistentClient(path=str(DB_DIR))
    existing = [c.name for c in client.list_collections()]
    if name in existing:
        return client.get_collection(name)
    for old in existing:                      # guidance changed: drop stale indexes
        client.delete_collection(old)
    col = client.create_collection(name, metadata={"hnsw:space": "cosine"})
    chunks = [c for f in files for c in chunk_file(f)]
    col.add(ids=[c["id"] for c in chunks], documents=[c["text"] for c in chunks],
            metadatas=[{"file": c["file"], "section": c["section"]} for c in chunks])
    return col


def retrieve(queries: list[str], per_query: int = 2) -> list[dict]:
    """Top chunks for each query, without duplicates, in query order."""
    col = get_collection()
    res = col.query(query_texts=queries, n_results=per_query)
    seen, out = set(), []
    for q, ids, docs, metas, dists in zip(queries, res["ids"], res["documents"],
                                          res["metadatas"], res["distances"]):
        for i, doc, meta, dist in zip(ids, docs, metas, dists):
            if i in seen:
                continue
            seen.add(i)
            out.append({"id": i, "file": meta["file"], "section": meta["section"], "text": doc,
                        "query": q, "similarity": round(1 - dist, 3)})
    return out


def queries_for_week(week: dict, athlete: dict) -> list[str]:
    """Search questions chosen by code from what is happening this week."""
    age = athlete["age"]
    q = [f"how many hours of sleep does a {age} year old teen need and healthy sleep habits",
         "physical activity guidelines for adolescents muscle and bone strengthening days per week",
         "nutrition for an active teenage athlete calories and beverages"]
    sports = set(week["sports_this_week"]) | {s["sport"] for s in athlete["sports"]}
    if "baseball" in sports or week["has_pitching"]:
        q.append(f"pitch count limit and required rest days for a {age} year old pitcher")
    if "wrestling" in sports:
        q.append("wrestling weight loss rules dehydration minimum weight per week")
    if week["holds"]:
        q.append("overuse injury symptoms pain when to see a health care provider rest ice")
    if week["fatigue"]:
        q.append("overtraining risk factors increase intensity gradually")
    return q


if __name__ == "__main__":
    import sys
    for c in retrieve(sys.argv[1:] or ["sleep for teens"], per_query=3):
        print(f"[{c['similarity']}] {c['file']} > {c['section']}")
