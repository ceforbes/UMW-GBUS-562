"""HR email agent for any organization (Hartwell Foods by default).

Prepares replies to employee emails with Claude (claude-sonnet-5) and tool
use. --email and --inbox never send anything: they only create drafts for a
person on the HR team to review. --watch can send replies, under the rules
below, which are enforced by this program, not by Claude.

Three ways to run it:
  --email PATH   one email file (.eml); the draft is written to week-04/drafts/.
  --inbox        signs in to the Gmail sandbox over IMAP and handles each unread
                 email in INBOX, one at a time, as its own separate agent run.
                 Each email is marked as read before work starts, so no email is
                 handled twice. The draft is created in Gmail's Drafts folder as
                 a reply to the sender in the same thread; if Claude says it
                 needs human review, the subject starts with [NEEDS HR REVIEW]
                 and the thread gets the Gmail label "Needs HR Review".
                 This mode only reads mail and creates drafts; it never sends.
  --watch        checks INBOX for unread email every 30 seconds and handles it
                 as in --inbox, with these rules:
                 * Only senders listed in Agent-Allowlist.txt (beside
                   Agent-Email.txt) are handled. Each line is
                       my.address@gmail.com = dana.whitfield@hartwellfoods.example
                   and an allowed sender is treated as the employee on its line.
                   Email from anyone else is left unread and never sent to
                   Claude. So is mail that Gmail could not authenticate as
                   really coming from the allowed address (no DMARC or DKIM
                   pass), since a From: line is easy to forge.
                 * Automatic mail (an Auto-Submitted header, or Precedence
                   bulk or auto_reply) is left unread and never sent to Claude.
                 * After save_reply, if needs_human_review is false the reply is
                   sent with Gmail SMTP (same login), to the allowlisted
                   address only; otherwise it is kept as a Gmail draft as in
                   --inbox. Claude has no send tool.
                 * At most 5 replies are sent, then it stops. Ctrl+C also stops.
                 * The real addresses and the password are never printed or
                   saved: the run shows only the employee's work address, and
                   everything printed is filtered for them as a backstop.

--org PATH names the organization folder to work for (default
week-04/hartwell-hr). It must hold hr-docs/, employees.csv, and
system_prompt.txt (sample-emails/ is optional); see hr_mcp_server.py for how
the employee file's columns are found. Each organization has its own search
database under week-04/chroma_db/ (git-ignored).

Output: each email's run prints the sender and subject first, then the tool
steps, then the reply as
    DRAFT
    <reply text>
    Needs human review: true|false
--save FILE also writes everything printed to FILE (UTF-8), in every mode.

For each email the agent
  1. reads the sender's address from the email's From: header,
  2. starts week-04/hr_mcp_server.py --org <folder> --as-employee <sender>, so the
     get_leave_balance tool can return only the sender's own balance,
  3. offers Claude that server's tools (search_policy, get_leave_balance) plus
     one local tool, save_reply, which creates the draft,
  4. loops until Claude stops asking for tools or 10 tool calls have run.

The system prompt is read from <org folder>/system_prompt.txt on every run,
so edits take effect without changing code.

API key: taken from the ANTHROPIC_API_KEY environment variable if set,
otherwise read from API_Key.txt (or API-Key.txt) in the folder above the
repository. Gmail login: read from Agent-Email.txt in that same folder (see
load_inbox.py for the format). Both are only held in memory, never written or
printed.

Usage (from the top of the repository)
  .venv/bin/python week-04/agent.py --email week-04/hartwell-hr/sample-emails/01-dana-vacation.eml
  .venv/bin/python week-04/agent.py --org week-04/ridgeline-hotels \\
      --email week-04/ridgeline-hotels/sample-emails/01-jenna-pto.eml \\
      --save week-04/runs/ridgeline-01.txt
  .venv/bin/python week-04/agent.py --inbox
  .venv/bin/python week-04/agent.py --inbox --save week-04/runs/inbox-run.txt
  .venv/bin/python week-04/agent.py --watch
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import imaplib
import json
import os
import re
import smtplib
import sys
import threading
import time
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path
from typing import Callable, TextIO

import anthropic
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from hr_mcp_server import (EmployeeFileError, Org, OrgError, employee_emails,
                           read_employees, resolve_org)
from load_inbox import IMAP_HOST, IMAP_PORT, LOGIN_FILE, load_login

HERE = Path(__file__).resolve().parent              # week-04/
REPO = HERE.parent                                  # UMW-GBUS-562/
SERVER_SCRIPT = HERE / "hr_mcp_server.py"
DRAFTS_DIR = HERE / "drafts"
KEY_FILES = [REPO.parent / "API_Key.txt", REPO.parent / "API-Key.txt"]
ALLOWLIST_FILE = LOGIN_FILE.parent / "Agent-Allowlist.txt"   # beside Agent-Email.txt

# --watch settings
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
WATCH_INTERVAL = 30          # seconds between inbox checks
MAX_SENT = 5                 # stop after this many replies are sent
AUTO_PRECEDENCE = {"bulk", "auto_reply"}
HIDDEN = "[hidden]"

MODEL = "claude-sonnet-5"
MAX_TOKENS = 16000
MAX_TOOL_CALLS = 10
PREVIEW_CHARS = 300

INBOX = "INBOX"
REVIEW_TAG = "[NEEDS HR REVIEW]"
# Gmail label put on the thread of a flagged email (--inbox mode), so the
# review status shows in Gmail's conversation list.
REVIEW_LABEL = "Needs HR Review"

# The organization being served (--org); set in main().
ORG: Org | None = None

# Where the MCP server's own log output (its stderr) goes. Replaced by a pipe
# when --save is used, so those lines are saved too.
SERVER_ERRLOG: TextIO | None = None

SAVE_REPLY_TOOL = {
    "name": "save_reply",
    "description": (
        "Save your finished reply to the employee as a draft for the HR team to "
        "review. This only saves the draft; it never sends anything. Call it "
        "exactly once, when the reply is complete."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "reply_text": {
                "type": "string",
                "description": "The full text of the reply email to the employee.",
            },
            "needs_human_review": {
                "type": "boolean",
                "description": (
                    "true if a person from HR must review or follow up before "
                    "anything is sent (sensitive topic, policy gap, missing "
                    "record); false otherwise."
                ),
            },
        },
        "required": ["reply_text", "needs_human_review"],
        "additionalProperties": False,
    },
    "strict": True,
}

# --watch: same tool, but described truthfully, because there a reply that
# does not need review is emailed by the program. Claude still cannot send.
WATCH_SAVE_REPLY_TOOL = {
    **SAVE_REPLY_TOOL,
    "description": (
        "Save your finished reply to the employee. If needs_human_review is "
        "false, this program emails the reply to the employee right away; if "
        "true, it is kept as a draft for a person on the HR team. Call it "
        "exactly once, when the reply is complete."
    ),
    "input_schema": {
        **SAVE_REPLY_TOOL["input_schema"],
        "properties": {
            **SAVE_REPLY_TOOL["input_schema"]["properties"],
            "needs_human_review": {
                "type": "boolean",
                "description": (
                    "true if a person from HR must review or follow up before "
                    "anything is sent (sensitive topic, policy gap, missing "
                    "record, or anything you are unsure of); false only if the "
                    "reply is complete and correct to send as it is."
                ),
            },
        },
    },
}

# A saver turns Claude's save_reply input into a draft and returns
# (message for Claude, text to show at the end of the run).
Saver = Callable[[str, bool], tuple[str, str]]


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------

def load_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key
    for path in KEY_FILES:
        if path.is_file():
            key = path.read_text(encoding="utf-8").strip()
            if key:
                return key
    sys.exit("No API key: set ANTHROPIC_API_KEY or put the key in "
             f"{KEY_FILES[0]}.")


def parse_email(raw: bytes, source: str) -> dict:
    """Parse a raw email. Raises ValueError if it has no usable From: address."""
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    sender = parseaddr(str(msg.get("From", "")))[1].strip().lower()
    if "@" not in sender:
        raise ValueError(f"could not read a sender address from the From: line of {source}.")
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = body_part.get_content() if body_part else ""
    return {
        "source": source,
        "from": str(msg.get("From", "")),
        "sender": sender,
        "reply_to": str(msg.get("Reply-To", "") or ""),
        "subject": str(msg.get("Subject", "")),
        "date": str(msg.get("Date", "") or ""),
        "message_id": str(msg.get("Message-ID", "") or "").strip(),
        "references": " ".join(str(msg.get("References", "") or "").split()),
        "body": body.strip(),
    }


def read_email(path: Path) -> dict:
    try:
        return parse_email(path.read_bytes(), shown_path(path))
    except ValueError as exc:
        sys.exit(str(exc).capitalize())


def email_prompt(email: dict) -> str:
    return (
        "Prepare a reply to this employee email.\n\n"
        "<email>\n"
        f"From: {email['from']}\n"
        f"Subject: {email['subject']}\n\n"
        f"{email['body']}\n"
        "</email>"
    )


def shown_path(path: Path) -> str:
    """A path relative to the repository when it is inside it."""
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def draft_block(reply_text: str, needs_human_review: bool) -> str:
    """The reply as printed: a line DRAFT, the reply, then the review line."""
    return (
        "DRAFT\n"
        f"{reply_text.strip()}\n"
        f"Needs human review: {'true' if needs_human_review else 'false'}\n"
    )


def reply_subject(subject: str, needs_human_review: bool) -> str:
    subject = subject.strip() or "(no subject)"
    if not re.match(r"(?i)re\s*:", subject):
        subject = "Re: " + subject
    return f"{REVIEW_TAG} {subject}" if needs_human_review else subject


# --------------------------------------------------------------------------
# Gmail (IMAP): read mail, mark it read, create drafts. Nothing here sends.
# --------------------------------------------------------------------------

class MailboxError(Exception):
    pass


class GmailMailbox:
    """IMAP connection to the Gmail sandbox: reads mail and creates drafts.
    send() (SMTP) is used only by --watch."""

    def __init__(self) -> None:
        self.address, self._password = load_login(LOGIN_FILE)
        self.imap: imaplib.IMAP4_SSL | None = None
        self.drafts_mailbox: str | None = None

    def __repr__(self) -> str:                  # keep the password out of any repr
        return "GmailMailbox()"

    def connect(self) -> None:
        self.close()
        try:
            self.imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=60)
        except OSError as exc:
            raise MailboxError(f"could not connect to {IMAP_HOST}: {exc}") from None
        try:
            self.imap.login(self.address, self._password)
        except imaplib.IMAP4.error:
            raise MailboxError(
                "Gmail sign-in failed. Check the login in Agent-Email.txt; Gmail needs "
                "IMAP access and an app password, not the account password.") from None
        if self.drafts_mailbox is None:
            self.drafts_mailbox = self._find_drafts_mailbox()
        self._check(self.imap.select(INBOX), f"opening {INBOX}")

    def close(self) -> None:
        if self.imap is not None:
            with contextlib.suppress(Exception):
                self.imap.logout()
            self.imap = None

    @staticmethod
    def _check(result, what: str):
        typ, data = result
        if typ != "OK":
            raise MailboxError(f"{what} failed: {typ} {data}")
        return data

    def _run(self, what: str, command: Callable[[], tuple]):
        """Run one IMAP command; if the connection dropped, reconnect once and retry."""
        try:
            return self._check(command(), what)
        except (imaplib.IMAP4.abort, OSError):
            self.connect()
            return self._check(command(), what)

    def _find_drafts_mailbox(self) -> str:
        """Find Gmail's Drafts folder by its \\Drafts flag (its name varies by language)."""
        data = self._check(self.imap.list(), "listing mailboxes")
        for line in data:
            if not isinstance(line, bytes):
                continue
            m = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
            if m and b"\\drafts" in m.group("flags").lower():
                name = m.group("name").decode("utf-8", "replace")
                if name.startswith('"') and name.endswith('"'):
                    name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                return name
        return "[Gmail]/Drafts"

    def unread_uids(self) -> list[str]:
        data = self._run("searching for unread mail",
                         lambda: self.imap.uid("SEARCH", None, "UNSEEN"))
        return [u.decode() for u in (data[0] or b"").split()]

    def fetch_if_unread(self, uid: str) -> bytes | None:
        """Return the raw message without marking it read, or None if it is
        already read or no longer in the inbox."""
        data = self._run(f"fetching message {uid}",
                         lambda: self.imap.uid("FETCH", uid, "(FLAGS BODY.PEEK[])"))
        for item in data:
            if isinstance(item, tuple) and len(item) == 2:
                flags = imaplib.ParseFlags(item[0])
                if b"\\Seen" in flags:
                    return None
                return item[1]
        return None

    def mark_read(self, uid: str) -> None:
        self._run(f"marking message {uid} as read",
                  lambda: self.imap.uid("STORE", uid, "+FLAGS", "(\\Seen)"))

    def create_draft(self, message: EmailMessage) -> None:
        raw = message.as_bytes(policy=policy.SMTP)
        stamp = imaplib.Time2Internaldate(time.time())
        self._run("creating the draft",
                  lambda: self.imap.append(self.drafts_mailbox, "(\\Draft \\Seen)", stamp, raw))

    def add_label(self, uid: str, label: str) -> None:
        """Put a Gmail label on an INBOX message (Gmail's X-GM-LABELS IMAP
        extension). Gmail shows a message's labels on its whole thread, and
        creates the label if it does not exist yet."""
        quoted = '"' + label.replace("\\", "\\\\").replace('"', '\\"') + '"'
        self._run(f"labeling message {uid} '{label}'",
                  lambda: self.imap.uid("STORE", uid, "+X-GM-LABELS", f"({quoted})"))

    def secrets(self) -> list[str]:
        """The login address and password, for output filtering in --watch."""
        return [self.address, self._password]

    def send(self, message: EmailMessage) -> None:
        """Send with Gmail SMTP using the same login (--watch only). Error
        messages name only the exception type, since SMTP errors can quote
        addresses."""
        try:
            smtp = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=60)
        except OSError as exc:
            raise MailboxError(f"could not connect to {SMTP_HOST} ({type(exc).__name__})") from None
        try:
            try:
                smtp.login(self.address, self._password)
            except smtplib.SMTPException as exc:
                raise MailboxError(f"Gmail SMTP sign-in failed ({type(exc).__name__})") from None
            try:
                smtp.send_message(message)
            except (smtplib.SMTPException, OSError) as exc:
                raise MailboxError(f"Gmail SMTP did not accept the message "
                                   f"({type(exc).__name__})") from None
        finally:
            with contextlib.suppress(Exception):
                smtp.quit()


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

