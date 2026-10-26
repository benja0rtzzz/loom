"""Worked example agents validate against the real Bundle schema.

`tests/bundles/*.yaml` are real agent definitions we build alongside the schema — this
is how we test imports and each new schema addition. The Bundle schema review gate
closed with every entry green-lit as-is, so every tracked example now goes
through a single, full `Bundle.model_validate` — no more partial/entry-by-entry
scaffolding (this file's own prior instruction: "once the schema is complete, collapse
it to a single Bundle.model_validate(data)"). The two review-snapshot fixtures that
predated the gate closing (`bundle.finance.yaml`, `bundle.jenkins.yaml` — headed "NOT a
validated fixture", deliberately omitting required fields like `inference`) are retired
along with the partial-validation path they existed to support; every measure shape
they covered (ratio+of+default, avg, count+default, max) already appears in the FULL
fixtures below.
"""

import json
import shutil
import subprocess
import warnings
from pathlib import Path

import pytest

from loom.config import describe_agent, load_config
from loom.contracts import Bundle, UnusedMeasureWarning

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BUNDLES = Path(__file__).resolve().parent / "bundles"


def tracked_bundles(directory: Path = _BUNDLES) -> list[Path]:
    """The example bundles git tracks in `directory` — a draft bundle not yet
    tracked is not an example (kinds.toml refuses it a commit and the Stop
    hook a stray file). Without git, or outside a work tree (an sdist), nothing
    draft can be there, so the fallback is every `*.yaml` present."""
    git = shutil.which("git")
    if git is not None:
        proc = subprocess.run(
            [git, "ls-files", "-z", "--", "*.yaml"],
            cwd=directory, capture_output=True, text=True, check=False,
        )
        if proc.returncode == 0:
            return sorted(directory / name for name in proc.stdout.split("\0") if name)
    return sorted(directory.glob("*.yaml"))


EXAMPLES = tracked_bundles()


def test_examples_exist():
    assert EXAMPLES, "expected tests/bundles/*.yaml example agents"


def test_only_tracked_bundles_are_examples(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git unavailable")
    subprocess.run([git, "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "bundle.tracked.yaml").write_text("name: t\n")
    (tmp_path / "bundle.personal.yaml").write_text("name: p\n")
    subprocess.run([git, "add", "bundle.tracked.yaml"], cwd=tmp_path, check=True)
    assert tracked_bundles(tmp_path) == [tmp_path / "bundle.tracked.yaml"]


def test_tracked_bundles_glob_fallback(tmp_path, monkeypatch):
    (tmp_path / "bundle.a.yaml").write_text("name: a\n")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert tracked_bundles(tmp_path) == [tmp_path / "bundle.a.yaml"]


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_validates_real_bundle(path):
    data = load_config(path)
    with warnings.catch_warnings():
        # bundle.migration.yaml deliberately declares one unused measure to
        # exercise the advisory (warn, don't reject) path.
        warnings.simplefilter("ignore", UnusedMeasureWarning)
        bundle = Bundle.model_validate(data)
        # JSON round-trip (open-protocol / process-isolation requirement).
        assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


# The packaged handlers that write a file. Each is handed a Loom-made folder
# (`workspace: true`) and takes none from the model's params or the bundle (ADR 0008 §1).
_WORKSPACE_HANDLERS = {"loom.tools.files:write_text_file", "loom_example.actions:append_note"}
_FOLDER_PARAMS = {"directory", "note_dir", "folder", "path"}


def test_file_handler_workspace_no_folder():
    bound = []
    for path in EXAMPLES:
        for cap in load_config(path).get("capabilities", []):
            if cap.get("handler") not in _WORKSPACE_HANDLERS:
                continue
            bound.append((path.name, cap["method"]))
            where = f"{path.name}: {cap['method']}"
            assert cap.get("workspace") is True, f"{where} must declare `workspace: true`"
            properties = cap.get("params_schema", {}).get("properties", {})
            assert not _FOLDER_PARAMS & set(properties), f"{where} names a folder param"
    assert ("bundle.reference.yaml", "append_note") in bound  # the check is not vacuous


def test_example_field_typo_refused():
    # The finance example's catalog declares `amount`, so a one-letter typo
    # in the measure that sums it is refused at load, not summed as nulls.
    data = load_config(_BUNDLES / "bundle.finance.yaml")
    assert data["measures"]["total_spending"]["field"] == "fields.amount"
    data["measures"]["total_spending"]["field"] = "fields.amout"
    with pytest.raises(ValueError, match="measure 'total_spending' field 'fields.amout'"):
        Bundle.model_validate(data)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_every_example_adapter_builds(path, monkeypatch, tmp_path):
    # An example declares only what runs, so every adapter it names
    # has a constructor today and `python -m loom.core` builds each one
    # (a pushed-to adapter has none: it is never fetched, its records are handed in).
    from loom.config import load_bundle
    from loom.contracts.adapter import TriggerMode
    from loom.core.__main__ import _build_adapters

    monkeypatch.chdir(tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UnusedMeasureWarning)
        bundle = load_bundle(str(path))
    assert bundle.adapters, f"{path.name} declares no adapter"
    built = _build_adapters(bundle)
    assert [a.config.name for a in built] == [a.name for a in bundle.adapters if a.trigger.mode is not TriggerMode.push]


def test_load_config_accepts_json_and_yaml(tmp_path):
    data = load_config(EXAMPLES[0])
    as_json = tmp_path / "bundle.json"
    as_json.write_text(json.dumps(data))
    assert load_config(as_json) == data  # same mapping from either format


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_describe_agent_renders(path):
    data = load_config(path)
    out = describe_agent(data)
    assert data["name"] in out
    # Every objective label and its CEL condition must actually appear — the CEL
    # is the single source of truth for thresholds, so the outline shows it verbatim.
    for label, obj in data["goal"]["objectives"].items():
        condition = obj if isinstance(obj, str) else obj["condition"]
        assert label in out and condition in out
    for measure_name in data["measures"]:
        assert measure_name in out
    print("\n" + out)  # visible under `pytest -s`
