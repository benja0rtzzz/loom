"""`storage.margin.compute_margin` — the threshold-margin rule:
``threshold - value`` for a condition that is exactly one ``m.<name> OP
literal`` comparison (``OP`` one of ``<``, ``<=``, ``>``, ``>=``), ``None``
for anything else. See the module docstring for the governor SCOPE ruling
this pins.
"""

from __future__ import annotations

import pytest

from loom.storage.margin import compute_margin


@pytest.mark.parametrize(
    "condition,measures,expected",
    [
        ("m.spend < 1000", {"spend": 733.52}, 266.48),
        ("1000 > m.spend", {"spend": 733.52}, 266.48),
        ("m.spend <= 1000", {"spend": 1200}, -200.0),
        ("m.x > 500", {"x": 733}, -233.0),
        ("m.x >= 500", {"x": 733}, -233.0),
        ("m.x < -5", {"x": -10}, 5.0),
        ("m.x < 5.0e2", {"x": 100}, 400.0),
        ("(m.x) < 1000", {"x": 100}, 900.0),
    ],
)
def test_compute_margin_is_difference(condition, measures, expected):
    assert compute_margin(condition, measures) == pytest.approx(expected)


def test_compute_margin_sign_by_operator():
    # Same distance from the threshold, opposite operator -- the margin
    # formula never normalizes per-operator (governor SCOPE: "the sign
    # showing which side passes"); `<` and `>` at the same value+threshold
    # produce the same magnitude, same sign (both read "threshold - value").
    under = compute_margin("m.x < 1000", {"x": 900})
    over = compute_margin("m.x > 1000", {"x": 900})
    assert under == over == 100.0


@pytest.mark.parametrize(
    "condition",
    [
        "m.x == 1000",  # equality, not one of the four relational ops
        "m.x != 1000",
        "m.x < 1000 && m.y > 2",  # compound
        "m.x < 1000 || m.y > 2",
        "m.x < m.y",  # two measures, no literal
        "1000 < 2000",  # two literals, no measure
        "m.x + 1 < 1000",  # arithmetic, not a bare measure
        'm["x"] < 1000',  # index form, not dot form
        "1 == 1",  # the trivial always-on condition
        "m.x.exists(y, y > 0)",  # macro, not a relation at all
    ],
)
def test_compute_margin_null_other_shape(condition):
    assert compute_margin(condition, {"x": 5, "y": 5}) is None


def test_compute_margin_null_absent():
    # The measure the condition names had no data (or the caller only
    # passed concrete measures and this one wasn't among them) -- `None`,
    # never a crash or a bogus comparison against a missing key.
    assert compute_margin("m.spend < 1000", {}) is None


@pytest.mark.parametrize("value", ["a string", True, {"group": 1}, None])
def test_compute_margin_null_non_numeric(value):
    assert compute_margin("m.x < 1000", {"x": value}) is None