def mcp_tool_to_claude(tool) -> dict:
    return {
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": tool.input_schema,
    }


def mcp_result_text(result) -> tuple[str, bool]:
    """Flatten an MCP CallToolResult to text for a Claude tool_result."""
    parts = []
    for block in result.content or []:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
        else:
            parts.append(f"[{getattr(block, 'type', 'unknown')} content omitted]")
    text = "\n".join(parts)
    if not text and getattr(result, "structured_content", None) is not None:
        text = json.dumps(result.structured_content)
    return text, bool(getattr(result, "is_error", False))


def save_reply_to_file(email: dict, email_path: Path, reply_text: str,
                       needs_human_review: bool) -> tuple[str, str]:
    """--email mode: write the draft to week-04/drafts/. Saves only; never sends."""
    DRAFTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = DRAFTS_DIR / f"{stamp}-{ORG.name}-{email_path.stem}.txt"
    headers = (
        f"To: {email['from']}\n"
        f"Subject: {reply_subject(email['subject'], needs_human_review)}\n"
    )
    path.write_text(
        "Not sent.\n"
        + headers
        + f"Organization: {ORG.name}\n"
        f"Source email: {email_path.name}\n"
        f"Created: {datetime.now().isoformat(timespec='seconds')}\n"
        "\n"
        + draft_block(reply_text, needs_human_review),
        encoding="utf-8",
    )
    where = shown_path(path)
    return (f"Draft saved to {where} (not sent).",
            f"Draft saved to {where} (not sent).\n" + headers + "\n"
            + draft_block(reply_text, needs_human_review))


