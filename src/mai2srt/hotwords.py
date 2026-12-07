"""Keyword biasing terms for MAI-Transcribe-2.5 (``transcribeOptions.hotwords``).

The playground's own client caps the list at 1000 terms, 50 characters per
term and 8000 serialized characters, and accepts comma / Chinese comma /
newline as separators (its UI dedupes case-insensitively). These numbers are
mirrored here so a list that the site would reject never leaves the app.

Pure functions only: the UI renders the same rules with its own code, the
backend re-validates whatever arrives (a hand-edited config.json or a CLI flag
must not be able to smuggle a list the service will 400 on).
"""
from __future__ import annotations

import re
from typing import Iterable

#: playground caps (verified against its client bundle, 2026-12-07)
HOTWORDS_MAX_TERMS = 1000
HOTWORDS_MAX_TERM_CHARS = 50
HOTWORDS_MAX_CHARS = 8000

#: comma (half-width), Chinese comma, newline -- the separators the site uses
_SPLIT_RE = re.compile(r"[,，\n\r]+")


def split_text(text: str | None) -> list[str]:
    """Split a free-text keyword box into raw terms (empty pieces dropped)."""
    return [piece.strip() for piece in _SPLIT_RE.split(text or "") if piece.strip()]


def normalize_terms(terms: Iterable[object] | None) -> list[str]:
    """Trim, drop empties, dedupe case-insensitively, keep first spelling."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in terms or []:
        term = str(raw or "").strip()
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
    return out


def serialize(terms: Iterable[object] | None) -> str:
    """The wire form: one term per line, in the order the user entered them."""
    return "\n".join(normalize_terms(terms))


def first_problem(terms: Iterable[object] | None) -> str | None:
    """The reason the list is unusable, or None. Checked in cap order.

    ``too_many`` / ``too_long`` / ``too_big`` are stable codes: the API turns
    them into a 400 and the UI maps them onto a localized sentence.
    """
    items = normalize_terms(terms)
    if len(items) > HOTWORDS_MAX_TERMS:
        return "too_many"
    if any(len(t) > HOTWORDS_MAX_TERM_CHARS for t in items):
        return "too_long"
    if len(serialize(items)) > HOTWORDS_MAX_CHARS:
        return "too_big"
    return None
