"""Small shared helpers: IDs, timestamps, validation, normalisation."""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import uuid
from typing import Any

from mima.errors import ValidationError

ID_PREFIXES = ("req", "rep", "dec", "imp", "ver")
# Request ids are short (req_k7m3q9xd): they are pasted into a browser AI twice with every
# question, so every character costs tokens. 8 characters from 31 that are hard to confuse (no 0/o,
# 1/l/i) give ~8.5e11 codes; a typo almost never names another real request. Uniqueness is not left
# to chance: the id is the requests table's primary key, and `ask` draws again on a clash.
# Requests made before 2026-12-05 keep their req_<uuid4> ids; both forms are accepted everywhere.
SHORT_ID_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
SHORT_ID_LENGTH = 8
REQ_ID_BODY = r"(?:[0-9a-f-]{36}|[2-9a-hjkmnp-z]{8})"
_LOOSE_ID_RE = re.compile(r"^(?:(rep|dec|imp|ver)_[0-9a-f-]{36}|(req)_" + REQ_ID_BODY + r")$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def new_id(prefix: str) -> str:
    if prefix not in ID_PREFIXES:
        raise ValueError(f"unknown id prefix {prefix!r}")
    return f"{prefix}_{uuid.uuid4()}"


def new_request_id() -> str:
    """A short request id. The caller must still check it is unused (see research.ask)."""
    return "req_" + "".join(secrets.choice(SHORT_ID_ALPHABET) for _ in range(SHORT_ID_LENGTH))


def id_prefix(value: str) -> str | None:
    m = _LOOSE_ID_RE.match(value or "")
    return (m.group(1) or m.group(2)) if m else None


def require_id(value: str, prefix: str, what: str | None = None) -> str:
    value = (value or "").strip().lower()
    if id_prefix(value) != prefix:
        raise ValidationError(
            f"invalid {what or prefix} id {value!r}: expected {'req_<8 letters/digits>' if prefix == 'req' else prefix + '_<uuid4>'}",
            details={"value": value},
        )
    return value


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ValidationError(
            f"invalid project slug {slug!r}: use 1-64 lowercase letters, digits, '-' or '_' (starting with a letter or digit)",
            details={"value": slug},
        )
    return slug


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=False)


def collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def truncate(text: str, limit: int) -> str:
    text = collapse_ws(text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def require_text(value: Any, field: str) -> str:
    if value is None or not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required and must be non-empty text")
    return value.strip()


def optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be text")
    value = value.strip()
    return value or None


# --------------------------------------------------------------------------- text output


def to_text(data: Any) -> str:
    """Readable, YAML-like block text for people (machines use --json).

    Mappings print as `key: value`, lists as `- item`, and text spanning several lines as an
    indented `|` block. Strings are never quoted: this is for reading, not for parsing back.
    """
    return "\n".join(_text_lines(data, 0)) if isinstance(data, (dict, list)) and data else _scalar(data)


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return "{}"
    if isinstance(value, list):
        return "[]"
    if isinstance(value, str) and value == "":
        return "''"
    return str(value)


def _is_block(value: Any) -> bool:
    return (isinstance(value, (dict, list)) and bool(value)) or (isinstance(value, str) and "\n" in value)


def _text_lines(data: Any, indent: int) -> list[str]:
    pad = " " * indent
    out: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, str) and "\n" in value:
                out.append(f"{pad}{key}: |")
                out.extend(f"{pad}  {line}" if line else "" for line in value.rstrip("\n").split("\n"))
            elif _is_block(value):
                out.append(f"{pad}{key}:")
                out.extend(_text_lines(value, indent + 2))
            else:
                out.append(f"{pad}{key}: {_scalar(value)}")
    elif isinstance(data, list):
        for item in data:
            if _is_block(item):
                inner = _text_lines(item, indent + 2) if not isinstance(item, str) else _text_lines({"": item}, indent)
                if isinstance(item, str):
                    out.append(f"{pad}- |")
                    out.extend(inner[1:])
                else:
                    out.append(f"{pad}- {inner[0][indent + 2:]}")
                    out.extend(inner[1:])
            else:
                out.append(f"{pad}- {_scalar(item)}")
    else:
        out.append(pad + _scalar(data))
    return out