def build_reply_draft(email: dict, from_address: str, reply_text: str,
                      needs_human_review: bool, to_address: str | None = None) -> EmailMessage:
    """A reply to the sender, threaded with the original via In-Reply-To/References."""
    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = to_address or email["reply_to"] or email["from"]
    msg["Subject"] = reply_subject(email["subject"], needs_human_review)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_address.rsplit("@", 1)[-1])
    if email["message_id"]:
        msg["In-Reply-To"] = email["message_id"]
        msg["References"] = f"{email['references']} {email['message_id']}".strip()
    quoted = "\n".join("> " + line if line else ">" for line in email["body"].splitlines())
    on_line = f"On {email['date']}, {email['from']} wrote:" if email["date"] \
        else f"{email['from']} wrote:"
    msg.set_content(f"{reply_text.strip()}\n\n{on_line}\n{quoted}\n")
    return msg


def save_reply_to_gmail(mailbox: GmailMailbox, uid: str, email: dict, reply_text: str,
                        needs_human_review: bool) -> tuple[str, str]:
    """--inbox mode: create a Gmail draft replying to the sender in the same
    thread, and label the thread REVIEW_LABEL if it needs human review.
    Creates a draft only; never sends."""
    draft = build_reply_draft(email, mailbox.address, reply_text, needs_human_review)
    mailbox.create_draft(draft)
    label_note = ""
    if needs_human_review:
        try:
            mailbox.add_label(uid, REVIEW_LABEL)
            label_note = f"Gmail label: {REVIEW_LABEL} (added to the thread)\n"
        except MailboxError as exc:          # the draft exists; don't fail over the label
            label_note = f"Gmail label: NOT added ({exc})\n"
    shown = (
        f"Gmail draft (in {mailbox.drafts_mailbox}, NOT SENT):\n\n"
        f"To: {draft['To']}\n"
        f"Subject: {draft['Subject']}\n"
        f"{label_note}"
        f"In reply to: {email['message_id'] or '(original had no Message-ID)'}\n"
        "\n"
        + draft_block(reply_text, needs_human_review)
    )
    return f"Draft created in Gmail Drafts as a reply to {email['sender']} (not sent).", shown


