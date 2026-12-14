"""Markdown helpers that keep untrusted text inert: it cannot inject headings, links, code fences or raw HTML.

Derived Markdown is chunked with ``includeAncestorHeadings``, so a heading smuggled in through an email body or a
transcript would be attached to unrelated chunks; link text from untrusted fields could also impersonate sources.
"""

from __future__ import annotations

import re

_INLINE_SPECIALS = re.compile(r"([\\`*_\[\]<>|#])")
_BLOCK_STARTERS = ("#", "```", "~~~", "<")
_SETEXT_UNDERLINE = re.compile(r"^\s*(?:=+|-+)\s*$")


def md_inline(text: object) -> str:
    """Single-line, Markdown-inert form of untrusted text (subjects, titles, file names, transcripts)."""
    return _INLINE_SPECIALS.sub(r"\\\1", " ".join(str(text).split()))


def md_code(text: str) -> str:
    """Inline code span that survives backticks inside *text* (the fence is longer than any inner backtick run)."""
    if not text:
        return ""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def md_block(text: str) -> str:
    """Multi-line untrusted text in which no line can open a heading, a code fence or a raw HTML block."""
    lines = []
    for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.lstrip()
        if stripped.startswith(_BLOCK_STARTERS) or _SETEXT_UNDERLINE.match(line):
            line = f"{line[: len(line) - len(stripped)]}\\{stripped}"
        lines.append(line)
    return "\n".join(lines).strip()


def md_link(text: str, url: str) -> str:
    """A link with escaped text; *url* must already be percent-encoded by the caller."""
    return f"[{md_inline(text)}]({url})"


def md_table_cell(text: str) -> str:
    return text.replace("|", "\\|")
