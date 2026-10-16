"""End-to-end: the kit driving the real `tap-example` console script as a
subprocess. This is the suite's proof that the kit's stdio contract and
tap-example's implementation agree -- the same role
`tests/test_singer_launcher.py`'s fixture tap plays for Loom's launcher,
except here the tap under test is a real installed package, not an inline
fixture script (`taps/tap-example` is the workspace member new taps copy).
"""

from __future__ import annotations

from loom_tap_kit import assert_tap_conforms


def test_tap_example_conforms():
    result = assert_tap_conforms(["tap-example"])
    records = result.messages_of_type("RECORD")
    assert len(records) == 3
    assert {r["record"]["name"] for r in records} == {"alpha", "beta", "gamma"}


def test_tap_example_resumes_past_state(tmp_path):
    import json

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"last_id": "2"}), encoding="utf-8")

    result = assert_tap_conforms(["tap-example", "--state", str(state_path)])
    records = result.messages_of_type("RECORD")
    assert [r["record"]["id"] for r in records] == ["3"]
