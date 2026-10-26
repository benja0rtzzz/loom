"""The exporter engine (ADR 0009) — `export_projection` turns a
declared `Bundle.export[name]` into stamped JSONL rows over the audit ledger.
Covers filter semantics (IN + AND), deterministic order, the six non-configurable
`loom.*` stamp keys, null-payload passthrough, the unknown-projection error, and a
CLI smoke test over `python -m loom.export`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.contracts import (
    Bundle,
    ExportColumn,
    ExportFormat,
    ExportProjection,
    ExportRow,
    ExportWhere,
)
from loom.export import ExportError, export_projection, write_jsonl
from loom.export.__main__ import main as export_main
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 7, 28, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(export: dict[str, ExportProjection], **overrides) -> Bundle:
    return make_bundle("export-test-agent", export=export, **overrides)


def _sft_projection(meta=None) -> ExportProjection:
    return ExportProjection(
        where=ExportWhere(checkpoint_stage=[CheckpointStage.executed], outcome=[LedgerOutcome.success]),
        row=ExportRow(
            prompt=ExportColumn.context_ref,
            completion=ExportColumn.model_output,
            meta=meta or [ExportColumn.timestamp, ExportColumn.proposal_id],
        ),
        format=ExportFormat.prompt_completion,
    )


@pytest.fixture
def bundle() -> Bundle:
    return _bundle({"sft": _sft_projection()})


@pytest.fixture
def backend(bundle, tmp_path):
    be = SqliteStorageBackend(bundle, base_dir=tmp_path)
    yield be
    be.close()


# --- filter semantics + order --------------------------------------------------


def test_filters_are_in_and_and_composed(bundle, backend, tmp_path):
    backend.write_audit(
        AuditEntry(
            proposal_id="p-match",
            timestamp=_T0,
            checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success,
            context_ref="ctx-match",
            model_output={"recommendation": "do the thing"},
        )
    )
    # Right checkpoint_stage, wrong outcome -- must be excluded (AND, not OR).
    backend.write_audit(
        AuditEntry(
            proposal_id="p-wrong-outcome",
            timestamp=_T0 + timedelta(seconds=1),
            checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.handler_error,
            context_ref="ctx-wrong-outcome",
            model_output={"recommendation": "nope"},
        )
    )
    # Right outcome, wrong checkpoint_stage -- must be excluded.
    backend.write_audit(
        AuditEntry(
            proposal_id="p-wrong-stage",
            timestamp=_T0 + timedelta(seconds=2),
            checkpoint_stage=CheckpointStage.validated,
            context_ref="ctx-wrong-stage",
        )
    )
    backend.close()

    rows = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert [r["meta"]["proposal_id"] for r in rows] == ["p-match"]


def test_unset_filter_matches_all(tmp_path):
    # where.outcome unset -> no filter on outcome; only checkpoint_stage narrows.
    b = _bundle({
        "any_outcome": ExportProjection(
            where=ExportWhere(checkpoint_stage=[CheckpointStage.executed]),
            row=ExportRow(
                prompt=ExportColumn.context_ref, completion=ExportColumn.model_output,
                meta=[ExportColumn.proposal_id, ExportColumn.outcome],
            ),
        )
    })
    be = SqliteStorageBackend(b, base_dir=tmp_path)
    be.write_audit(
        AuditEntry(proposal_id="p-a", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
                   outcome=LedgerOutcome.success)
    )
    be.write_audit(
        AuditEntry(proposal_id="p-b", timestamp=_T0 + timedelta(seconds=1),
                   checkpoint_stage=CheckpointStage.executed, outcome=LedgerOutcome.handler_error)
    )
    be.close()

    rows = list(export_projection(b, "any_outcome", base_dir=tmp_path))
    assert [r["meta"]["proposal_id"] for r in rows] == ["p-a", "p-b"]
    assert [r["meta"]["outcome"] for r in rows] == ["success", "handler_error"]


def test_rows_ordered_by_timestamp(bundle, backend, tmp_path):
    later = _T0 + timedelta(hours=1)
    earlier = _T0 - timedelta(hours=1)
    for pid, ts in (("p-later", later), ("p-earlier", earlier), ("p-mid", _T0)):
        backend.write_audit(
            AuditEntry(
                proposal_id=pid, timestamp=ts, checkpoint_stage=CheckpointStage.executed,
                outcome=LedgerOutcome.success,
            )
        )
    backend.close()

    rows = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert [r["meta"]["proposal_id"] for r in rows] == ["p-earlier", "p-mid", "p-later"]


def test_timestamp_ties_insertion_order(bundle, backend, tmp_path):
    # Three rows sharing one timestamp -- ADR 0004 §2's tie-break precedent (insertion
    # order) is what makes this deterministic rather than incidental.
    for pid in ("p-1", "p-2", "p-3"):
        backend.write_audit(
            AuditEntry(
                proposal_id=pid, timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
                outcome=LedgerOutcome.success,
            )
        )
    backend.close()

    rows = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert [r["meta"]["proposal_id"] for r in rows] == ["p-1", "p-2", "p-3"]


# --- stamp ----------------------------------------------------------------------


def test_rows_carry_six_stamp_keys(bundle, backend, tmp_path):
    backend.write_audit(
        AuditEntry(
            proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success, context_ref="ctx", model_output={"a": 1},
            cycle_id="c-1",
        )
    )
    backend.write_audit(
        AuditEntry(
            proposal_id="p-2", timestamp=_T0 + timedelta(seconds=1),
            checkpoint_stage=CheckpointStage.executed, outcome=LedgerOutcome.success,
            cycle_id="c-2",
        )
    )
    backend.close()

    rows = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert len(rows) == 2
    for row, proposal_id, cycle_id in zip(rows, ["p-1", "p-2"], ["c-1", "c-2"]):
        meta = row["meta"]
        assert meta["loom.bundle"] == bundle.name
        assert meta["loom.bundle_revision"] == bundle.revision
        assert meta["loom.proposal_id"] == proposal_id
        assert meta["loom.projection"] == "sft"
        assert isinstance(meta["loom.exported_at"], str) and meta["loom.exported_at"]
        assert meta["loom.cycle_id"] == cycle_id
    # One timestamp per export invocation -- both rows share it.
    assert rows[0]["meta"]["loom.exported_at"] == rows[1]["meta"]["loom.exported_at"]


def test_stamp_null_cycle_id(bundle, backend, tmp_path):
    # A ledger row written before cycle_id existed has NULL cycle_id -- export
    # includes the key with value null, not omitted.
    backend.write_audit(
        AuditEntry(
            proposal_id="p-no-cycle", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success, context_ref="ctx", model_output={"a": 1},
            cycle_id=None,
        )
    )
    backend.close()

    [row] = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert row["meta"]["loom.cycle_id"] is None


def test_stamp_keys_no_meta_collision(tmp_path):
    # meta also names `proposal_id` (unprefixed) -- both the bare column and the
    # namespaced stamp key must be present, distinguished by the `loom.` prefix.
    b = _bundle({
        "sft": ExportProjection(
            where=ExportWhere(checkpoint_stage=[CheckpointStage.executed]),
            row=ExportRow(
                prompt=ExportColumn.context_ref, completion=ExportColumn.model_output,
                meta=[ExportColumn.proposal_id],
            ),
        )
    })
    be = SqliteStorageBackend(b, base_dir=tmp_path)
    be.write_audit(
        AuditEntry(proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.executed)
    )
    be.close()

    [row] = list(export_projection(b, "sft", base_dir=tmp_path))
    assert row["meta"]["proposal_id"] == "p-1"
    assert row["meta"]["loom.proposal_id"] == "p-1"


# --- row mapping: verbatim text (prompt/completion) vs typed value (meta) -------


def test_null_payload_json_null(bundle, backend, tmp_path):
    # A historical row written under `payloads: lean` (or a shredded row) has NULL
    # model_output/context_ref -- a data fact, never an export-time error.
    backend.write_audit(
        AuditEntry(
            proposal_id="p-null", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success, context_ref=None, model_output=None,
        )
    )
    backend.close()

    [row] = list(export_projection(bundle, "sft", base_dir=tmp_path))
    assert row["prompt"] is None
    assert row["completion"] is None


def test_completion_verbatim_meta_parsed(tmp_path):
    """The subtle asymmetry decided here: `completion` (mapped to
    `model_output`, a dict-typed column) reads as its stored *text* -- a JSON
    string -- while the same column named in `meta` reads as the entry's own
    typed (parsed) value, a nested object. Both project the same underlying row."""
    b = _bundle({
        "both": ExportProjection(
            where=ExportWhere(),
            row=ExportRow(
                prompt=ExportColumn.context_ref, completion=ExportColumn.model_output,
                meta=[ExportColumn.model_output, ExportColumn.token_usage],
            ),
        )
    })
    be = SqliteStorageBackend(b, base_dir=tmp_path)
    be.write_audit(
        AuditEntry(
            proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.proposed,
            context_ref="ctx", model_output={"recommendation": "do it"},
            token_usage={"prompt_tokens": 5},
        )
    )
    be.close()

    [row] = list(export_projection(b, "both", base_dir=tmp_path))
    assert row["completion"] == json.dumps({"recommendation": "do it"})
    assert isinstance(row["completion"], str)
    assert row["meta"]["model_output"] == {"recommendation": "do it"}
    assert row["meta"]["token_usage"] == {"prompt_tokens": 5}


# --- unknown projection ----------------------------------------------------------


def test_unknown_projection_names_choices(bundle, tmp_path):
    with pytest.raises(ExportError, match=r"unknown export projection 'nope'.*sft"):
        list(export_projection(bundle, "nope", base_dir=tmp_path))


def test_unknown_projection_before_open(bundle, tmp_path):
    # No ledger file exists at all (nothing was ever written/bootstrapped for this
    # bundle+base_dir) -- an ExportError about the bad name, never a sqlite open error.
    with pytest.raises(ExportError, match="unknown export projection"):
        list(export_projection(bundle, "nope", base_dir=tmp_path / "never-created"))


def test_missing_ledger_raises(bundle, tmp_path):
    with pytest.raises(ExportError, match="no ledger found"):
        list(export_projection(bundle, "sft", base_dir=tmp_path / "never-created"))


# --- write_jsonl --------------------------------------------------------------


def test_write_jsonl_one_object_per_line(bundle, backend, tmp_path):
    backend.write_audit(
        AuditEntry(
            proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success, context_ref="ctx", model_output={"a": 1},
        )
    )
    backend.close()

    rows = export_projection(bundle, "sft", base_dir=tmp_path)
    import io
    buf = io.StringIO()
    count = write_jsonl(rows, buf)
    assert count == 1
    lines = buf.getvalue().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["meta"]["loom.projection"] == "sft"


# --- CLI smoke test -------------------------------------------------------------


def _write_cli_bundle(tmp_path: Path, db_path: Path) -> Path:
    data = {
        "name": "export-cli-agent",
        "schema_version": "v1",
        "goal": {"objectives": {"noop": "1 == 1"}},
        "behavior": {"directive": "a test bundle"},
        "inference": {
            "provider": "local", "model": "m", "endpoint": "http://127.0.0.1:8080/v1", "location": "local",
            "structured_output": "prompt_fallback",
        },
        "storage": {"options": {"path": str(db_path)}},
        "export": {
            "sft": {
                "where": {"checkpoint_stage": ["executed"], "outcome": ["success"]},
                "row": {
                    "prompt": "context_ref", "completion": "model_output",
                    "meta": ["timestamp", "proposal_id"],
                },
                "format": "prompt_completion",
            }
        },
    }
    path = tmp_path / "bundle.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_cli_smoke_writes_jsonl_to_out_file(tmp_path):
    # The CLI's one real-process run; the other two call its `main()` in-process.
    db_path = tmp_path / "cli.sqlite3"
    bundle_path = _write_cli_bundle(tmp_path, db_path)

    from loom.config import load_bundle
    cli_bundle = load_bundle(bundle_path)
    be = SqliteStorageBackend(cli_bundle)  # honors storage.options.path, base_dir unused
    be.write_audit(
        AuditEntry(
            proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success, context_ref="ctx", model_output={"a": 1},
        )
    )
    be.close()

    out_path = tmp_path / "out.jsonl"
    result = subprocess.run(
        [sys.executable, "-m", "loom.export", str(bundle_path), "sft", "--out", str(out_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "1 row(s)" in result.stderr
    lines = out_path.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["prompt"] == "ctx"
    assert row["completion"] == json.dumps({"a": 1})
    assert row["meta"]["loom.projection"] == "sft"


def test_cli_smoke_defaults_to_stdout(tmp_path, capsys):
    db_path = tmp_path / "cli2.sqlite3"
    bundle_path = _write_cli_bundle(tmp_path, db_path)

    from loom.config import load_bundle
    cli_bundle = load_bundle(bundle_path)
    be = SqliteStorageBackend(cli_bundle)
    be.write_audit(
        AuditEntry(
            proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.executed,
            outcome=LedgerOutcome.success,
        )
    )
    be.close()

    assert export_main([str(bundle_path), "sft"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["meta"]["loom.projection"] == "sft"


def test_cli_unknown_projection_nonzero(tmp_path, capsys):
    db_path = tmp_path / "cli3.sqlite3"
    bundle_path = _write_cli_bundle(tmp_path, db_path)

    assert export_main([str(bundle_path), "nope"]) == 1
    out = capsys.readouterr()
    assert "unknown export projection" in out.err
    assert out.out == ""
