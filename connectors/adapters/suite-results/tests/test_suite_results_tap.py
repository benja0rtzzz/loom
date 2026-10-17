"""The suite-results tap against real pytest JUnit XML, written by a pytest run in a scratch folder.

The XML is what `pytest --junitxml` writes, not a hand-made imitation: the shape the tap reads is the
shape the suite produces (two edge cases use a hand-built file of that shape). Rule 4 of goal 2: a
missing or truncated file is never a pass and is reported as unreadable; the tap reads, it never
runs the suite or touches the directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from xml.etree import ElementTree

import pytest
from loom_tap_kit import assert_tap_conforms
from loom_tap_suite_results import tap

MIXED = """
import pytest

def test_pass(): assert True

def test_fail(): assert 1 == 2, "one is not two"

@pytest.mark.skip(reason="not now")
def test_skip(): pass

@pytest.fixture
def broken(): raise RuntimeError("fixture boom")

def test_error(broken): pass
"""
GREEN = "def test_a(): pass\n\ndef test_b(): pass\n\ndef test_c(): pass\n"


def _junit(folder, name, source):
    """Run real pytest on `source` and leave its `--junitxml` file at `folder/name`."""
    work = folder.parent / f"work-{name}"
    work.mkdir()
    (work / "test_sample.py").write_text(source)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
    argv = [sys.executable, "-m", "pytest", "test_sample.py", "-q", "-p", "no:cacheprovider", f"--junitxml={folder / name}"]
    subprocess.run(argv, cwd=work, env=env, capture_output=True, check=False)
    return folder / name


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    folder = tmp_path_factory.mktemp("results")
    _junit(folder, "mixed.xml", MIXED)
    _junit(folder, "green.xml", GREEN)
    return folder


def _read(folder, capsys):
    code = tap.run(["--dir", str(folder)])
    out, err = capsys.readouterr()
    messages = [json.loads(line) for line in out.splitlines()]
    records = {}
    for m in messages:
        if m["type"] == "RECORD":
            records.setdefault(m["stream"], []).append(m["record"])
    return code, records, out, err


def _seconds(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def test_conforms_to_the_kit(results):
    command = [sys.executable, "-m", "loom_tap_suite_results.tap", "--dir", str(results)]
    result = assert_tap_conforms(command, require_state=False)
    assert {m["stream"] for m in result.messages_of_type("SCHEMA")} == {"runs", "failures", "unreadable"}


def test_the_stream_keys_are_pinned(results, capsys):
    tap.run(["--dir", str(results)])
    schemas = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    keys = {m["stream"]: m["key_properties"] for m in schemas if m["type"] == "SCHEMA"}
    assert keys == {"runs": ["file"], "failures": ["file", "test"], "unreadable": ["file"]}


def test_one_run_record_per_file(results, capsys):
    code, records, _, _ = _read(results, capsys)
    runs = {r["file"]: r for r in records["runs"]}
    assert code == 0 and set(runs) == {"mixed.xml", "green.xml"}
    mixed = runs["mixed.xml"]
    assert (mixed["tests"], mixed["passed"], mixed["failed"], mixed["skipped"], mixed["errors"]) == (4, 1, 1, 1, 1)
    assert mixed["duration"] > 0
    green = runs["green.xml"]
    assert (green["tests"], green["passed"], green["failed"], green["errors"]) == (3, 3, 0, 0)


def test_time_is_the_suites_own(results, capsys):
    _, records, _, _ = _read(results, capsys)
    stamp = ElementTree.parse(results / "mixed.xml").getroot().find("testsuite").get("timestamp")
    run = next(r for r in records["runs"] if r["file"] == "mixed.xml")
    assert run["timestamp"].endswith("Z") and _seconds(run["timestamp"]) == pytest.approx(_seconds(stamp), abs=1e-3)


def test_one_record_per_failing_test(results, capsys):
    _, records, _, _ = _read(results, capsys)
    found = {f["test"]: f for f in records["failures"]}
    assert set(found) == {"test_sample::test_fail", "test_sample::test_error"}
    assert found["test_sample::test_fail"]["outcome"] == "failed"
    assert "one is not two" in found["test_sample::test_fail"]["message"]
    assert found["test_sample::test_error"]["outcome"] == "error"
    assert {f["file"] for f in found.values()} == {"mixed.xml"}


def test_a_green_file_has_no_failures(tmp_path, results, capsys):
    (tmp_path / "green.xml").write_bytes((results / "green.xml").read_bytes())
    _, records, _, _ = _read(tmp_path, capsys)
    assert records.get("failures", []) == [] and len(records["runs"]) == 1


def test_truncated_file_is_never_a_pass(tmp_path, results, capsys):
    whole = (results / "green.xml").read_bytes()
    (tmp_path / "cut.xml").write_bytes(whole[: len(whole) * 3 // 4])
    (tmp_path / "ok.xml").write_bytes(whole)
    os.utime(tmp_path / "cut.xml", (1_700_000_000, 1_700_000_000))
    code, records, _, err = _read(tmp_path, capsys)
    assert code == 0 and [r["file"] for r in records["runs"]] == ["ok.xml"] and "cut.xml" in err
    [cut] = records["unreadable"]
    assert (cut["file"], cut["timestamp"]) == ("cut.xml", "2023-11-14T22:13:20.000000Z") and cut["reason"]


def test_not_a_report_is_unreadable(tmp_path, capsys):
    (tmp_path / "page.xml").write_text("<html><body>hello</body></html>")
    (tmp_path / "empty.xml").write_text("")
    code, records, _, err = _read(tmp_path, capsys)
    assert code == 0 and set(records) == {"unreadable"} and "page.xml" in err and "empty.xml" in err
    assert {r["file"]: r["reason"] for r in records["unreadable"]} == {
        "empty.xml": "no element found: line 1, column 0", "page.xml": "no testsuite element"}


HAND_BUILT = (
    '<testsuites><testsuite name="pytest" errors="0" failures="1" skipped="0" tests="2">'
    '<testcase classname="t" name="a" time="1.5"/>'
    '<testcase classname="t" name="b" time="0.25"><failure message="{long}">{long}</failure></testcase>'
    "</testsuite></testsuites>")


def test_failure_text_is_cut_at_2000(tmp_path, capsys):
    (tmp_path / "long.xml").write_text(HAND_BUILT.format(long="x" * 5000))
    [failure] = _read(tmp_path, capsys)[1]["failures"]
    assert (len(failure["message"]), len(failure["detail"])) == (2000, 2000)


def test_duration_falls_back_to_testcases(tmp_path, capsys):
    (tmp_path / "hand.xml").write_text(HAND_BUILT.format(long="boom"))
    [run] = _read(tmp_path, capsys)[1]["runs"]
    assert (run["duration"], run["tests"], run["failed"]) == (1.75, 2, 1)


def test_empty_directory_emits_no_record(tmp_path, capsys):
    code, records, out, _ = _read(tmp_path, capsys)
    assert code == 0 and records == {} and out.count("SCHEMA") == 3


def test_missing_directory_fails_loudly(tmp_path, capsys):
    code, records, out, err = _read(tmp_path / "nowhere", capsys)
    assert code == 1 and out == "" and "not found" in err


def test_time_falls_back_to_the_file(tmp_path, results, capsys):
    bare = (results / "green.xml").read_text().replace("timestamp=", "stamp=")
    path = tmp_path / "bare.xml"
    path.write_text(bare)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    _, records, _, _ = _read(tmp_path, capsys)
    assert _seconds(records["runs"][0]["timestamp"]) == 1_700_000_000


def test_a_reread_emits_the_same_keys(results, capsys):
    first = _read(results, capsys)[2]
    assert first and _read(results, capsys)[2] == first


def test_the_tap_runs_nothing(results, capsys, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the tap started a process")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    assert _read(results, capsys)[0] == 0


def _snapshot(folder):
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in folder.iterdir()}


def test_the_directory_is_left_untouched(tmp_path, results, capsys):
    for p in results.iterdir():
        (tmp_path / p.name).write_bytes(p.read_bytes())
    (tmp_path / "cut.xml").write_text("<testsuite>")
    before = _snapshot(tmp_path)
    _read(tmp_path, capsys)
    assert _snapshot(tmp_path) == before
