"""HR tools for one organization, served over MCP (Model Context Protocol).

Organization folder (--org PATH; default week-04/hartwell-hr)
  hr-docs/            the HR policy documents (HTML)
  employees.csv       one row per employee; the column names may be anything,
                      see "Employee file" below
  system_prompt.txt   used by agent.py, not by this server
  sample-emails/      optional, used by agent.py

Tools
  search_policy(query)       The 4 HR-document chunks closest to the query, each
                             with its source file, so the model can cite it.
  get_leave_balance(email)   An employee's leave balances (days left), from
                             employees.csv (HR-staff mode).
  get_leave_balance()        With --as-employee ADDRESS the tool takes no inputs
                             and returns only that employee's balance.

Employee file
  The columns are found from the header row, not assumed:
  * email address: the header mentioning "email" (e.g. "email", "Email Address");
  * name: a header mentioning "name" (e.g. "name", "Employee Name");
  * balances: every header with "left", "remaining", "balance", or "available"
    (e.g. "vacation_days_left", "PTO Days Remaining"). Each balance is returned
    under its own header text.
  The other columns are returned as details.

The server talks over stdio: an MCP client (Claude Code, or your own agent)
starts it as a subprocess. It never calls Claude and needs no API key.

Search works like week-03/ask.py: every HR document is split into one chunk per
section (long sections are split further), each chunk starts with
"<title> (<version>) > <section>", and the chunks are stored in a Chroma
database using Chroma's built-in embedding model. Each organization has its own
database, week-04/chroma_db/<organization folder name>/ (git-ignored). It is
rebuilt automatically when that organization's documents change.

Usage (from the top of the repository)
  .venv/bin/python week-04/hr_mcp_server.py                     # serve Hartwell (HR-staff mode)
  .venv/bin/python week-04/hr_mcp_server.py --as-employee dana.whitfield@hartwellfoods.example
  .venv/bin/python week-04/hr_mcp_server.py --org week-04/ridgeline-hotels
  .venv/bin/python week-04/hr_mcp_server.py --org week-04/ridgeline-hotels --rebuild
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import logging
import re
import sys
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path

from pydantic import BaseModel

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

HERE = Path(__file__).resolve().parent            # week-04/
DEFAULT_ORG = HERE / "hartwell-hr"
DB_ROOT = HERE / "chroma_db"                      # git-ignored; one subfolder per organization
COLLECTION = "hr_documents"

TOP_K = 4
MAX_QUERY_CHARS = 500
# Chroma's built-in embedding model reads only the first 256 word pieces of a
# chunk (about 180 words), so longer sections are split.
MAX_CHUNK_WORDS = 180

# All logging goes to stderr: on a stdio server, stdout carries the protocol.
log = logging.getLogger("hr_mcp_server")


# --------------------------------------------------------------------------
# Organization folder
# --------------------------------------------------------------------------

class OrgError(ValueError):
    pass


@dataclass(frozen=True)
class Org:
    path: Path                                    # absolute

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def docs_dir(self) -> Path:
        return self.path / "hr-docs"

    @property
    def employees_csv(self) -> Path:
        return self.path / "employees.csv"

    @property
    def system_prompt(self) -> Path:
        return self.path / "system_prompt.txt"

    @property
    def db_dir(self) -> Path:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", self.name).strip("-.") or "org"
        return DB_ROOT / slug


def _missing(path: Path, need_prompt: bool) -> list[str]:
    missing = []
    if not (path / "hr-docs").is_dir():
        missing.append("hr-docs/")
    if not (path / "employees.csv").is_file():
        missing.append("employees.csv")
    if need_prompt and not (path / "system_prompt.txt").is_file():
        missing.append("system_prompt.txt")
    return missing


def resolve_org(value: str | Path | None, need_prompt: bool = False) -> Org:
    """Find and check an organization folder. A bare folder name that does not
    exist where you are is also looked for in week-04/ (e.g. --org ridgeline-hotels)."""
    if value is None:
        path = DEFAULT_ORG
    else:
        path = Path(value).expanduser()
        if not path.exists() and not path.is_absolute() and (HERE / path).exists():
            path = HERE / path
    path = path.resolve()
    if not path.is_dir():
        raise OrgError(f"organization folder not found: {value}")
    missing = _missing(path, need_prompt)
    if missing:
        msg = f"organization folder {path} is missing: {', '.join(missing)}."
        inner = [d for d in sorted(path.iterdir())
                 if d.is_dir() and not _missing(d, need_prompt)]
        if inner:
            msg += f" It has them one level down; use --org {inner[0]}"
        raise OrgError(msg)
    return Org(path)


# --------------------------------------------------------------------------
# Chunking (adapted from week-03/ask.py; the HR documents are all HTML)
# --------------------------------------------------------------------------

def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_meta(meta: str) -> str:
    """'Version 6.1, current. Owner: Human Resources.' -> 'Version 6.1, current'"""
    parts = []
    match = re.search(r"\bVersion\s+([\w.]+)", meta, re.IGNORECASE)
    if match:
        parts.append(f"Version {match.group(1)}")
    lowered = meta.lower()
    if "superseded" in lowered or "archived" in lowered:
        parts.append("superseded")
    elif "current" in lowered:
        parts.append("current")
    return ", ".join(parts)


def parse_html(path: Path) -> tuple[str, str, list[tuple[str, list[str]]]]:
    """Return (title, version, [(section heading, paragraphs), ...])."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript"]):
        tag.decompose()
    for tag in soup.select(".bar"):                    # intranet banner
        tag.decompose()

    root = soup.find("main") or soup.body or soup
    h1 = root.find("h1")
    if h1:
        title = clean(h1.get_text())
    elif soup.title:
        title = clean(soup.title.get_text().split("|")[0])
    else:
        title = path.stem.replace("-", " ").title()

    meta_tag = root.find(class_="meta")
    version = parse_meta(clean(meta_tag.get_text())) if meta_tag else ""

    sections: list[tuple[str, list[str]]] = []
    heading, paragraphs = "Introduction", []

    for el in root.find_all(["h2", "h3", "p", "ul", "ol", "table", "pre", "blockquote"]):
        if el is meta_tag or el.find_parent(["ul", "ol", "table", "blockquote"]):
            continue                                   # handled with its parent
        if el.name == "h2":
            if paragraphs:
                sections.append((heading, paragraphs))
            heading, paragraphs = clean(el.get_text()), []
        elif el.name == "h3":
            paragraphs.append(clean(el.get_text()) + ":")
        elif el.name in ("ul", "ol"):
            items = [clean(li.get_text()) for li in el.find_all("li", recursive=False)]
            paragraphs.append("\n".join(f"- {item}" for item in items if item))
        elif el.name == "table":
            rows = [" | ".join(clean(c.get_text()) for c in tr.find_all(["th", "td"]))
                    for tr in el.find_all("tr")]
            paragraphs.append("\n".join(rows))
        else:
            text = clean(el.get_text())
            if text:
                paragraphs.append(text)
    if paragraphs:
        sections.append((heading, paragraphs))
    return title, version, sections


