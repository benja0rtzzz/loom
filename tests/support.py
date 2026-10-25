"""Test support shared by the suite: helpers that three or more test files need.

`make_bundle` is the smallest valid Bundle a test starts from; a file passes its
own name and whatever fields it varies, never a copy of the boilerplate. `wire`
builds the store, registry and executor the way `python -m loom.core` does;
`transfer_cap`, `echo_handler` and `park` leave a proposal parked for a human.
The fixtures take the importing file's own `bundle` fixture; a file imports
them by name. Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import shutil
import sys
import warnings
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    BehaviorSpec,
    Bundle,
    Capability,
    Envelope,
    InferenceConfig,
    Locality,
    ObjectiveSpec,
    RiskTier,
    StructuredOutputMode,
    UnusedMeasureWarning,
)
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import (
    ObjectiveLifecycle, ObjectiveStatus, SqliteStorageBackend, StatusRecord, workspace_dir,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

# What a calling git hook exports to point git at its own repository.
GIT_REPO_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
)


# The one config every git of the suite reads (the host's never): no automatic maintenance (a second git after
# every commit and fetch, in repositories of three commits) and a template without git's sample hooks (a dozen
# files in every copied repository). `info/exclude` stays: tests write to it.
_SUITE_GIT_CONFIG = "[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n[init]\n\ttemplateDir = {template}\n"


def _config_value(text: str) -> str:
    """`text` as one git config value: quoted, since an unquoted `#` or `;` starts a comment and drops the rest."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{escaped}"'


def suite_git_config(root: Path) -> Path:
    """The suite's git config file, and the template it names, both made under the existing directory `root`."""
    template = root / "git-template"
    (template / "info").mkdir(parents=True)
    (template / "info" / "exclude").write_text("# git ls-files --others --exclude-from=.git/info/exclude\n")
    config = root / "gitconfig"
    config.write_text(_SUITE_GIT_CONFIG.format(template=_config_value(str(template))))
    return config


def _clonefile():
    """macOS's `clonefile(2)`, or None where the host has none (another system, a libc without it)."""
    if sys.platform != "darwin":
        return None
    try:
        call = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True).clonefile
    except (OSError, AttributeError):
        return None
    call.argtypes, call.restype = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
    return call


_CLONEFILE = _clonefile()


def copy_tree(src: Path, dst: Path) -> None:
    """`shutil.copytree(src, dst, symlinks=True)`, by copy-on-write clone where the volume has one: a template
    repository copied for every test is one system call, where copytree makes eight a file (each dearer in a sandbox)."""
    if _CLONEFILE is None or _CLONEFILE(os.fsencode(src), os.fsencode(dst), 0) != 0:
        shutil.copytree(src, dst, symlinks=True)


def make_bundle(
    name: str,
    /,
    *,
    objectives: dict[str, str] | None = None,
    directive: str = "a test bundle",
    **fields,
) -> Bundle:
    """A local-inference bundle with one objective; `fields` add or replace any
    Bundle field, `name` included. An unreferenced measure is expected here, so
    its advisory is silenced."""
    kwargs = dict(
        name=name,
        schema_version="v1",
        goal=ObjectiveSpec(objectives=objectives or {"noop": "1 == 1"}),
        behavior=BehaviorSpec(directive=directive),
        inference=InferenceConfig(
            provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
    )
    kwargs.update(fields)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UnusedMeasureWarning)
        return Bundle(**kwargs)


def envelope(id: str, *, ts: datetime | None = None, type: str = "obs", fields=None) -> Envelope:
    ts = ts or T0
    return Envelope(id=id, source="src", type=type, timestamp=ts, ingested_at=ts, fields=fields or {})


def status(
    objective: str, status: ObjectiveStatus, *,
    lifecycle: ObjectiveLifecycle = ObjectiveLifecycle.active, ts: datetime = T0,
) -> StatusRecord:
    return StatusRecord(objective=objective, status=status, lifecycle=lifecycle, evaluated_at=ts)


def wire(base_dir, bundle: Bundle, *, shared: bool = False):
    """(storage, registry, executor) over a store in `base_dir`, wired as
    `core/__main__.py` wires them: the bundle's audit config, and a workspace
    resolver under the same folder."""
    storage = SqliteStorageBackend(bundle, base_dir=base_dir, shared_across_threads=shared)
    registry = Registry(bundle)
    executor = Executor(
        registry, storage, audit=bundle.audit,
        workspace_for=partial(workspace_dir, bundle, base_dir=base_dir),
    )
    return storage, registry, executor


def echo_handler(**kwargs):
    return {"echo": kwargs}


def transfer_cap(**fields) -> Capability:
    """A human-approved `transfer` of one `amount`, handled by `echo_handler`."""
    return Capability(**{
        "method": "transfer",
        "risk": RiskTier.dangerous,
        "approval": ApprovalMode.human,
        "params_schema": {
            "type": "object",
            "properties": {"amount": {"type": "number"}},
            "required": ["amount"],
            "additionalProperties": False,
        },
        "handler": "tests.support:echo_handler",
        **fields,
    })


async def park(
    executor: Executor, proposal_id: str, *, amount: float = 100, reason=None, cycle_id=None
) -> None:
    """Drive one `transfer` through `Executor.run()` to the human-parked state,
    the real path that produces what a release acts on (never hand-built).
    `cycle_id` stands for "a real cycle proposed this"."""
    proposal = ActionProposal(method="transfer", params={"amount": amount}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.human, reason=reason)
    result = await executor.run(proposal, proposal_id, decision, cycle_id=cycle_id)
    assert result.checkpoint_stage.value == "validated"
    assert result.outcome == "pending"


def mlx_lm_importable() -> bool:
    try:
        import mlx_lm  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.fixture
def storage(bundle, tmp_path):
    """A store an API thread can share with the test's own thread."""
    backend = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    yield backend
    backend.close()


@pytest.fixture
def read_only_storage(bundle, tmp_path):
    """A normal-mode writer, plus the folder a test reopens `mode=ro` (the read
    path the API serves from)."""
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    yield writer, tmp_path
    writer.close()


@pytest.fixture
def client(bundle, storage):
    """The app `python -m loom.api` serves, over the shared store."""
    with TestClient(create_app(bundle, storage), base_url="http://127.0.0.1") as c:
        yield c


@pytest.fixture
def reader_client(bundle, read_only_storage):
    """A factory: each call opens a `mode=ro` reader on the writer's folder and
    returns a client of the app over it, the reader as its `.reader`. Every
    reader closes at teardown."""
    _writer, folder = read_only_storage
    readers = []

    def make() -> TestClient:
        reader = SqliteStorageBackend(
            bundle, base_dir=folder, read_only=True, shared_across_threads=True
        )
        readers.append(reader)
        client = TestClient(create_app(bundle, reader), base_url="http://127.0.0.1")
        client.reader = reader
        return client

    yield make
    for reader in readers:
        reader.close()
