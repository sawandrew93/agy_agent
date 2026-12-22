"""HTML/email cleanup, basic PII redaction, and safe HTML formatting utilities."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser


_BLOCK_TAGS = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

_QUOTE_HEADERS = re.compile(
    r"(?im)^(on .+ wrote:|from:\s.+|sent:\s.+|-----original message-----|_{5,}|>{2,}).*$"
)
_SIGNATURE_SPLIT = re.compile(r"(?m)^(--\s*$|best regards,?|kind regards,?|regards,?|thanks\s*&?\s*regards,?)\s*$", re.I)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s\-()]{7,}\d)(?!\w)")
_SECRET_RE = re.compile(
    r"(?i)\b(api[_\s-]?key|password|passwd|pwd|secret|bearer|token)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?"
)
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


class _HTMLToTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in {"script", "style"}:
            self._skip_depth += 1
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def html_to_text(raw: str | None) -> str:
    """Convert HTML from Odoo descriptions or chatter messages into plain text."""
    if not raw:
        return ""
    parser = _HTMLToTextParser()
    parser.feed(raw)
    parser.close()
    text = parser.get_text()
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()


def strip_email_noise(text: str) -> str:
    """Drop quoted reply chains and common email signatures."""
    if not text:
        return ""
    lines: list[str] = []
    for line in text.splitlines():
        if _QUOTE_HEADERS.match(line.strip()):
            break
        if line.lstrip().startswith(">"):
            continue
        lines.append(line)
    joined = "\n".join(lines).strip()
    sig_match = _SIGNATURE_SPLIT.search(joined)
    if sig_match and sig_match.start() > 40:
        joined = joined[: sig_match.start()].strip()
    return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def redact_sensitive(text: str) -> str:
    """Basic redaction for secrets, email addresses, and phone numbers before KB indexing."""
    if not text:
        return ""
    redacted = _SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    redacted = _EMAIL_RE.sub("[EMAIL]", redacted)
    redacted = _PHONE_RE.sub("[PHONE]", redacted)
    return redacted


def clean_ticket_text(raw_html: str | None, *, redact: bool = False) -> str:
    """Convert Odoo HTML content to clean text suitable for LLM prompts or embeddings."""
    text = strip_email_noise(html_to_text(raw_html))
    if redact:
        text = redact_sensitive(text)
    return text


def escape_html(text: str) -> str:
    """Escape untrusted text for safe insertion into Odoo HTML log notes."""
    return html.escape(str(text), quote=True)


def text_to_html_paragraphs(text: str) -> str:
    """Render plain text safely as HTML line breaks."""
    escaped = escape_html(text.strip())
    return escaped.replace("\n", "<br/>")
