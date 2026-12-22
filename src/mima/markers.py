"""Strict, echo-safe `Mima-Request` marker parsing.

A marker is either a YAML frontmatter key ``mima_request: <req_id>`` or a
standalone metadata line such as ``Mima-Request: req_k7m3q9xd`` (or ``req_<uuid4>``
for requests made before 2026-12-05). Lines inside
fenced code blocks (``` or ~~~) are never considered. The same id appearing
several times (an echoed prompt plus the answer) is one match; two or more
distinct ids are a conflict; nothing found means "no marker". Nothing is ever
guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from mima.config import NAMES
from mima.util import REQ_ID_BODY

_PREFIX = '(?:' + '|'.join(map(re.escape, NAMES)) + ')'

# The specification's line pattern is
#   ^\s*(?:\*{1,2})?Mima-Request(?:\*{1,2})?\s*:\s*(?:\*{1,2})?(req_[0-9a-f-]{36})(?:\*{1,2})?\s*$
# MARKER_LINE_RE accepts exactly that form plus common, still-unambiguous
# Markdown decorations that browser-AI exporters add: a blockquote prefix,
# `_`/`*` emphasis or `backticks` around key or value, whitespace between the
# emphasis and the id (e.g. "**Mima-Request:** req_..."), and an escaped
# underscore ("req\_..."). It also takes a list bullet or number, a heading `#`,
# a space instead of the hyphen and a trailing period. Lines are passed through
# `clean_line` first (look-alike dashes, odd spaces, `\-`). The line must still
# contain nothing else.
MARKER_LINE_RE = re.compile(
    r"^\s*(?:>\s*)*(?:(?:[-*+]|\d{1,3}[.)])\s+)?(?:#{1,6}\s+)?"
    r"[*_`]{0,3}" + _PREFIX + r"[- ]?Request(?:[- ]?(start|end))?[*_`]{0,3}\s*:\s*[*_`]{0,3}\s*[*_`]{0,3}"
    r"(?P<id>req\\?_" + REQ_ID_BODY + ")"
    r"\s*[*_`]{0,3}\.?[*_`]{0,3}\s*$",
    re.IGNORECASE,
)
SPEC_MARKER_LINE_RE = re.compile(
    r"^\s*(?:\*{1,2})?Mima-Request(?:-(?:Start|End))?(?:\*{1,2})?\s*:\s*(?:\*{1,2})?(req_" + REQ_ID_BODY + r")(?:\*{1,2})?\s*$",
    re.IGNORECASE,
)
FRONTMATTER_ID_RE = re.compile(r"^req_" + REQ_ID_BODY + "$", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


@dataclass
class MarkerResult:
    status: str  # "found" | "none" | "conflict"
    request_id: str | None = None
    ids: list[str] = field(default_factory=list)
    lines: list[int] = field(default_factory=list)  # 1-based line numbers of line markers
    frontmatter: bool = False
    start: bool = False  # a Mima-Request-Start line (or frontmatter key) was found
    end: bool = False  # a Mima-Request-End line was found


# Chat sites and copy buttons change characters without changing what a line says.
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))
_SPACES = dict.fromkeys(map(ord, "\u00a0\u202f\u2007\u2009\u200a"), " ")
_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")
_CLEAN = {**_ZERO_WIDTH, **_SPACES, **_DASHES}


def clean_line(line: str) -> str:
    """A line with invisible characters removed and look-alike spaces and dashes made plain."""
    return line.translate(_CLEAN).replace("\\-", "-")


def match_marker_line(line: str) -> re.Match | None:
    return MARKER_LINE_RE.match(clean_line(line))


def decode(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    return text[1:] if text.startswith("﻿") else text


def split_frontmatter(lines: list[str]) -> tuple[int, int] | None:
    """Return (start, end) line indexes of the frontmatter delimiters, if any."""
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() in ("---", "..."):
            return 0, i
    return None


_FM_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*)\s*:(?:\s+(.*))?$")


def frontmatter_value(lines: list[str], key: str) -> str | None:
    """The plain value of a top-level `key: value` line in YAML frontmatter, or None.

    Only what a marker needs: an unindented key with a one-line value, optionally quoted and
    followed by a `# comment`. A key given twice counts as absent (YAML would reject it).
    """
    found: list[str] = []
    for line in lines:
        m = _FM_KEY_RE.match(line.rstrip())
        if not m or m.group(1) != key:
            continue
        value = (m.group(2) or "").strip()
        if value[:1] in "\"'" and len(value) >= 2:
            quote = value[0]
            close = value.find(quote, 1)
            value = value[1:close] if close > 0 else ""
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        found.append(value)
    return found[0] if len(found) == 1 and found[0] else None


def iter_lines_outside_fences(lines: list[str]):
    """Yield (index, line) for lines outside fenced code blocks (CommonMark rules)."""
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines):
        if fence_char:
            stripped = line.strip()
            if (
                len(line) - len(line.lstrip(" ")) <= 3
                and stripped
                and set(stripped) == {fence_char}
                and len(stripped) >= fence_len
            ):
                fence_char, fence_len = "", 0
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m:
            run, info = m.group(1), m.group(2)
            if run[0] == "`" and "`" in info:
                yield idx, line  # not a fence (backtick in info string)
                continue
            fence_char, fence_len = run[0], len(run)
            continue
        yield idx, line


def closed_fenced_blocks(lines: list[str]):
    """Yield (open_index, inner_lines) for every fenced code block that is closed."""
    fence_char, fence_len, start, inner = "", 0, 0, []
    for idx, line in enumerate(lines):
        if fence_char:
            stripped = line.strip()
            if (
                len(line) - len(line.lstrip(" ")) <= 3
                and stripped
                and set(stripped) == {fence_char}
                and len(stripped) >= fence_len
            ):
                yield start, inner
                fence_char, fence_len, inner = "", 0, []
            else:
                inner.append(line)
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence_char, fence_len, start = m.group(1)[0], len(m.group(1)), idx


def _normalise_id(raw: str) -> str:
    return raw.replace("\\", "").lower()


def find_marker(data: bytes | str) -> MarkerResult:
    text = decode(data) if isinstance(data, bytes) else data
    lines = text.splitlines()
    ids: list[str] = []
    line_numbers: list[int] = []
    from_frontmatter = False
    kinds: set[str] = set()

    def add(m: re.Match, line_no: int) -> None:
        ids.append(_normalise_id(m.group("id")))
        line_numbers.append(line_no)
        kinds.add((m.group(1) or "").lower())

    fm = split_frontmatter(lines)
    body_start = 0
    if fm:
        _, end = fm
        body_start = end + 1
        for name in NAMES:
            value = frontmatter_value(lines[1:end], f"{name}_request")
            if value is not None and FRONTMATTER_ID_RE.match(value):
                ids.append(value.lower())
                from_frontmatter = True
                kinds.add("start")
        # Frontmatter lines are metadata, never code: check them for line markers too.
        for i in range(1, end):
            m = match_marker_line(lines[i])
            if m:
                add(m, i + 1)

    # Head first (the normal place for the marker), then the rest of the document
    # so an echoed prompt followed by the answer is still detected; conflicting
    # ids anywhere outside code fences must be seen, so the whole body is scanned.
    body = lines[body_start:]
    for idx, line in iter_lines_outside_fences(body):
        m = match_marker_line(line)
        if m:
            add(m, body_start + idx + 1)

    # Some chat sites put the line in a code block despite being asked not to. Only when nothing was
    # found outside code blocks, a block holding the marker line and nothing else counts.
    if not ids:
        for start, inner in closed_fenced_blocks(body):
            content = [ln for ln in inner if ln.strip()]
            m = match_marker_line(content[0]) if len(content) == 1 else None
            if m:
                add(m, body_start + start + 2 + next(i for i, ln in enumerate(inner) if ln.strip()))

    distinct = list(dict.fromkeys(ids))
    if not distinct:
        return MarkerResult(status="none")
    if len(distinct) > 1:
        return MarkerResult(status="conflict", ids=distinct, lines=line_numbers, frontmatter=from_frontmatter)
    return MarkerResult(
        status="found", request_id=distinct[0], ids=distinct, lines=line_numbers, frontmatter=from_frontmatter,
        start="start" in kinds, end="end" in kinds,
    )


def looks_cut_off(marker: MarkerResult, text: str) -> bool:
    """True when an answer has its Start line but neither its End line nor a Mima-Summary line.

    Selecting text to copy easily leaves out just the last line, so a missing End line alone is
    not enough: the summary line just above it shows the rest arrived.
    """
    return marker.status == "found" and marker.start and not marker.end and not answer_meta(text)["summary"]


def strip_metadata_lines(text: str) -> list[str]:
    """Lines of a report without frontmatter and marker lines (for excerpts/titles)."""
    lines = text.splitlines()
    fm = split_frontmatter(lines)
    if fm:
        lines = lines[fm[1] + 1 :]
    return [ln for ln in lines if not match_marker_line(ln) and not _is_answer_meta_line(ln)]


def _is_answer_meta_line(line: str) -> bool:
    """`Mima-Summary:`/`Mima-Tags:` lines, the prompt's instruction asking for them and its
    request to be concise.

    Left out of excerpts (the summary is shown on its own) and of the prompt-echo comparison (their
    words, and the tags offered for reuse, say nothing about whether the text is an answer).
    """
    return bool(_META_LINE_RE.match(clean_line(line))) or line.strip().startswith(
        ("End your reply with these ", "Be concise: lead with the answer"))


def first_heading(text: str) -> str | None:
    lines = strip_metadata_lines(text)
    for _, line in iter_lines_outside_fences(lines):
        m = re.match(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if m:
            return m.group(1).strip()
    return None


def raw_excerpt(text: str, limit: int = 280) -> str:
    lines = [ln for ln in strip_metadata_lines(text) if ln.strip()]
    joined = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if len(joined) <= limit:
        return joined
    return joined[: limit - 1].rstrip() + "…"


_WORD_RE = re.compile(r"[^\W_]+")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall("\n".join(strip_metadata_lines(text)).lower())


def is_prompt_echo(text: str, prompt_text: str, known_text: str) -> bool:
    """True when ``text`` is (almost) only the prompt that was pasted, not an answer to it.

    ``prompt_text`` is the question as asked; ``known_text`` is everything Mima put around it
    (the paste-ready prompt). A copy of the prompt has nearly all of the prompt's word pairs, in its
    order, and adds almost no words of its own; a real answer adds many new words. Pairs rather
    than single words, so a short answer that reuses the question's words ("Is X safe on Y?" ->
    "No, X is not safe on Y.") is not taken for a copy.
    """
    if text.strip() in (known_text.strip(), prompt_text.strip()):
        return True
    prompt_seq, seq = _words(prompt_text), _words(text)
    if not prompt_seq or not seq:
        return False
    if len(prompt_seq) > 1:
        prompt_units, units = set(zip(prompt_seq, prompt_seq[1:])), set(zip(seq, seq[1:]))
    else:
        prompt_units, units = set(prompt_seq), set(seq)
    coverage = len(prompt_units & units) / len(prompt_units)
    novel = set(seq) - set(prompt_seq) - set(_words(known_text))
    return coverage >= 0.8 and len(novel) <= 10


# Mima's own instruction lines (current and older prompts), skipped in previews.
_INSTRUCTION_LINES = (
    "Start your reply by copying the next line",
    "End your reply with these ",
    "Be concise: lead with the answer",
    "Begin your reply with this exact line",
    "(Start your answer with the line above",
)


def first_line(text: str, limit: int = 100) -> str:
    """The first non-blank line after frontmatter and marker lines, shortened for a preview."""
    for ln in strip_metadata_lines(text):
        s = ln.strip()
        if s and not s.startswith(_INSTRUCTION_LINES):
            return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"
    return ""


# --------------------------------------------------------------------------- answer summary and tags

# The prompt asks the browser AI to end its reply with `Mima-Summary: …` and `Mima-Tags: …`.
# Lenient on purpose: chat sites add bold, backticks or list bullets, and a missing line is fine.
_META_LINE_RE = re.compile(r"^[\s>*_`#+-]*" + _PREFIX + r"-(Summary|Tags)[*_`\s]*:[*_`\s]*(.*?)[\s*_`]*$", re.I)
MAX_SUMMARY_CHARS = 300
MAX_TAGS = 8


def clean_tags(values) -> list[str]:
    """Lowercase, hyphenated, deduplicated tags; anything but letters, digits and `+#.-` is dropped."""
    out: list[str] = []
    for v in values:
        t = re.sub(r"\s+", "-", str(v).strip().strip("#`*'\"").strip().lower())
        t = re.sub(r"[^a-z0-9+#.-]", "", t).strip("-.")[:40]
        if t and t not in out:
            out.append(t)
    return out[:MAX_TAGS]


def answer_meta(text: str) -> dict:
    """The summary and tags an answer gives about itself (last occurrence wins; placeholders ignored)."""
    summary: str | None = None
    tags: list[str] = []
    for line in text.splitlines():
        m = _META_LINE_RE.match(clean_line(line))
        if not m:
            continue
        value = m.group(2).strip()
        if not value or value.startswith("<"):  # empty, or the prompt's own `<placeholder>`
            continue
        if m.group(1).lower() == "summary":
            summary = value if len(value) <= MAX_SUMMARY_CHARS else value[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"
        else:
            tags = clean_tags(re.split(r"[,;]", value)) or tags
    return {"summary": summary, "tags": tags}
