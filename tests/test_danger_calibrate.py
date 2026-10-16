"""The frozen harm fit is checked and reported using retained SQLite observations, without git.

Known counts, rates (missing observations included), corrupted observations and
missing databases exercise the read-only boundary. No test regenerates or refits weights.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import danger  # noqa: E402
import danger_calibrate as cal  # noqa: E402
import kinds  # noqa: E402

pytestmark = pytest.mark.tooling

# (sha, the four features, code, hit, mutation_known, held_only, contracts_touched). The two observed flags tell
# their rows apart: held-only 1 of 2 against 1 of 1 for the held-not, contracts-touched 2 of 3 against 0 of 1,
# and a row with either unknown counts in neither.
_ROWS = [
    ("contract-hit", 1, 0, 1, 0, 1, 1, 0, 0, 1),
    ("contract-clean", 1, 0, 1, 0, 1, 0, 0, None, 1),
    ("hot-hit", 0, 1, 0, 0, 1, 1, 0, 1, 1),
    ("plain-clean", 0, 0, 0, 0, 1, 0, 0, 1, 0),
    ("unscored-prose", 0, 0, 0, 0, 0, 0, 0, None, None),
]
_COUNTS = {"commits": 5, "implicated": 2, "cells": {"0000": [1, 0], "0100": [1, 1], "1010": [2, 1]},
           "noncode": [1, 0]}
_FIT = {**_COUNTS, "features": list(danger.FEATURES), "intercept": -2.3946, "line": 0.3055,
        "weights": {"contracts_or_config": 1.4481, "churn": 0.9126, "feature": 0.7802, "mutation_unproven": 0.0},
        "churn": {"window": 10, "min": 3}, "auc": 0.8109, "history": False}


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE danger_calibration(
            sha TEXT PRIMARY KEY, contracts_or_config INTEGER, churn INTEGER, feature INTEGER,
            mutation_unproven INTEGER, code INTEGER, hit INTEGER, mutation_known INTEGER,
            held_only INTEGER, contracts_touched INTEGER)""")
        conn.executemany("INSERT INTO danger_calibration VALUES (?,?,?,?,?,?,?,?,?,?)", _ROWS)
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", str(path))
    return path


@pytest.fixture
def fit_file(tmp_path):
    path = tmp_path / "fit.json"
    path.write_text(json.dumps(_FIT))
    return path


def test_counts_reproduce_retained_rows(database):
    rows = cal.read_rows()
    assert cal.counts_of(rows) == _COUNTS
    assert cal.check_fit(_FIT, rows) == []
    assert [r for r in rows if r["sha"] == "unscored-prose"][0]["held_only"] is None


@pytest.mark.parametrize("key, value", [("commits", 99), ("implicated", 9), ("noncode", [0, 0]),
                                       ("cells", {"0000": [1, 0]})])
def test_changed_counts_are_refused(database, key, value):
    errors = cal.check_fit({**_FIT, key: value}, cal.read_rows())
    assert len(errors) == 1 and errors[0].startswith(f"{key}:")


def test_missing_observation_is_detected(database):
    with sqlite3.connect(database) as conn:
        conn.execute("DELETE FROM danger_calibration WHERE sha='hot-hit'")
    errors = cal.check_fit(_FIT, cal.read_rows())
    assert any(e.startswith("implicated:") for e in errors)
    assert any(e.startswith("cells:") for e in errors)


def test_check_needs_no_git_history(database, fit_file, monkeypatch, capsys):
    monkeypatch.setattr(danger, "git", lambda *_: pytest.fail("read git history"))
    before = fit_file.read_bytes(), database.read_bytes()
    assert cal.main(["--check", str(fit_file), "--repo", "/does-not-exist"]) == 0
    assert "matches its counts and the retained database rows" in capsys.readouterr().out
    assert (fit_file.read_bytes(), database.read_bytes()) == before


