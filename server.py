import base64
import email
import email.header
import imaplib
import json
import os
import re
import smtplib
import time
import urllib.request
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from html.parser import HTMLParser

import tempfile
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations

IMAP_HOST = os.environ["IMAP_HOST"]
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
SMTP_HOST = os.environ["SMTP_HOST"]
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
ACCOUNTS = json.loads(os.environ["EMAIL_ACCOUNTS"])
# remote-mcp-manager injects HOST/PORT; BIND_HOST/BIND_PORT remain for standalone runs.
BIND_HOST = os.environ.get("HOST") or os.environ.get("BIND_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("PORT") or os.environ.get("BIND_PORT", "8084"))
# Optional JSON object mapping account -> display name used in From.
DISPLAY_NAMES = json.loads(os.environ.get("EMAIL_DISPLAY_NAMES") or "{}")
MAX_ATTACHMENT_MB = float(os.environ.get("MAX_ATTACHMENT_MB", "20"))

from file_transfer import FileStore, FileTransferError, FilesExtension, mark_file_argument, refusal  # noqa: E402

files = FileStore()
mcp = MCPServer("email", extensions=[FilesExtension()])
files.register_routes(mcp)


def _password(account: str) -> str:
    if account not in ACCOUNTS:
        raise ValueError(f"Unknown account {account!r}. Use list_accounts to see available accounts.")
    return ACCOUNTS[account]


@contextmanager
def _imap(account: str):
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    try:
        conn.login(account, _password(account))
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _decode_header_value(value) -> str | None:
    if not value:
        return None
    parts = email.header.decode_header(value)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


def _extract_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return m.group(1).decode().split() if m else []


def _parse_folder_line(line: str) -> dict | None:
    m = re.match(r'\(([^)]*)\)\s+"([^"]*)"\s+(.+)', line)
    if not m:
        return None
    flags_raw, delim, name = m.groups()
    name = name.strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1]
    return {"flags": flags_raw.split(), "delimiter": delim, "name": name}


def _folders(conn) -> list[dict]:
    typ, data = conn.list()
    if typ != "OK":
        raise RuntimeError(f"LIST failed: {data}")
    out = []
    for raw in data:
        parsed = _parse_folder_line(raw.decode(errors="replace"))
        if parsed:
            out.append(parsed)
    return out


def _special_folder(folders: list[dict], flag: str, fallback: str) -> str:
    for f in folders:
        if flag in f["flags"]:
            return f["name"]
    return fallback


def _move(conn, uid: str, dest_folder: str) -> None:
    try:
        typ, data = conn.uid("MOVE", uid, f'"{dest_folder}"')
    except imaplib.IMAP4.error:
        typ = "NO"
    if typ == "OK":
        return
    typ, data = conn.uid("COPY", uid, f'"{dest_folder}"')
    if typ != "OK":
        raise RuntimeError(f"Could not move message {uid} to {dest_folder}: {data}")
    conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    conn.expunge()


def _fetch_raw(conn, uid: str) -> bytes:
    typ, data = conn.uid("fetch", uid, "(BODY.PEEK[])")
    for part in data:
        if isinstance(part, tuple):
            return part[1]
    raise ValueError(f"Email {uid} not found")


class _TextExtractor(HTMLParser):
    """Minimal HTML -> text, for HTML-only emails and the plain-text part of HTML mail."""

    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self._skip = 0
        self._href: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        if tag in self._BLOCK:
            self.out.append("\n")
        if tag == "li":
            self.out.append("- ")
        if tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1
        if tag == "a" and self._href and self._href.startswith("http"):
            self.out.append(f" ({self._href})")
            self._href = None
        if tag in self._BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    text = "".join(parser.out)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()


def _split_addresses(value: str | None) -> list[str]:
    return [a.strip() for a in (value or "").split(",") if a.strip()]