def preview(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:PREVIEW_CHARS] + ("..." if len(text) > PREVIEW_CHARS else "")


# --------------------------------------------------------------------------
# Agent loop (one email per run)
# --------------------------------------------------------------------------

async def run_agent(email: dict, client: anthropic.AsyncAnthropic, saver: Saver,
                    save_tool: dict = SAVE_REPLY_TOOL) -> dict:
    """Run the agent on one email. Returns stats for the run."""
    # Sender and subject come first in the output.
    print(f"Sender:  {email['from'].strip() or email['sender']}")
    print(f"Subject: {email['subject']}")
    print(f"Email:   {email['source']}")
    print(f"Org:     {shown_path(ORG.path)}")
    print(f"Model:   {MODEL}\n")

    system_prompt = ORG.system_prompt.read_text(encoding="utf-8").strip()
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_SCRIPT), "--org", str(ORG.path), "--as-employee", email["sender"]],
        cwd=str(REPO),
    )

    tool_calls = 0
    input_tokens = 0
    output_tokens = 0
    draft_shown: str | None = None
    needs_review = False
    api_error = False
    stop_reason_text = ""

    async with stdio_client(server, errlog=SERVER_ERRLOG or sys.__stderr__) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            mcp_names = {t.name for t in mcp_tools}
            tools = [mcp_tool_to_claude(t) for t in mcp_tools] + [save_tool]
            print("Tools offered: " + ", ".join(t["name"] for t in tools) + "\n")

            messages = [{"role": "user", "content": email_prompt(email)}]

            while True:
                try:
                    response = await client.messages.create(
                        model=MODEL,
                        max_tokens=MAX_TOKENS,
                        system=system_prompt,
                        thinking={"type": "adaptive"},
                        tools=tools,
                        messages=messages,
                    )
                except anthropic.AuthenticationError:
                    stop_reason_text, api_error = "the API key was rejected (authentication error).", True
                    break
                except anthropic.RateLimitError:
                    stop_reason_text, api_error = "the API rate limit was hit; try again shortly.", True
                    break
                except anthropic.APIStatusError as exc:
                    stop_reason_text, api_error = f"the API returned an error ({exc.status_code}).", True
                    break
                except anthropic.APIConnectionError:
                    stop_reason_text, api_error = "could not connect to the Claude API.", True
                    break

                usage = response.usage
                input_tokens += (usage.input_tokens
                                 + (usage.cache_creation_input_tokens or 0)
                                 + (usage.cache_read_input_tokens or 0))
                output_tokens += usage.output_tokens

                if response.stop_reason != "tool_use":
                    reasons = {
                        "end_turn": "Claude finished and sent a reply with no tool request.",
                        "max_tokens": f"Claude's reply hit the {MAX_TOKENS}-token limit.",
                        "refusal": "Claude declined the request (refusal).",
                        "stop_sequence": "Claude's reply hit a stop sequence.",
                        "pause_turn": "Claude paused its turn without a tool request.",
                    }
                    stop_reason_text = reasons.get(
                        response.stop_reason,
                        f"Claude's reply was not a tool request (stop reason: {response.stop_reason}).")
                    final_text = "\n".join(b.text for b in response.content if b.type == "text").strip()
                    if final_text:
                        print(f"Claude's final message: {preview(final_text)}\n")
                    break

                messages.append({"role": "assistant", "content": response.content})
                tool_results = []
                limit_hit = False

                for block in (b for b in response.content if b.type == "tool_use"):
                    if tool_calls >= MAX_TOOL_CALLS:
                        limit_hit = True
                        break
                    tool_calls += 1
                    print(f"Step {tool_calls}: {block.name}")
                    if block.name == "save_reply":         # the reply itself is shown after DRAFT below
                        reply_in = block.input.get("reply_text")
                        size = f"{len(reply_in)} characters" if isinstance(reply_in, str) else "missing"
                        print(f"  input:  reply_text ({size}), needs_human_review="
                              f"{json.dumps(block.input.get('needs_human_review'))}")
                    else:
                        print(f"  input:  {json.dumps(block.input, ensure_ascii=False)}")

                    is_error = False
                    if block.name == "save_reply":
                        if draft_shown is not None:
                            text, is_error = ("A draft was already saved for this email; "
                                              "save_reply can be called only once.", True)
                        else:
                            reply = block.input.get("reply_text", "")
                            review = block.input.get("needs_human_review")
                            if not isinstance(reply, str) or not reply.strip() or not isinstance(review, bool):
                                text, is_error = ("save_reply needs non-empty reply_text and "
                                                  "needs_human_review set to true or false.", True)
                            else:
                                try:
                                    text, draft_shown = saver(reply, review)
                                    needs_review = review
                                except (MailboxError, OSError, ValueError) as exc:
                                    text, is_error = f"The draft could not be saved: {exc}", True
                    elif block.name in mcp_names:
                        try:
                            result = await session.call_tool(block.name, block.input)
                            text, is_error = mcp_result_text(result)
                        except Exception as exc:          # server or transport failure
                            text, is_error = f"The tool failed: {exc}", True
                    else:
                        text, is_error = f"Unknown tool: {block.name}", True

                    print(f"  result{' (error)' if is_error else ''}: {preview(text)}\n")
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": text,
                        "is_error": is_error,
                    })

                if limit_hit or tool_calls >= MAX_TOOL_CALLS:
                    stop_reason_text = f"reached the limit of {MAX_TOOL_CALLS} tool calls."
                    break
                messages.append({"role": "user", "content": tool_results})

    print(f"Stopped: {stop_reason_text}\n")
    print("=" * 70)
    if draft_shown:
        print(draft_shown, end="" if draft_shown.endswith("\n") else "\n")
    else:
        print("No draft was saved, so a person must answer this email.")
        print("Needs human review: true")
    print("=" * 70)
    print(f"Tool calls:    {tool_calls}")
    print(f"Input tokens:  {input_tokens:,}")
    print(f"Output tokens: {output_tokens:,}")
    return {
        "draft": draft_shown is not None,
        "needs_review": needs_review,
        "api_error": api_error,
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


async def run_file(email_path: Path) -> None:
    email = read_email(email_path)
    client = anthropic.AsyncAnthropic(api_key=load_api_key())
    await run_agent(email, client,
                    lambda reply, review: save_reply_to_file(email, email_path, reply, review))


async def run_inbox() -> None:
    client = anthropic.AsyncAnthropic(api_key=load_api_key())
    mailbox = GmailMailbox()
    print(f"Signing in to {IMAP_HOST} ...")
    try:
        mailbox.connect()
        uids = mailbox.unread_uids()
    except MailboxError as exc:
        mailbox.close()
        sys.exit(f"Gmail: {exc}")
    print(f"Signed in. Unread emails in {INBOX}: {len(uids)}. "
          f"Drafts go to: {mailbox.drafts_mailbox}\n")

    handled = drafts = flagged = 0
    total_in = total_out = 0
    try:
        for n, uid in enumerate(uids, 1):
            print("#" * 70)
            print(f"Inbox email {n} of {len(uids)} (UID {uid})")
            print("#" * 70)
            raw = mailbox.fetch_if_unread(uid)
            if raw is None:
                print("Already read or no longer in the inbox; skipped.\n")
                continue
            mailbox.mark_read(uid)                 # before any work, so it is never handled twice
            print("Marked as read.\n")
            handled += 1

            try:
                email = parse_email(raw, f"{INBOX} message UID {uid}")
            except ValueError as exc:
                print(f"Skipped: {exc}\n")
                continue

            try:
                stats = await run_agent(
                    email, client,
                    lambda reply, review, email=email, uid=uid:
                        save_reply_to_gmail(mailbox, uid, email, reply, review))
            except Exception as exc:               # one bad run must not stop the rest
                print(f"The agent run failed: {type(exc).__name__}: {exc}")
                print("This email stays marked as read; mark it unread in Gmail to try again.\n")
                continue

            drafts += stats["draft"]
            flagged += stats["draft"] and stats["needs_review"]
            total_in += stats["input_tokens"]
            total_out += stats["output_tokens"]
            print()
            if stats["api_error"]:
                print("Stopping: the Claude API failed, so the remaining emails are left unread.")
                print(f"UID {uid} is marked as read; mark it unread in Gmail to try again.\n")
                break
    except MailboxError as exc:
        print(f"Gmail: {exc}\nStopping; emails not yet reached are left unread.")
    finally:
        mailbox.close()

    print("=" * 70)
    print(f"Inbox run finished. Emails handled: {handled}. Drafts created: {drafts} "
          f"({flagged} marked {REVIEW_TAG} and labeled '{REVIEW_LABEL}').")
    print(f"Total input tokens:  {total_in:,}")
    print(f"Total output tokens: {total_out:,}")


# --------------------------------------------------------------------------
# --watch: poll the inbox, handle allowlisted senders, send or draft replies.
# Every rule here is enforced in code; Claude only ever calls save_reply.
# --------------------------------------------------------------------------

ADDRESS_RE = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")


def load_allowlist(path: Path) -> dict[str, str]:
    """Read {real address: employee work address}. Error messages give line
    numbers only, never the addresses."""
    if not path.is_file():
        sys.exit(f"Allowlist not found: {path}\nEach line should look like: "
                 "my.address@gmail.com = dana.whitfield@hartwellfoods.example")
    allow: dict[str, str] = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        real, sep, employee = (part.strip().strip("<>").lower() for part in line.partition("="))
        if not sep or not ADDRESS_RE.fullmatch(real) or not ADDRESS_RE.fullmatch(employee):
            sys.exit(f"{path.name} line {n}: expected 'your.address = employee.address'.")
        if real in allow:
            sys.exit(f"{path.name} line {n}: this sender address is listed twice.")
        allow[real] = employee
    if not allow:
        sys.exit(f"{path.name} has no entries, so no email would be handled.")
    return allow


def known_employees() -> set[str]:
    return employee_emails(ORG.employees_csv)


def secret_pattern(secrets: list[str]) -> re.Pattern:
    words = sorted({s for s in secrets if s}, key=len, reverse=True)
    return re.compile("|".join(re.escape(w) for w in words), re.IGNORECASE)


class Redacting:
    """A text stream that replaces secrets (real addresses, password) before
    writing. A backstop: the code also avoids printing them in the first place."""

    def __init__(self, stream: TextIO, pattern: re.Pattern) -> None:
        self.stream = stream
        self.pattern = pattern

    def write(self, text: str) -> int:
        self.stream.write(self.pattern.sub(HIDDEN, text))
        return len(text)

    def __getattr__(self, name):            # flush, encoding, isatty, ...
        return getattr(self.stream, name)


def is_automatic(msg) -> bool:
    if msg.get("Auto-Submitted") is not None:
        return True
    return str(msg.get("Precedence", "")).strip().lower() in AUTO_PRECEDENCE


def sender_authenticated(msg, sender: str) -> bool:
    """True if Gmail's own Authentication-Results header (the topmost one,
    added by mx.google.com) shows DMARC or DKIM passing for the sender's
    domain. Lower headers could have been written by the sender, so only the
    top one counts."""
    results = msg.get_all("Authentication-Results") or []
    if not results:
        return False
    top = re.sub(r"\([^()]*\)", " ", str(results[0])).lower()   # drop comments
    parts = [p.strip() for p in top.split(";")]
    if not parts[0] or parts[0].split()[0] != "mx.google.com":
        return False
    domain = sender.rsplit("@", 1)[-1]
    for part in parts[1:]:
        fields = dict(t.split("=", 1) for t in part.split() if "=" in t)
        if fields.get("dmarc") == "pass" and fields.get("header.from") == domain:
            return True
        if fields.get("dkim") == "pass" and (
                fields.get("header.i", "").rsplit("@", 1)[-1] == domain
                or fields.get("header.d") == domain):
            return True
    return False


def deliver_reply(mailbox: GmailMailbox, uid: str, email: dict, to_address: str,
                  employee: str, reply_text: str, needs_human_review: bool) -> bool:
    """Send the reply if it doesn't need review, else keep it as a Gmail draft.
    Returns True if it was sent. Prints only the employee's work address."""
    msg = build_reply_draft(email, mailbox.address, reply_text, needs_human_review,
                            to_address=to_address)
    if not needs_human_review:
        msg["Auto-Submitted"] = "auto-replied"       # RFC 3834: marks it as automatic
        try:
            mailbox.send(msg)
            print(f"SENT with Gmail SMTP to the allowlisted address for {employee}.")
            return True
        except MailboxError as exc:
            print(f"Sending failed: {exc}. Keeping the reply as a draft instead.")
            del msg["Auto-Submitted"]
    mailbox.create_draft(msg)
    note = ""
    if needs_human_review:
        try:
            mailbox.add_label(uid, REVIEW_LABEL)
            note = f" Thread labeled '{REVIEW_LABEL}'."
        except MailboxError as exc:
            note = f" Label NOT added ({exc})."
    print(f"Kept as a Gmail draft (NOT SENT) in {mailbox.drafts_mailbox}, "
          f"subject: {msg['Subject']}.{note}")
    return False


async def run_watch() -> None:
    client = anthropic.AsyncAnthropic(api_key=load_api_key())
    mailbox = GmailMailbox()
    allow = load_allowlist(ALLOWLIST_FILE)
    if mailbox.address.strip().lower() in allow:
        sys.exit(f"{ALLOWLIST_FILE.name} lists the agent's own Gmail address; remove it "
                 "(the agent would answer its own mail).")
    employees = known_employees()
    secrets = secret_pattern(mailbox.secrets() + list(allow))

    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = Redacting(out, secrets), Redacting(err, secrets)
    try:
        for n, employee in enumerate(allow.values(), 1):
            if employee not in employees:
                print(f"Warning: allowlist entry {n} names {employee}, who is not in "
                      f"{shown_path(ORG.employees_csv)}; their leave balance lookups will fail.")
        await watch_loop(client, mailbox, allow, secrets)
    finally:
        sys.stdout, sys.stderr = out, err


async def watch_loop(client: anthropic.AsyncAnthropic, mailbox: GmailMailbox,
                     allow: dict[str, str], secrets: re.Pattern) -> None:
    print(f"Signing in to {IMAP_HOST} ...")
    try:
        mailbox.connect()
    except MailboxError as exc:
        mailbox.close()
        sys.exit(f"Gmail: {exc}")
    print(f"Signed in. Watching {INBOX} every {WATCH_INTERVAL} seconds for "
          f"{len(allow)} allowlisted sender(s). At most {MAX_SENT} replies will be sent. "
          "Press Ctrl+C to stop.\n")

    sent = drafts = handled = 0
    total_in = total_out = 0
    passed_over: set[str] = set()       # unread UIDs already reported and left alone
    stop_note = ""
    try:
        while not stop_note:
            for uid in mailbox.unread_uids():
                if uid in passed_over:
                    continue
                raw = mailbox.fetch_if_unread(uid)        # peeks; does not mark read
                if raw is None:
                    continue
                headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
                real = parseaddr(str(headers.get("From", "")))[1].strip().lower()
                employee = allow.get(real)
                if employee is None:
                    reason = "the sender is not on the allowlist"
                elif is_automatic(headers):
                    reason = "it is automatic mail (Auto-Submitted or Precedence header)"
                elif not sender_authenticated(headers, real):
                    reason = "Gmail could not verify it really came from the allowed address"
                else:
                    reason = ""
                if reason:
                    print(f"{datetime.now():%H:%M:%S}  UID {uid}: left unread and not "
                          f"sent to Claude, because {reason}.")
                    passed_over.add(uid)
                    continue

                print("#" * 70)
                print(f"{datetime.now():%H:%M:%S}  UID {uid}: from an allowlisted sender, "
                      f"handled as {employee}")
                print("#" * 70)
                mailbox.mark_read(uid)             # before any work, so it is never handled twice
                handled += 1
                try:
                    email = parse_email(raw, f"{INBOX} message UID {uid}")
                except ValueError as exc:
                    print(f"Skipped: {exc}\n")
                    continue

                # Claude and the output see only the employee's work address.
                def hide(text: str) -> str:
                    text = re.sub(re.escape(real), employee, text, flags=re.IGNORECASE)
                    return secrets.sub(HIDDEN, text)
                email.update(sender=employee, **{"from": employee}, reply_to="",
                             subject=hide(email["subject"]), body=hide(email["body"]))

                pending: dict = {}

                def stash(reply: str, review: bool, email=email, employee=employee,
                          pending=pending) -> tuple[str, str]:
                    pending.update(reply=reply, review=review)
                    shown = (f"Reply to {employee} (sent to their allowlisted address "
                             f"only if no review is needed):\n"
                             f"Subject: {reply_subject(email['subject'], review)}\n\n"
                             + draft_block(reply, review))
                    return ("Reply saved. The program will email it if needs_human_review "
                            "is false, or keep it as a draft for HR if true."), shown

                try:
                    stats = await run_agent(email, client, stash, save_tool=WATCH_SAVE_REPLY_TOOL)
                except Exception as exc:           # one bad run must not stop the watch
                    print(f"The agent run failed: {type(exc).__name__}: {exc}")
                    print("This email stays marked as read; mark it unread in Gmail to try again.\n")
                    continue
                total_in += stats["input_tokens"]
                total_out += stats["output_tokens"]
                print()

                if pending:
                    if deliver_reply(mailbox, uid, email, real, employee,
                                     pending["reply"], pending["review"]):
                        sent += 1
                        print(f"Replies sent: {sent} of {MAX_SENT}.\n")
                    else:
                        drafts += 1
                        print()
                else:
                    print("No reply was saved, so nothing was sent or drafted.\n")

                if sent >= MAX_SENT:
                    stop_note = f"sent the maximum of {MAX_SENT} replies."
                    break
                if stats["api_error"]:
                    stop_note = "the Claude API failed; remaining emails are left unread."
                    break
            if not stop_note:
                await asyncio.sleep(WATCH_INTERVAL)
    except asyncio.CancelledError:                   # Ctrl+C under asyncio.run
        stop_note = "stopped by Ctrl+C."
        raise
    except MailboxError as exc:
        stop_note = f"Gmail error: {exc}"
    finally:
        mailbox.close()
        print("=" * 70)
        print(f"Watch finished: {stop_note or 'stopped.'}")
        print(f"Emails handled: {handled}. Replies sent: {sent}. Drafts kept: {drafts}.")
        print(f"Total input tokens:  {total_in:,}")
        print(f"Total output tokens: {total_out:,}")


# --------------------------------------------------------------------------
# --save: copy everything printed to a UTF-8 text file
# --------------------------------------------------------------------------

class Tee:
    """A text stream that writes to several streams at once."""

    def __init__(self, *streams: TextIO) -> None:
        self.streams = streams
        self.lock = threading.Lock()

    def write(self, text: str) -> int:
        with self.lock:
            for stream in self.streams:
                stream.write(text)
        return len(text)

    def flush(self) -> None:
        with self.lock:
            for stream in self.streams:
                stream.flush()

    @property
    def encoding(self) -> str:
        return "utf-8"

    def isatty(self) -> bool:
        return False


@contextlib.contextmanager
def output_saved_to(path: Path | None):
    """While active, everything printed (stdout, stderr, and the MCP server's
    log output) also goes to `path`, encoded as UTF-8."""
    global SERVER_ERRLOG
    if path is None:
        yield
        return

    out, err = sys.stdout, sys.stderr
    log = path.open("w", encoding="utf-8")
    sys.stdout, sys.stderr = Tee(out, log), Tee(err, log)

    # The MCP server is a subprocess, so it needs a real file descriptor for
    # its stderr: give it a pipe and copy what arrives to our (teed) stderr.
    read_fd, write_fd = os.pipe()
    SERVER_ERRLOG = os.fdopen(write_fd, "w", encoding="utf-8")
    reader = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")

    def pump() -> None:
        for line in reader:
            sys.stderr.write(line)

    pump_thread = threading.Thread(target=pump, daemon=True)
    pump_thread.start()

    try:
        yield
    except SystemExit as exc:                    # save the exit message too
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            raise SystemExit(1) from None
        raise
    except BaseException:
        import traceback
        traceback.print_exc()
        raise SystemExit(1) from None
    finally:
        SERVER_ERRLOG.close()
        SERVER_ERRLOG = None
        pump_thread.join(timeout=2)
        print(f"\nOutput saved to {shown_path(path)}")
        sys.stdout.flush()
        sys.stderr.flush()
        sys.stdout, sys.stderr = out, err
        log.close()


def main() -> None:
    global ORG
    parser = argparse.ArgumentParser(
        description="Draft replies to an organization's employee emails (Hartwell Foods by "
                    "default). --email and --inbox only create drafts; --watch may send "
                    "replies to allowlisted senders.")
    parser.add_argument("--org", metavar="PATH",
                        help="organization folder holding hr-docs/, employees.csv, and "
                             "system_prompt.txt (default: week-04/hartwell-hr)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--email", type=Path, metavar="PATH",
                        help="path of one email file (.eml); the draft is saved in week-04/drafts/")
    source.add_argument("--inbox", action="store_true",
                        help="handle each unread email in the Gmail sandbox inbox, one at a time; "
                             "drafts are created in Gmail")
    source.add_argument("--watch", action="store_true",
                        help=f"check the inbox every {WATCH_INTERVAL}s; answer allowlisted "
                             f"senders (Agent-Allowlist.txt), sending replies that need no "
                             f"review; stops after {MAX_SENT} sent or Ctrl+C")
    parser.add_argument("--save", type=Path, metavar="FILE",
                        help="also write everything printed to FILE (UTF-8 text); its "
                             "folder is created if needed")
    args = parser.parse_args()

    try:
        ORG = resolve_org(args.org, need_prompt=True)
        read_employees(ORG.employees_csv)          # fail early on an unreadable header
    except (OrgError, EmployeeFileError, OSError) as exc:
        parser.error(str(exc))

    if args.email and not args.email.is_file():
        parser.error(f"email file not found: {args.email}")
    save = None
    if args.save:
        save = args.save.resolve()
        if save.is_dir():
            parser.error(f"--save needs a file name, not a folder: {args.save}")
        if save in {LOGIN_FILE.resolve(), ALLOWLIST_FILE.resolve(),
                    *(k.resolve() for k in KEY_FILES)}:
            parser.error("--save must not overwrite a login, allowlist, or API key file")
        if (save.suffix in {".py", ".eml", ".csv", ".html", ".htm"}
                or save in {ORG.system_prompt, ORG.employees_csv}
                or (args.email and save == args.email.resolve())):
            parser.error("--save must name a new output file, not a program, email, "
                         "employee, policy, or prompt file")
        try:
            save.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            parser.error(f"cannot create the folder for --save: {exc}")

    with output_saved_to(save):
        if args.watch:
            try:
                asyncio.run(run_watch())
            except KeyboardInterrupt:
                print("Stopped by Ctrl+C.")
        elif args.inbox:
            asyncio.run(run_inbox())
        else:
            asyncio.run(run_file(args.email.resolve()))


if __name__ == "__main__":
    main()
