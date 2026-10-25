"""The public value check and number parser (`loom.core.value_check`): the one implementation an
embedding app calls on a value a person chose and Loom's extraction calls on a model's. The
decimal-mark and grouping rules are pinned in `tests/test_core_loop.py`; this file pins the
public surface: what is exported, that the loop uses the same functions, and the parser."""

from __future__ import annotations

import pytest

import loom.core as core
from loom.core import loop, value_check


def test_one_public_implementation():
    for name in ("check_extracted_value", "parse_number", "numbers_in", "ValueCheck", "FoundNumber"):
        assert getattr(core, name) is getattr(value_check, name)
    assert loop.check_extracted_value is core.check_extracted_value
    assert loop.parse_number is core.parse_number
    for private in ("_check_extracted_value", "_NUMBER_RE", "_signed_number", "_parse_digits", "_coerce_number"):
        assert not hasattr(loop, private), private


def test_check_unpacks_as_a_pair():
    ok, snippet = core.check_extracted_value("Acme Corp", "string", "Paid $45.00 to ACME   corp on Monday.")
    verdict = core.check_extracted_value(45, "number", "Paid $45.00 to Acme Corp")

    assert ok and "ACME corp" in snippet
    assert verdict.ok and "45.00" in verdict.detail
    assert not core.check_extracted_value(46, "number", "Paid $45.00").ok


@pytest.mark.parametrize("value", [None, [], {}, object(), float("nan"), "", "  "])
@pytest.mark.parametrize("kind", ["number", "string", "date"])
def test_check_never_raises(value, kind):
    verdict = core.check_extracted_value(value, kind, "Paid $45.00 to Acme")

    assert verdict.ok is False and isinstance(verdict.detail, str)


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("1.234,50", 1234.5),
        ("$45.00", 45.0),
        ("-45,00 €", -45.0),
        (" 7 ", 7.0),
        (3, 3.0),
        (2.5, 2.5),
        ("1.2.3", None),  # the marks make no number
        ("about forty", None),
        ("45 dollars", None),  # the whole string is the number, not a sentence holding one
        (True, None),
        (None, None),
    ],
)
def test_parse_number_reads_whole_values(value, number):
    assert core.parse_number(value) == number


def test_numbers_in_gives_value_and_place():
    text = "Paid $45.00 on 2026-10-03, ref 1.2.3 and -5,50 back."

    found = core.numbers_in(text)

    assert [f.value for f in found] == [45.0, 2026.0, 10.0, 3.0, -5.5]  # '1.2.3' is no number; the date's '-' is no minus
    assert [text[f.start : f.end] for f in found][:1] == ["$45.00"]
    assert text[found[-1].start : found[-1].end] == "-5,50"
    assert core.numbers_in("no digits here") == []


def test_a_huge_number_is_no_number():
    huge = 10**400
    text = "ref " + "9" * 400 + " paid 45"

    assert core.parse_number(huge) is None and core.parse_number(float("inf")) is None
    assert core.parse_number("9" * 400) is None
    assert [f.value for f in core.numbers_in(text)] == [45.0]
    assert core.check_extracted_value(huge, "number", text).ok is False  # held, never an OverflowError
    assert core.check_extracted_value(float("inf"), "number", text).ok is False
    assert core.check_extracted_value(45, "number", text).ok is True