def split_long(paragraphs: list[str]) -> list[list[str]]:
    """Group paragraphs into pieces of at most MAX_CHUNK_WORDS words."""
    pieces, piece, words = [], [], 0
    for para in paragraphs:
        n = len(para.split())
        if piece and words + n > MAX_CHUNK_WORDS:
            pieces.append(piece)
            piece, words = [], 0
        if n > MAX_CHUNK_WORDS:                        # one very long paragraph
            for sentence in re.split(r"(?<=[.!?])\s+", para):
                m = len(sentence.split())
                if piece and words + m > MAX_CHUNK_WORDS:
                    pieces.append(piece)
                    piece, words = [], 0
                piece.append(sentence)
                words += m
            continue
        piece.append(para)
        words += n
    if piece:
        pieces.append(piece)
    return pieces


def chunk_document(path: Path) -> list[dict]:
    title, version, sections = parse_html(path)
    label = f"{title} ({version})" if version else title
    chunks = []
    for heading, paragraphs in sections:
        pieces = split_long(paragraphs)
        for part_no, piece in enumerate(pieces, start=1):
            section = heading
            if len(pieces) > 1:
                section += f" (part {part_no} of {len(pieces)})"
            chunks.append({
                "id": f"{path.name}::{len(chunks) + 1}",
                "text": f"{label} > {section}\n" + "\n".join(piece),
                "metadata": {"source": path.name, "title": title,
                             "section": section, "version": version},
            })
    return chunks


