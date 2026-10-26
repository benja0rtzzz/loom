"""`LoomError` taxonomy: one root every runtime error shares, plus the single
`BundleInvalid` wrap where config invalidity surfaces (`src/loom/errors.py`).

Guards: (1) every runtime exception class Loom raises is a `LoomError`, one
root a consumer can catch to mean "something in Loom went wrong";
(2) `config.load_bundle` is the one seam translating pydantic's
`ValidationError` into `BundleInvalid` (original kept as `__cause__`) —
direct `Bundle.model_validate` calls stay raw pydantic on purpose;
(3) the CLI (`python -m loom.config`) routes every argument through
`load_bundle`, so an invalid bundle fails loudly (non-zero exit, stderr)
instead of describing a partial, unvalidated dict.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.config import describe_agent, load_bundle, load_config
from loom.config.__main__ import main as cli_main
from loom.contracts.bundle import Bundle
from loom.errors import BundleInvalid, LoomError
from loom.inference.embeddings import EmbeddingsUnavailable
from loom.inference.structured import EmissionInvalid, UnsupportedStructuredOutputMode
from loom.inference.types import InferenceError, TransportError
from loom.safety.evaluator import ObjectiveEvaluationError
from loom.safety.measures import MeasureCardinalityError, MeasureComputationError
from loom.storage.rollup import RollupStateCorruption
from loom.tools.codex_cli import CodexCliError, CodexCliNotFound, CodexCliTimeout

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_VALID_BUNDLE = "tests/bundles/bundle.fleet.yaml"

# Every runtime exception class the codebase raises (CLAUDE.md brief 04-loom-error
# enumerates seven roots + their existing subclasses); each must now trace back to
# LoomError instead of bare RuntimeError.
_RUNTIME_CLASSES = [
    CodexCliError,
    CodexCliNotFound,
    CodexCliTimeout,
    RollupStateCorruption,
    MeasureComputationError,
    MeasureCardinalityError,
    ObjectiveEvaluationError,
    InferenceError,
    TransportError,
    EmbeddingsUnavailable,
    EmissionInvalid,
    UnsupportedStructuredOutputMode,
]


@pytest.mark.parametrize("cls", _RUNTIME_CLASSES, ids=lambda c: c.__name__)
def test_runtime_classes_subclass_loom_error(cls):
    assert issubclass(cls, LoomError)


def test_bundle_invalid_is_loom_error():
    assert issubclass(BundleInvalid, LoomError)


def test_internal_hierarchy_preserved():
    """Reparenting the root must not flatten the existing subclass relationships."""
    assert issubclass(CodexCliNotFound, CodexCliError)
    assert issubclass(CodexCliTimeout, CodexCliError)
    assert issubclass(MeasureCardinalityError, MeasureComputationError)
    assert issubclass(TransportError, InferenceError)
    assert issubclass(EmbeddingsUnavailable, InferenceError)
    assert issubclass(EmissionInvalid, InferenceError)
    assert issubclass(UnsupportedStructuredOutputMode, InferenceError)


def test_load_bundle_valid_returns_bundle():
    bundle = load_bundle(_VALID_BUNDLE)
    assert isinstance(bundle, Bundle)


def test_load_invalid_keeps_cause(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad-bundle\n")
    with pytest.raises(BundleInvalid) as exc_info:
        load_bundle(bad)
    assert isinstance(exc_info.value.__cause__, ValidationError)


def test_load_invalid_message_locates(tmp_path):
    """The wrap must carry enough to find the failure without unwrapping — not just
    'validation failed'."""
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad-bundle\n")
    with pytest.raises(BundleInvalid, match="schema_version"):
        load_bundle(bad)


def test_load_does_not_swallow_others(tmp_path):
    """The wrap translates ValidationError only — it must not become a catch-all that
    tolerates nothing means tolerates nothing, not something."""
    missing = tmp_path / "does-not-exist.yaml"
    with pytest.raises(FileNotFoundError):
        load_bundle(missing)


# --- CLI rider: `python -m loom.config` routes through `load_bundle` first --------


def test_cli_valid_bundle_exits_zero(capsys):
    exit_code = cli_main([_VALID_BUNDLE])
    out = capsys.readouterr()
    assert exit_code == 0
    assert out.err == ""
    assert "fleet-monitor" in out.out  # bundle.fleet.yaml's `name`
    assert "goal" in out.out


def test_cli_invalid_bundle_nonzero(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad-bundle\n")  # missing schema_version -> fails Bundle validation
    exit_code = cli_main([str(bad)])
    out = capsys.readouterr()
    assert exit_code != 0
    assert out.out == ""  # no partial description ever printed
    assert "schema_version" in out.err


def test_cli_matches_describe_agent(capsys):
    """The DoD's "valid bundles describe exactly as today" clause: the rider must not
    change a single character of a valid bundle's rendered output."""
    exit_code = cli_main([_VALID_BUNDLE])
    out = capsys.readouterr()
    assert exit_code == 0
    expected = describe_agent(load_config(_VALID_BUNDLE)) + "\n\n"
    assert out.out == expected


def test_cli_one_bad_one_good(tmp_path, capsys):
    """One invalid bundle in a batch must not hide the others — each argument is
    independent."""
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad-bundle\n")
    exit_code = cli_main([str(bad), _VALID_BUNDLE])
    out = capsys.readouterr()
    assert exit_code != 0
    assert "fleet-monitor" in out.out
    assert "schema_version" in out.err
