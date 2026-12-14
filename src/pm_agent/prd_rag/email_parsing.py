"""Outlook ``.msg`` and RFC 822 ``.eml`` parsing for the ingester (bodies, headers and attachments, nested emails).

Malformed input never escapes as an arbitrary exception: ``parse_email_bytes`` turns any parser failure into an
``EmailParseError``. Header and body decoding degrade per field (an unreadable header becomes ``""``, an unknown
charset falls back to the raw payload with replacement characters), so one bad field does not lose the whole message.
"""

from __future__ import annotations

import email
import email.policy
import logging
import mimetypes
import pathlib
import re
from dataclasses import dataclass, field
from email.message import Message
from html.parser import HTMLParser
from typing import Any

from pm_agent.prd_rag.errors import EmailParseError

LOG = logging.getLogger(__name__)
MAX_ATTACHMENT_NAME_CHARS = 150


class _HTMLTextExtractor(HTMLParser):
    """Collects the text of HTML-only email bodies, skipping ``<script>`` / ``<style>`` and keeping line breaks."""

    _SKIP = frozenset({"script", "style", "head"})
    _BREAKS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BREAKS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        return re.sub(r"\n\s*\n+", "\n\n", "".join(self._chunks)).strip()


def html_to_plain_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.text()


@dataclass
class Attachment:
    filename: str
    data: bytes
    mime_type: str


@dataclass
class ParsedEmail:
    subject: str = ""
    sender: str = ""
    to: str = ""
    cc: str = ""
    date: str = ""
    message_id: str = ""
    body: str = ""
    container_format: str = ""
    attachments: list[Attachment] = field(default_factory=list)


def sanitize_attachment_name(raw_name: str, used_names: set[str]) -> str:
    """Safe, unique file name inside ``<source>-data/``: no path traversal, bounded length, collisions numbered."""
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", pathlib.PurePosixPath(raw_name.replace("\\", "/")).name).strip("._")
    clean = clean or "attachment.bin"
    stem, suffix = pathlib.PurePosixPath(clean).stem, pathlib.PurePosixPath(clean).suffix
    if len(clean) > MAX_ATTACHMENT_NAME_CHARS:
        suffix = suffix[:16]
        stem = stem[: MAX_ATTACHMENT_NAME_CHARS - len(suffix)]
        clean = f"{stem}{suffix}"
    candidate, counter = clean, 2
    while candidate in used_names:
        candidate, counter = f"{stem}_{counter}{suffix}", counter + 1
    used_names.add(candidate)
    return candidate


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _header(msg: Message, name: str) -> str:
    try:
        return _text(msg.get(name))
    except Exception as exc:  # pylint: disable=broad-exception-caught  # malformed headers raise anything
        LOG.warning("unreadable %s header: %s", name, exc)
        return ""


def _decoded_payload(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:  # unknown charset name
        return payload.decode("utf-8", errors="replace")


def _eml_body(msg: Message) -> str:
    get_body = getattr(msg, "get_body", None)
    part = get_body(preferencelist=("plain", "html")) if get_body else None
    if part is None:
        return ""
    try:
        content = part.get_content()
    except Exception:  # pylint: disable=broad-exception-caught  # unknown charsets etc.: decode the raw payload
        content = _decoded_payload(part)
    text = content if isinstance(content, str) else _decoded_payload(part)
    return html_to_plain_text(text) if part.get_content_type() == "text/html" else text


def _nested_message(part: Message) -> Message | None:
    payload = part.get_payload()
    if isinstance(payload, list) and payload and isinstance(payload[0], Message):
        return payload[0]
    return payload if isinstance(payload, Message) else None


def _message_bytes(msg: Message) -> bytes:
    try:
        return msg.as_bytes()
    except Exception:  # pylint: disable=broad-exception-caught  # non-ASCII headers under a 7-bit policy
        return msg.as_string().encode("utf-8", errors="replace")


def _eml_attachments(msg: Message) -> list[Attachment]:
    iter_attachments = getattr(msg, "iter_attachments", None)
    attachments: list[Attachment] = []
    for part in iter_attachments() if iter_attachments else []:
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            nested = _nested_message(part)
            if nested is None:
                continue
            name = part.get_filename() or f"{_header(nested, 'subject') or 'nested_email'}.eml"
            name = name if name.lower().endswith(".eml") else f"{name}.eml"
            attachments.append(Attachment(name, _message_bytes(nested), "message/rfc822"))
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes) and payload:
            attachments.append(Attachment(part.get_filename() or "attachment.bin", payload, ctype))
    return attachments


