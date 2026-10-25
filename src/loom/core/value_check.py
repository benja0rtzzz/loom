"""The check a value must pass to be believed, and the number reading it uses.

Loom runs `check_extracted_value` on every value a model extracts from a record's text
(ADR 0001 §8: checked against its source text, else held). An app embedding Loom calls the
same function on a value a person chose, so one implementation decides both. Pure and
deterministic: nothing here reads a store, a clock or a model.
"""

from __future__ import annotations

import math
import re
from typing import Any, NamedTuple

__all__ = ["FoundNumber", "ValueCheck", "check_extracted_value", "numbers_in", "parse_number"]

_CURRENCY_SIGNS = "$€£¥"
# A number in free text: an optional sign (never glued to a word, so the '-' in
# '2026-10-03' is a separator, not a minus), an optional currency sign, then
# digits whose '.'/',' marks sit between digits (a sentence-final '.' or ',' is
# punctuation, not part of the number).
_NUMBER_RE = re.compile(
    rf"(?:(?<!\w)(?P<sign>[-+]))?(?:[{_CURRENCY_SIGNS}]\s*)?(?P<digits>\d+(?:[.,]\d+)*)"
)
# The same shape for a value read as a whole string ('$45.00', '-45,00 €').
_NUMBER_VALUE_RE = re.compile(
    rf"(?P<sign>[-+])?(?:[{_CURRENCY_SIGNS}]\s*)?(?P<digits>\d+(?:[.,]\d+)*)(?:\s*[{_CURRENCY_SIGNS}])?"
)


class ValueCheck(NamedTuple):
    """The verdict on one value. `detail` is a short quote of where it sits in the text when
    `ok`, and why it was refused when not; it unpacks as `(ok, detail)`."""

    ok: bool
    detail: str


class FoundNumber(NamedTuple):
    """A number read out of free text: its `value` and the `text[start:end]` it came from."""

    value: float
    start: int
    end: int


def _is_grouped(digits: str, mark: str) -> bool:
    """`digits` read as thousands-grouped by `mark`: one to three leading digits
    (no leading zero), then groups of exactly three."""
    head, *groups = digits.split(mark)
    return bool(groups) and 1 <= len(head) <= 3 and head[0] != "0" and all(len(g) == 3 for g in groups)


def _parse_digits(digits: str) -> float | None:
    """E4's number reading of digits with '.'/',' marks, or `None` when they make
    no number ('1.2.3', '1,23.4'). A mark is grouping only between groups of
    exactly three digits; the last mark before one or two digits is the decimal
    mark ('45,00' is 45, never 4500: a 100x-wrong value must not pass); when
    both marks occur the later one is the decimal mark ('1.234,50'). The one
    ambiguity keeps its original reading: a lone ',' before exactly three digits
    is grouping ('1,234' is 1234), a lone '.' is decimal ('1.234' is 1.234)."""
    commas, periods = digits.count(","), digits.count(".")
    if not commas and not periods:
        return float(digits)
    if commas and periods:
        decimal = "," if digits.rfind(",") > digits.rfind(".") else "."
        grouping = "." if decimal == "," else ","
        head, _, tail = digits.rpartition(decimal)
        if decimal in head or not _is_grouped(head, grouping):
            return None
        return float(f"{head.replace(grouping, '')}.{tail}")
    mark = "," if commas else "."
    if commas + periods > 1:  # a repeated mark can only be grouping
        return float(digits.replace(mark, "")) if _is_grouped(digits, mark) else None
    head, _, tail = digits.partition(mark)
    if mark == "," and len(tail) == 3 and _is_grouped(digits, mark):
        return float(head + tail)
    return float(f"{head}.{tail}")


def _signed_number(sign: str | None, digits: str) -> float | None:
    value = _parse_digits(digits)
    if value is None or not math.isfinite(value):  # digits too many for a float make no number
        return None
    return -value if sign == "-" else value


def parse_number(value: Any) -> float | None:
    """`value` as a number, or `None` when it is not one. An `int` or `float` passes
    through (a `bool`, an `int` subclass, is no number, and neither is `nan`, `inf` or an
    integer too large for a float); a `str` is read with the rules the text check uses
    ('45,00' is 45, '$1,234.50' is 1234.5)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        match = _NUMBER_VALUE_RE.fullmatch(value.strip())
        return _signed_number(match["sign"], match["digits"]) if match else None
    return None


def numbers_in(text: str) -> list[FoundNumber]:
    """Every number in `text`, left to right, read the way the check reads them (grouping,
    decimal mark, currency sign); a run of digits that makes no number ('1.2.3') is left out."""
    found = []
    for match in _NUMBER_RE.finditer(text):
        value = _signed_number(match["sign"], match["digits"])
        if value is not None:
            found.append(FoundNumber(value, match.start(), match.end()))
    return found


def _snippet(text: str, start: int, end: int, *, window: int = 20) -> str:
    """The short quote around `text[start:end]` recorded
    in `Envelope.extracted` — a fixed character window, not a sentence
    boundary (the source text has no declared language to split on)."""
    lo, hi = max(0, start - window), min(len(text), end + window)
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    return prefix + text[lo:hi].strip() + suffix


def _check_string_field(value: Any, text: str) -> ValueCheck:
    """E4 string check: verbatim, ignoring case and collapsing whitespace
    runs on both sides -- `re.IGNORECASE` (not `.casefold()`) so the snippet
    keeps the source text's own casing."""
    if not isinstance(value, str) or not value.strip():
        return ValueCheck(False, f"{value!r} is not a non-empty string")
    pattern = re.escape(re.sub(r"\s+", " ", value.strip()))
    norm_text = re.sub(r"\s+", " ", text)
    match = re.search(pattern, norm_text, re.IGNORECASE)
    if match is None:
        return ValueCheck(False, f"{value!r} does not appear verbatim (case/whitespace-insensitive) in the source text")
    return ValueCheck(True, _snippet(norm_text, match.start(), match.end()))


def _check_number_field(value: Any, text: str) -> ValueCheck:
    """E4 number check: read every number in `text` (`numbers_in`) and accept a
    float-equal match anywhere in it."""
    target = parse_number(value)
    if target is None:
        return ValueCheck(False, f"{value!r} is not a number")
    for found in numbers_in(text):
        if math.isclose(found.value, target, rel_tol=1e-9, abs_tol=1e-9):
            return ValueCheck(True, _snippet(text, found.start, found.end))
    return ValueCheck(False, (
        f"{value!r} does not appear (after normalizing grouping/decimal/currency) "
        "in the source text"
    ))


def check_extracted_value(value: Any, kind: str, text: str) -> ValueCheck:
    """E4: the check, always on, no knob. Pure and deterministic -- pinned by
    `tests/test_core_loop.py`, which fails if this function is removed or
    bypassed. `kind` is the field's declared type: `"number"` is matched as a
    number, anything else as a string. Never raises -- a value that doesn't
    check is a held field (E5), not a cycle error."""
    return _check_number_field(value, text) if kind == "number" else _check_string_field(value, text)