# --------------------------------------------------------------------------
# Chroma database
# --------------------------------------------------------------------------

def document_files(org: Org) -> list[Path]:
    return sorted(p for p in org.docs_dir.iterdir()
                  if p.is_file() and p.suffix.lower() in (".html", ".htm"))


def docs_fingerprint(files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def chroma_client(org: Org):
    import chromadb
    from chromadb.config import Settings

    org.db_dir.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(org.db_dir),
                                     settings=Settings(anonymized_telemetry=False))


def build_index(client, org: Org) -> None:
    files = document_files(org)
    log.info("Indexing %d HR documents in %s ...", len(files), org.docs_dir)
    all_chunks = []
    for path in files:
        try:
            chunks = chunk_document(path)
        except Exception as exc:                       # keep going on a bad file
            log.warning("  skipped %s: could not read it (%s)", path.name, exc)
            continue
        log.info("  %s: %d chunks", path.name, len(chunks))
        all_chunks.extend(chunks)

    if COLLECTION in [c.name for c in client.list_collections()]:
        client.delete_collection(COLLECTION)
    collection = client.create_collection(
        COLLECTION,
        configuration={"hnsw": {"space": "cosine"}},   # similarity = 1 - distance
        metadata={"fingerprint": docs_fingerprint(files)},
    )
    if all_chunks:
        collection.add(ids=[c["id"] for c in all_chunks],
                       documents=[c["text"] for c in all_chunks],
                       metadatas=[c["metadata"] for c in all_chunks])
    log.info("Stored %d chunks in %s", len(all_chunks), org.db_dir)


def open_collection(org: Org, rebuild: bool = False):
    """Open the organization's database, rebuilding it if asked, missing, or out of date."""
    client = chroma_client(org)
    exists = COLLECTION in [c.name for c in client.list_collections()]
    if exists and not rebuild:
        stored = (client.get_collection(COLLECTION).metadata or {}).get("fingerprint")
        if stored != docs_fingerprint(document_files(org)):
            log.info("The HR documents have changed since the database was built.")
            rebuild = True
    if rebuild or not exists:
        build_index(client, org)
    return client.get_collection(COLLECTION)


# --------------------------------------------------------------------------
# Employee records
# --------------------------------------------------------------------------

def normalize_email(value: str) -> str:
    """Accept 'dana@x.example' or 'Dana Whitfield <dana@x.example>'."""
    return parseaddr(value.strip())[1].strip().lower()


class EmployeeFileError(ValueError):
    pass


BALANCE_WORDS = {"left", "remaining", "balance", "available"}
NAME_SKIP_WORDS = {"manager", "supervisor", "user", "file", "hotel", "department",
                   "company", "team", "location"}


def _words(header: str) -> list[str]:
    """'PTO Days Remaining' -> ['pto', 'days', 'remaining']; 'e-mail' -> ['email']."""
    header = re.sub(r"(?i)e[\s_-]+mail", "email", header)
    return re.findall(r"[a-z0-9]+", header.lower())


@dataclass(frozen=True)
class EmployeeColumns:
    email: str
    name: str | None
    balances: list[str]
    others: list[str]