def parse_eml_bytes(raw_bytes: bytes) -> ParsedEmail:
    """Parses RFC 822 ``.eml`` bytes, including nested ``message/rfc822`` emails and HTML-only bodies."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    return ParsedEmail(subject=_header(msg, "subject"), sender=_header(msg, "from"), to=_header(msg, "to"),
                       cc=_header(msg, "cc"), date=_header(msg, "date"), message_id=_header(msg, "message-id"),
                       body=_eml_body(msg), container_format="RFC822 (.eml)", attachments=_eml_attachments(msg))


def _import_extract_msg() -> Any:
    try:
        import extract_msg  # pylint: disable=import-outside-toplevel
    except ImportError as exc:
        raise EmailParseError("Outlook .msg support needs the optional 'extract-msg' package: "
                              "pip install 'slb-pm-agent[prd-rag]'") from exc
    return extract_msg


def _msg_attachment(att: Any, module: Any) -> Attachment | None:
    name = _text(getattr(att, "longFilename", None) or getattr(att, "shortFilename", None)) or "attachment.bin"
    data = getattr(att, "data", None)
    if isinstance(data, module.MSGFile):  # embedded Outlook item
        exported = data.exportBytes() if hasattr(data, "exportBytes") else b""
        name = name if name.lower().endswith(".msg") else f"{name}.msg"
        return Attachment(name, bytes(exported), "application/vnd.ms-outlook") if exported else None
    if isinstance(data, (bytes, bytearray)) and data:
        mime = getattr(att, "mimetype", None) or mimetypes.guess_type(name)[0] or "application/octet-stream"
        return Attachment(name, bytes(data), str(mime))
    return None


def _msg_body(msg: Any) -> str:
    body = getattr(msg, "body", None)
    if body:
        return _text(body)
    html = getattr(msg, "htmlBody", None) or b""
    html_text = html.decode("utf-8", errors="replace") if isinstance(html, (bytes, bytearray)) else _text(html)
    return html_to_plain_text(html_text) if html_text else ""


def parse_msg_bytes(raw_bytes: bytes) -> ParsedEmail:
    """Parses Outlook OLE2 ``.msg`` bytes with ``extract_msg``, including embedded ``.msg`` items."""
    module = _import_extract_msg()
    with module.openMsg(raw_bytes) as msg:
        attachments = [item for item in (_msg_attachment(att, module) for att in (msg.attachments or [])) if item]
        return ParsedEmail(subject=_text(getattr(msg, "subject", "")), sender=_text(getattr(msg, "sender", "")),
                           to=_text(getattr(msg, "to", "")), cc=_text(getattr(msg, "cc", "")),
                           date=_text(getattr(msg, "date", "")), message_id=_text(getattr(msg, "messageId", "")),
                           body=_msg_body(msg), container_format="OLE2 Compound File Binary Format (MAPI .msg)",
                           attachments=attachments)


def parse_email_bytes(raw_bytes: bytes, ext: str) -> ParsedEmail:
    """Dispatches on the container format; any parser failure becomes an ``EmailParseError``."""
    try:
        return parse_msg_bytes(raw_bytes) if ext == ".msg" else parse_eml_bytes(raw_bytes)
    except EmailParseError:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught  # third-party parsers raise anything
        raise EmailParseError(f"cannot parse {ext} email: {type(exc).__name__}: {exc}") from exc