def test_report_reproduces_headlines(database, fit_file, capsys):
    assert cal.main(["--report", "--fit", str(fit_file)]) == 0
    text = capsys.readouterr().out
    for needle in ("5 commits, 2 implicated", "Held-only implicated: 1/2 (50.0%",
                   "Contracts-touched implicated: 2/3 (66.7%", "missing observations excluded",
                   "Frozen fitted harm AUC: 0.8109"):
        assert needle in text
    assert "AUC: 0.5" not in text and "Guessed" not in text and "Judge" not in text, "no old score is reported"


def test_the_report_defines_held_only(database, fit_file, capsys):
    """The column is defined where the report is, and says that older rows used a list that is gone."""
    assert cal.main(["--report", "--fit", str(fit_file)]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "Held-only: the commit touched only paths that hold as how we work" in text
    assert "recorded before schema 5 were computed from the retired path list, which differs from danger.CLASSES" in text


def test_a_table_has_no_retired_scores(database):
    """The scores the index once kept per commit have no reader here: the table has none, and every read works."""
    with sqlite3.connect(database) as conn:
        assert {r[1] for r in conn.execute("PRAGMA table_info(danger_calibration)")} == set(cal.COLUMNS)
    assert len(cal.read_rows()) == 5 and not {"guessed_danger", "judge_risk"} & set(cal.COLUMNS)


def test_missing_rates_stay_unavailable(database):
    rows = [{**r, "held_only": None, "contracts_touched": None} for r in cal.read_rows()]
    assert cal.report(rows, _FIT).count("0/0 (unavailable") == 2


@pytest.mark.parametrize("contents", [None, "not sqlite", "empty"])
def test_unreadable_database_refuses_check(tmp_path, fit_file, monkeypatch, capsys, contents):
    db = tmp_path / "unreadable.db"
    if contents == "empty":
        sqlite3.connect(db).close()
    elif contents:
        db.write_text(contents)
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", str(db))
    assert cal.main(["--check", str(fit_file)]) == 1
    assert "code-index database" in capsys.readouterr().err
    assert db.exists() is (contents is not None)


@pytest.mark.parametrize("args", [["--check", "{fit}"], ["--report", "--fit", "{fit}"]], ids=["check", "report"])
@pytest.mark.parametrize("column", ["held_only", "contracts_touched"])
def test_older_table_is_refused(database, fit_file, capsys, column, args):
    """A calibration table from before a column existed refuses in both modes, as a missing table does."""
    with sqlite3.connect(database) as conn:
        conn.execute(f"ALTER TABLE danger_calibration DROP COLUMN {column}")
    assert cal.main([a.format(fit=fit_file) for a in args]) == 1
    captured = capsys.readouterr()
    assert "code-index database" in captured.err and column in captured.err and captured.out == ""


def test_an_old_index_says_to_refresh(database, fit_file, capsys):
    """The column was renamed in the index's schema; its `refresh` migrates it and keeps the archive source (a full
    `index` would drop it), and this reader says to refresh."""
    with sqlite3.connect(database) as conn:
        conn.execute("ALTER TABLE danger_calibration RENAME COLUMN held_only TO floor7_only")
    assert cal.main(["--check", str(fit_file)]) == 1
    err = capsys.readouterr().err
    assert "no such column: held_only; refresh the index (`loom-code-index refresh`)" in err
    assert "loom-code-index index" not in err


def test_other_failures_give_no_such_hint(database, fit_file, capsys):
    """Only a missing column points at the index's migration; a table that is gone, or a file that is no database,
    says what it says."""
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE danger_calibration")
    assert cal.main(["--check", str(fit_file)]) == 1
    err = capsys.readouterr().err
    assert "no such table" in err and "refresh the index" not in err and "migrates" not in err


def test_empty_calibration_is_refused(database, fit_file, capsys):
    with sqlite3.connect(database) as conn:
        conn.execute("DELETE FROM danger_calibration")
    assert cal.main(["--check", str(fit_file)]) == 1
    assert "no retained calibration rows" in capsys.readouterr().err


@pytest.mark.parametrize("column, value", [("hit", 2), ("feature", None), ("held_only", 3), ("contracts_touched", 3),
                                          ("contracts_touched", "x"), ("held_only", "x")])
def test_corrupt_observation_is_refused(database, column, value):
    with sqlite3.connect(database) as conn:
        conn.execute(f"UPDATE danger_calibration SET {column}=? WHERE sha='hot-hit'", (value,))
    with pytest.raises(ValueError, match=f"invalid {column}"):
        cal.read_rows()


def test_refit_options_are_gone(capsys):
    for option in ("--write", "--until"):
        with pytest.raises(SystemExit) as stopped:
            cal.main([option, "anywhere"])
        assert stopped.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err


# Every value of the shipped scripts/danger-fit.json, spelled out: the fit never refits, so any edit
# to it by hand (a weight, the line, a count, the history switch) is a change this literal must show.
_SHIPPED = {
    "about": "Frozen numeric fit; scripts/danger_calibrate.py --check verifies retained code-index rows; never refit.",
    "commits": 111, "implicated": 22,
    "features": ["contracts_or_config", "churn", "feature", "mutation_unproven"],
    "churn": {"window": 10, "min": 3},
    "cells": {"0000": [25, 1], "0010": [33, 5], "0100": [3, 0], "0110": [4, 2],
              "1000": [6, 1], "1010": [8, 5], "1100": [5, 4], "1110": [7, 4]},
    "noncode": [20, 0], "intercept": -2.3946,
    "weights": {"contracts_or_config": 1.4481, "churn": 0.9126, "feature": 0.7802, "mutation_unproven": 0.0},
    "line": 0.3055, "auc": 0.8109, "history": False,
}


def test_tracked_fit_is_frozen():
    path = _ROOT / "scripts/danger-fit.json"
    assert json.loads(path.read_text(encoding="utf-8")) == _SHIPPED
    assert danger.load_fit(path)["history"] is False


# The columns Loom reads from the code index's database, spelled out, plus `git_commit`'s implicit rowid (ties break
# by insertion order). The index is an outside tool Loom never imports: its side of these columns is pinned by the
# contract test in its own repository.
_READ = {
    "source": ("id", "role"),
    "git_commit": ("source_id", "sha", "committed_at", "parent_count"),
    "commit_file": ("source_id", "sha", "path"),
    "danger_calibration": ("sha", "contracts_or_config", "churn", "feature", "mutation_unproven", "code", "hit",
                           "mutation_known", "held_only", "contracts_touched"),
}


def _database_of_read_columns(path: Path) -> Path:
    """A database holding only the columns above: a query that reads another one fails against it."""
    with closing(sqlite3.connect(path)) as conn:
        for table, columns in _READ.items():
            conn.execute(f"CREATE TABLE {table}({', '.join(columns)})")
    return path


def test_readers_fit_the_read_columns(tmp_path, monkeypatch):
    path = _database_of_read_columns(tmp_path / "read.db")
    monkeypatch.setenv("LOOM_CODE_INDEX_DB", str(path))
    monkeypatch.setattr(danger, "git", lambda *_: "")  # no local history: the archive alone
    manifest = kinds.load_manifest(kinds.default_manifest_path())
    assert cal.COLUMNS == _READ["danger_calibration"], "the columns the calibration reader needs are the pinned ones"
    assert danger.recent_sets(_ROOT, "HEAD", 10, manifest) == [], "the churn query must prepare against those columns"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO source(id, role) VALUES (1, 'archive')")
        conn.execute("INSERT INTO git_commit(source_id, sha, committed_at, parent_count) "
                     "VALUES (1, 'a1', '2020-01-01T00:00:00Z', 1)")
        conn.execute("INSERT INTO commit_file(source_id, sha, path) VALUES (1, 'a1', 'src/a.py')")
        conn.execute(f"INSERT INTO danger_calibration({', '.join(cal.COLUMNS[:8])}) VALUES (?,?,?,?,?,?,?,?)", _ROWS[0][:8])
        conn.commit()
    assert danger.recent_sets(_ROOT, "HEAD", 10, manifest) == [{"src/a.py"}]
    assert [r["sha"] for r in cal.read_rows()] == ["contract-hit"]