def detect_columns(header: list[str]) -> EmployeeColumns:
    """Work out which columns hold the email, name, and balances from the header row."""
    email_cols = [h for h in header if "email" in _words(h)]
    # Prefer the employee's own address over e.g. "Manager Email".
    own = [h for h in email_cols if not NAME_SKIP_WORDS & set(_words(h))]
    if not (own or email_cols):
        raise EmployeeFileError(
            "no email column found in the employee file's header row "
            f"(columns: {', '.join(header) or 'none'})")
    email = (own or email_cols)[0]

    balances = [h for h in header
                if h != email and BALANCE_WORDS & set(_words(h))]
    if not balances:
        raise EmployeeFileError(
            "no balance columns found in the employee file's header row; expected "
            "headers with 'left', 'remaining', 'balance', or 'available' "
            f"(columns: {', '.join(header)})")

    names = [h for h in header if h != email and h not in balances
             and "name" in _words(h) and not NAME_SKIP_WORDS & set(_words(h))]
    exact = [h for h in names if _words(h) in (["name"], ["employee", "name"], ["full", "name"])]
    name = (exact or names or [None])[0]

    others = [h for h in header if h not in {email, name, *balances}]
    return EmployeeColumns(email=email, name=name, balances=balances, others=others)


def read_employees(path: Path) -> tuple[EmployeeColumns, list[dict]]:
    """Read the employee file and detect its columns. Read fresh on each call,
    so edits take effect at once."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header is None:
            raise EmployeeFileError("the employee file is empty")
        header = [h.strip() for h in header]
        cols = detect_columns(header)
        rows = [dict(zip(header, (v.strip() for v in values)))
                for values in reader if any(v.strip() for v in values)]
    return cols, rows


def employee_emails(path: Path) -> set[str]:
    cols, rows = read_employees(path)
    return {(row.get(cols.email) or "").lower() for row in rows} - {""}


def find_employee(org: Org, email: str) -> tuple[EmployeeColumns, dict] | None:
    wanted = normalize_email(email)
    if not wanted:
        return None
    cols, rows = read_employees(org.employees_csv)
    for row in rows:
        if (row.get(cols.email) or "").lower() == wanted:
            return cols, row
    return None


# --------------------------------------------------------------------------
# Tool results
# --------------------------------------------------------------------------

class PolicyChunk(BaseModel):
    rank: int
    source: str          # file name to cite, e.g. leave-policy.html
    title: str
    section: str
    similarity: float
    text: str


class PolicySearchResult(BaseModel):
    query: str
    results: list[PolicyChunk]


class LeaveBalance(BaseModel):
    email: str
    name: str
    # Days left, keyed by the employee file's own column header,
    # e.g. {"PTO Days Remaining": 8, "Sick Days Remaining": 5}
    balances: dict[str, int | float]
    # The record's other columns (department, role, manager, ...)
    details: dict[str, str]


NO_RECORD_ADVICE = (
    "Do not state, estimate, or guess any leave balance in your reply. Say that "
    "HR will confirm the balance, and flag the reply for human review."
)


def balance_from_row(cols: EmployeeColumns, row: dict) -> LeaveBalance:
    balances: dict[str, int | float] = {}
    for col in cols.balances:
        try:
            value = float((row.get(col) or "").replace(",", ""))
        except ValueError:
            raise ToolError(f"The employee record has no valid number for {col!r}. "
                            + NO_RECORD_ADVICE) from None
        balances[col] = int(value) if value.is_integer() else value
    return LeaveBalance(
        email=(row.get(cols.email) or "").lower(),
        name=(row.get(cols.name) or "") if cols.name else "",
        balances=balances,
        details={col: row.get(col) or "" for col in cols.others},
    )


def lookup_balance(org: Org, email: str, not_found: str) -> LeaveBalance:
    try:
        found = find_employee(org, email)
    except (OSError, EmployeeFileError) as exc:
        raise ToolError(f"The employee file could not be read ({exc}). "
                        + NO_RECORD_ADVICE) from None
    if found is None:
        raise ToolError(not_found + " " + NO_RECORD_ADVICE)
    return balance_from_row(*found)


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

def create_server(org: Org, collection, as_employee: str | None) -> MCPServer:
    mode = (f"Employee mode: get_leave_balance returns only the balance of the "
            f"employee this server was started for." if as_employee else
            "HR-staff mode: get_leave_balance looks up any employee by work email.")
    server = MCPServer(
        name=org.name,
        instructions=("HR tools. search_policy searches the organization's HR policy "
                      "documents; cite the source file of each fact you use. "
                      "get_leave_balance returns days left from the employee records. "
                      + mode),
    )
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False)

    @server.tool(annotations=read_only)
    def search_policy(query: str) -> PolicySearchResult:
        """Search the organization's HR policy documents.

        Returns the 4 passages closest in meaning to the query. Each has the
        source file to cite (for example pto-policy.html), the document title
        and section, and a similarity score from 0 to 1. Only state policy that
        appears in the returned text; if none of it answers the question, say
        the policies don't cover it.
        """
        query = clean(query)[:MAX_QUERY_CHARS]
        if not query:
            raise ToolError("The search query is empty. Pass a few words describing "
                            "the policy question.")
        found = collection.query(query_texts=[query], n_results=TOP_K,
                                 include=["documents", "metadatas", "distances"])
        results = [
            PolicyChunk(rank=rank, source=meta["source"], title=meta["title"],
                        section=meta["section"], similarity=round(1 - dist, 3), text=text)
            for rank, (text, meta, dist) in enumerate(
                zip(found["documents"][0], found["metadatas"][0], found["distances"][0]),
                start=1)
        ]
        return PolicySearchResult(query=query, results=results)

    if as_employee:
        def get_leave_balance() -> LeaveBalance:
            """Get the leave balance of the employee you are helping.

            Takes no inputs: this server is set up for one employee and can
            return only their leave balances (days left, under the employee
            file's column names) and the other fields of their record. It
            cannot look up anyone else.
            """
            return lookup_balance(org, as_employee, "No employee record matches the "
                                  "address this server was started for.")
    else:
        def get_leave_balance(email: str) -> LeaveBalance:
            """Look up an employee's leave balance by work email (for HR staff).

            Returns their leave balances (days left, under the employee file's
            column names) and the other fields of their record. Use the exact
            work email address.
            """
            shown = clean(email)[:120]
            return lookup_balance(org, email, f"No employee record matches the email {shown!r}.")

    server.add_tool(get_leave_balance, annotations=read_only)
    return server


def main() -> None:
    parser = argparse.ArgumentParser(
        description="MCP server with an organization's HR tools (search_policy, get_leave_balance).")
    parser.add_argument("--org", metavar="PATH",
                        help="organization folder holding hr-docs/ and employees.csv "
                             "(default: week-04/hartwell-hr)")
    parser.add_argument("--as-employee", metavar="EMAIL",
                        help="serve one employee: get_leave_balance takes no inputs and "
                             "returns only this employee's balance")
    parser.add_argument("--rebuild", action="store_true",
                        help="rebuild the organization's Chroma database from its HR "
                             "documents, then exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")

    try:
        org = resolve_org(args.org)
        read_employees(org.employees_csv)          # fail early on an unreadable header
    except (OrgError, EmployeeFileError) as exc:
        parser.error(str(exc))

    as_employee = None
    if args.as_employee is not None:
        as_employee = normalize_email(args.as_employee)
        if "@" not in as_employee:
            parser.error(f"--as-employee needs an email address, got {args.as_employee!r}")
        if find_employee(org, as_employee) is None:
            log.warning("Warning: no employee record matches %s; get_leave_balance "
                        "will return an error.", as_employee)

    # Build or open the database before serving, so the first search is fast
    # (the first run also downloads Chroma's embedding model, about 80 MB).
    collection = open_collection(org, rebuild=args.rebuild)
    if args.rebuild:
        return

    create_server(org, collection, as_employee).run("stdio")


if __name__ == "__main__":
    main()