def _imap_quote(value: str) -> str:
    """Quote a string for an IMAP SEARCH argument (no injection of extra criteria)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _load_attachment(att: dict) -> tuple[bytes, str, str]:
    """Attachment from {url} or {base64, filename}; returns (bytes, filename, mime)."""
    limit = int(MAX_ATTACHMENT_MB * 1024 * 1024)
    if att.get("upload_id"):
        staged = files.take_upload(att["upload_id"])
        try:
            data = staged.read_bytes()
        finally:
            files.discard(staged)
        name = att.get("filename") or "attachment"
        ctype = None
    elif att.get("url"):
        url = att["url"]
        if not re.match(r"^https?://", url, re.I):
            raise ValueError("Attachment url must be http(s)")
        req = urllib.request.Request(url, headers={"User-Agent": "email-mcp"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read(limit + 1)
            ctype = r.headers.get_content_type()
        if len(data) > limit:
            raise ValueError(f"Attachment exceeds MAX_ATTACHMENT_MB ({MAX_ATTACHMENT_MB} MB)")
        name = att.get("filename") or os.path.basename(urllib.request.urlparse(url).path) or "attachment"
    elif att.get("base64"):
        data = base64.b64decode(att["base64"])
        if len(data) > limit:
            raise ValueError(f"Attachment exceeds MAX_ATTACHMENT_MB ({MAX_ATTACHMENT_MB} MB)")
        name = att.get("filename") or "attachment"
        ctype = None
    else:
        raise ValueError("Each attachment needs url, base64 or upload_id")
    mime = att.get("content_type") or (ctype if ctype and ctype != "application/octet-stream" else None)
    if not mime:
        import mimetypes
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return data, name, mime


def build_message(account: str, to: str, subject: str, body: str | None = None,
                  html_body: str | None = None, cc: str | None = None,
                  reply_to: str | None = None, attachments: list[dict] | None = None,
                  in_reply_to: str | None = None, references: str | None = None) -> EmailMessage:
    if not body and not html_body:
        raise ValueError("Pass body and/or html_body")
    msg = EmailMessage()
    name = DISPLAY_NAMES.get(account)
    msg["From"] = formataddr((name, account)) if name else account
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    # Date and Message-ID: without them many providers score the mail as spam.
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=account.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = f"{references} {in_reply_to}".strip() if references else in_reply_to
    msg.set_content(body if body else html_to_text(html_body))
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    for att in attachments or []:
        data, fname, mime = _load_attachment(att)
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=fname)
    return msg


def _send(account: str, msg: EmailMessage, recipients: list[str], save_to_sent: bool) -> dict:
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=60) as s:
        s.login(account, _password(account))
        s.send_message(msg, from_addr=account, to_addrs=recipients)
    out = {"sent_to": recipients, "message_id": msg["Message-ID"]}
    if save_to_sent:
        try:
            with _imap(account) as conn:
                sent = _special_folder(_folders(conn), "\\Sent", "Sent")
                conn.append(f'"{sent}"', "(\\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            out["saved_to"] = sent
        except Exception as exc:  # the mail is already sent; report, don't fail
            out["save_to_sent_error"] = str(exc)
    return out



@mcp.tool()
def list_accounts() -> list[str]:
    """List configured email accounts this MCP can access."""
    return sorted(ACCOUNTS.keys())


@mcp.tool()
def list_folders(account: str) -> list[dict]:
    """List IMAP folders/mailboxes for an email account."""
    with _imap(account) as conn:
        return [{"name": f["name"], "flags": f["flags"], "delimiter": f["delimiter"]}
                 for f in _folders(conn)]


@mcp.tool()
def create_folder(account: str, folder: str) -> str:
    """Create a new IMAP folder/mailbox. For a nested folder, use the account's
    hierarchy delimiter (check list_folders' `delimiter`, commonly '/' or '.'),
    e.g. 'Projects/Personal'."""
    with _imap(account) as conn:
        typ, data = conn.create(f'"{folder}"')
        if typ != "OK":
            raise RuntimeError(f"Could not create folder {folder!r}: {data}")
    return f"Created folder {folder}"


@mcp.tool()
def list_emails(account: str, folder: str = "INBOX", limit: int = 20,
                 unread_only: bool = False) -> list[dict]:
    """List recent emails in a folder, newest first (uid, from, subject, date, seen)."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"', readonly=True)
        typ, data = conn.uid("search", None, "(UNSEEN)" if unread_only else "ALL")
        uids = data[0].split()[-limit:][::-1]
        results = []
        for uid in uids:
            typ, msg_data = conn.uid("fetch", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            headers, flags = {}, []
            for part in msg_data:
                if isinstance(part, tuple):
                    meta, raw = part
                    flags = _extract_flags(meta)
                    msg = email.message_from_bytes(raw)
                    headers = {"from": _decode_header_value(msg.get("From")),
                               "subject": _decode_header_value(msg.get("Subject")),
                               "date": msg.get("Date")}
            results.append({"uid": uid.decode(), **headers, "seen": "\\Seen" in flags})
        return results


@mcp.tool()
def search_emails(account: str, query: str | None = None, folder: str = "INBOX", limit: int = 20,
                  from_address: str | None = None, since: str | None = None,
                  unread_only: bool = False) -> list[dict]:
    """Search emails in a folder, newest first. query matches subject and body;
    from_address filters by sender; since (YYYY-MM-DD) keeps mail received on or after
    that day; unread_only keeps unseen mail. At least one filter is required."""
    criteria: list[str] = []
    if query:
        criteria += ["TEXT", _imap_quote(query)]
    if from_address:
        criteria += ["FROM", _imap_quote(from_address)]
    if since:
        criteria += ["SINCE", time.strftime("%d-%b-%Y", time.strptime(since, "%Y-%m-%d"))]
    if unread_only:
        criteria.append("UNSEEN")
    if not criteria:
        raise ValueError("Pass query, from_address, since or unread_only")
    with _imap(account) as conn:
        conn.select(f'"{folder}"', readonly=True)
        typ, data = conn.uid("search", "CHARSET", "UTF-8", *criteria)
        uids = data[0].split()[-limit:][::-1]
        results = []
        for uid in uids:
            typ, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            for part in msg_data:
                if isinstance(part, tuple):
                    msg = email.message_from_bytes(part[1])
                    results.append({"uid": uid.decode(),
                                     "from": _decode_header_value(msg.get("From")),
                                     "subject": _decode_header_value(msg.get("Subject")),
                                     "date": msg.get("Date")})
        return results


@mcp.tool()
def get_email(account: str, folder: str, uid: str) -> dict:
    """Get full details of an email: from/to/cc/subject/date, plain-text body (converted
    from HTML when the mail has no text part), and a list of attachment filenames (use get_attachment to fetch attachment content)."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"', readonly=True)
        msg = email.message_from_bytes(_fetch_raw(conn, uid))
    body_text = None
    body_html = None
    attachments = []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        disp = str(part.get("Content-Disposition") or "")
        filename = part.get_filename()
        if filename:
            attachments.append(_decode_header_value(filename))
        elif part.get_content_type() == "text/plain" and "attachment" not in disp and body_text is None:
            payload = part.get_payload(decode=True)
            if payload is not None:
                body_text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        elif part.get_content_type() == "text/html" and "attachment" not in disp and body_html is None:
            payload = part.get_payload(decode=True)
            if payload is not None:
                body_html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    if body_text is None and body_html is not None:
        # HTML-only mail (newsletters, forms, many notifications): return readable text.
        body_text = html_to_text(body_html)
    return {
        "uid": uid,
        "from": _decode_header_value(msg.get("From")),
        "to": _decode_header_value(msg.get("To")),
        "cc": _decode_header_value(msg.get("Cc")),
        "subject": _decode_header_value(msg.get("Subject")),
        "date": msg.get("Date"),
        "message_id": msg.get("Message-ID"),
        "reply_to": _decode_header_value(msg.get("Reply-To")),
        "body": body_text,
        "attachments": attachments,
    }


def _find_attachment(account: str, folder: str, uid: str, filename: str):
    with _imap(account) as conn:
        conn.select(f'"{folder}"', readonly=True)
        msg = email.message_from_bytes(_fetch_raw(conn, uid))
    for part in msg.walk():
        fname = part.get_filename()
        if fname and _decode_header_value(fname) == filename:
            return part
    raise ValueError(f"Attachment {filename!r} not found on email {uid}")


@mcp.tool()
def get_attachment(account: str, folder: str, uid: str, filename: str,
                    max_bytes: int = 5_000_000) -> dict:
    """Fetch an email attachment's content, base64-encoded. Fails if it exceeds max_bytes."""
    part = _find_attachment(account, folder, uid, filename)
    payload = part.get_payload(decode=True)
    if len(payload) > max_bytes:
        raise ValueError(f"Attachment exceeds max_bytes ({len(payload)} > {max_bytes})")
    return {"filename": filename, "content_type": part.get_content_type(),
            "base64": base64.b64encode(payload).decode("ascii")}


@mcp.tool()
def create_upload_url() -> dict:
    """Get a one-shot URL (valid for an hour, up to MAX_ATTACHMENT_MB) to which a local file is
    sent with a plain HTTP PUT, e.g. `curl -sf -X PUT --data-binary @offer.pdf '<upload_url>'`,
    without passing the bytes through the chat. Then use the returned upload_id as an
    attachment of send_email/reply_email: {"upload_id": "...", "filename": "offer.pdf"}. Works with
    any client that can run curl or send an HTTP PUT; no MCP file transfer support or connector
    approval needed."""
    try:
        return files.reserve_upload(int(MAX_ATTACHMENT_MB * 1024 * 1024))
    except FileTransferError as e:
        raise ValueError(str(e)) from e


@mcp.tool()
def get_attachment_url(account: str, folder: str, uid: str, filename: str) -> dict:
    """Get a one-hour download URL for an email attachment, served by this MCP server, e.g. to
    `curl -O` it or open it in a browser. No base64 and no MCP file transfer support needed."""
    part = _find_attachment(account, folder, uid, filename)
    payload = part.get_payload(decode=True)
    if len(payload) > int(MAX_ATTACHMENT_MB * 1024 * 1024) * 5:
        raise ValueError("The attachment is too large to hand over.")
    try:
        with tempfile.NamedTemporaryFile(dir=files.directory, delete=False) as tmp:
            tmp.write(payload)
        return files.stage_download_link(Path(tmp.name), filename, part.get_content_type())
    except FileTransferError as e:
        raise ValueError(str(e)) from e


@mcp.tool()
def fetch_attachment(account: str, folder: str, uid: str, filename: str, ctx: Context) -> CallToolResult:
    """Hand an email attachment to the user as a file download in Claude (MCP file transfer),
    without base64. Needs a client with MCP file download support; otherwise use get_attachment."""
    part = _find_attachment(account, folder, uid, filename)
    payload = part.get_payload(decode=True)
    if len(payload) > int(MAX_ATTACHMENT_MB * 1024 * 1024) * 5:
        return refusal("The attachment is too large to hand over.")
    try:
        with tempfile.NamedTemporaryFile(dir=files.directory, delete=False) as tmp:
            tmp.write(payload)
        return files.offer_download(ctx, Path(tmp.name), filename, part.get_content_type())
    except FileTransferError as e:
        return refusal(str(e))


@mcp.tool()
def mark_read(account: str, folder: str, uid: str) -> str:
    """Mark an email as read."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    return f"Marked {uid} as read"


@mcp.tool()
def mark_unread(account: str, folder: str, uid: str) -> str:
    """Mark an email as unread."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        conn.uid("STORE", uid, "-FLAGS", "(\\Seen)")
    return f"Marked {uid} as unread"


@mcp.tool()
def move_email(account: str, folder: str, uid: str, destination_folder: str) -> str:
    """Move an email to a different folder."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        _move(conn, uid, destination_folder)
    return f"Moved {uid} to {destination_folder}"


@mcp.tool()
def delete_email(account: str, folder: str, uid: str) -> str:
    """Delete an email (moves it to the Trash folder). Use purge_email to permanently
    remove a message instead."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        trash = _special_folder(_folders(conn), "\\Trash", "Trash")
        _move(conn, uid, trash)
    return f"Moved {uid} to {trash}"


@mcp.tool()
def purge_email(account: str, folder: str, uid: str) -> str:
    """Permanently delete an email. This cannot be undone."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        conn.expunge()
    return f"Permanently deleted {uid}"


@mcp.tool()
def send_email(account: str, to: str, subject: str, body: str | None = None,
               cc: str | None = None, bcc: str | None = None, html_body: str | None = None,
               attachments: list[dict] | None = None, reply_to: str | None = None,
               save_to_sent: bool = True) -> dict:
    """Send an email from the given account. to/cc/bcc accept comma-separated addresses.
    Pass body (plain text) and/or html_body (HTML; a plain-text version is generated
    automatically when body is omitted, so the mail still reads well everywhere).
    attachments: list of {"url": "https://..."} (downloaded by the server),
    {"base64": "...", "filename": "report.pdf"} or {"upload_id": "...", "filename": "report.pdf"}
    (a local file PUT to the URL from create_upload_url); optional "filename"/"content_type".
    reply_to sets the Reply-To header. A copy is saved in the Sent folder unless
    save_to_sent=false. Returns the recipients and the Message-ID."""
    msg = build_message(account, to, subject, body=body, html_body=html_body, cc=cc,
                        reply_to=reply_to, attachments=attachments)
    recipients = _split_addresses(to) + _split_addresses(cc) + _split_addresses(bcc)
    return _send(account, msg, recipients, save_to_sent)


@mcp.tool(annotations=ToolAnnotations(title="Send email with an attached file", read_only_hint=False, destructive_hint=True))
def send_email_with_file(account: str, to: str, subject: str, attachment: dict, ctx: Context,
                         body: str | None = None, cc: str | None = None, bcc: str | None = None,
                         html_body: str | None = None, reply_to: str | None = None,
                         save_to_sent: bool = True):
    """Send an email with a file the user attached in Claude as its attachment (MCP file
    upload; up to MAX_ATTACHMENT_MB). Same fields as send_email. Needs a client with file
    upload support; otherwise use send_email with attachments (url or base64)."""
    arguments = {"account": account, "to": to, "subject": subject, "attachment": attachment, "body": body,
                 "cc": cc, "bcc": bcc, "html_body": html_body, "reply_to": reply_to, "save_to_sent": save_to_sent}
    try:
        if ctx.request_state is None:
            pending = files.request_upload(ctx, "send_email_with_file", arguments, argument="attachment",
                                           max_size=int(MAX_ATTACHMENT_MB * 1024 * 1024))
            if pending is not None:
                return pending
            staged = None
        else:
            staged = files.finish_upload(ctx, "send_email_with_file", arguments)
        try:
            data = staged.read_bytes() if staged else b""
            item = {"base64": base64.b64encode(data).decode("ascii"),
                    "filename": attachment.get("name") or "attachment",
                    "content_type": attachment.get("mimeType")}
            msg = build_message(account, to, subject, body=body, html_body=html_body, cc=cc,
                                reply_to=reply_to, attachments=[item])
            recipients = _split_addresses(to) + _split_addresses(cc) + _split_addresses(bcc)
            return _send(account, msg, recipients, save_to_sent)
        finally:
            if staged:
                files.discard(staged)
    except FileTransferError as e:
        return refusal(str(e))


@mcp.tool()
def reply_email(account: str, folder: str, uid: str, body: str | None = None,
                html_body: str | None = None, reply_all: bool = False,
                attachments: list[dict] | None = None, save_to_sent: bool = True) -> dict:
    """Reply to an email (by folder + uid) so it stays in the same thread for the
    recipient: sets "Re:" subject, In-Reply-To and References, answers the Reply-To
    address (or the sender), and with reply_all=true also the other To/Cc recipients
    (never the account itself). Same body/html_body/attachments rules as send_email.
    Marks the original as answered."""
    with _imap(account) as conn:
        conn.select(f'"{folder}"')
        original = email.message_from_bytes(_fetch_raw(conn, uid))
        msg_id = original.get("Message-ID")
        reply_target = original.get("Reply-To") or original.get("From")
        to = [parseaddr(reply_target)[1]]
        cc: list[str] = []
        if reply_all:
            for header in ("To", "Cc"):
                for _, addr in email.utils.getaddresses([original.get(header) or ""]):
                    if addr and addr.lower() != account.lower() and addr not in to and addr not in cc:
                        cc.append(addr)
        subject = _decode_header_value(original.get("Subject")) or ""
        if not re.match(r"^\s*(re|aw|sv)\s*:", subject, re.I):
            subject = f"Re: {subject}"
        msg = build_message(account, ", ".join(to), subject, body=body, html_body=html_body,
                            cc=", ".join(cc) or None, attachments=attachments,
                            in_reply_to=msg_id, references=original.get("References"))
        out = _send(account, msg, to + cc, save_to_sent)
        try:
            conn.uid("STORE", uid, "+FLAGS", "(\\Answered)")
        except imaplib.IMAP4.error:
            pass
    return out


mark_file_argument(mcp, "send_email_with_file", "attachment", max_size=int(MAX_ATTACHMENT_MB * 1024 * 1024),
                   description="The file to attach.")


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host=BIND_HOST, port=BIND_PORT)
