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
from loom.api.tokens import TokenCheck, issue, namespace_for
from loom.secrets import DEFAULT_SECRETS_DIR, FileSecretBackend, SecretResolutionError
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


SIGNIN_CALLER = "tester"


class MemorySecrets:
    """A secret store in memory, with the surface `TokenCheck` reads and `issue` writes (the
    `FileSecretBackend` methods), so a test's app needs no folder."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def resolve(self, ref: str) -> str:
        try:
            return self._values[ref]
        except KeyError:
            raise SecretResolutionError(f"no secret stored at {ref!r}") from None

    def put(self, ref: str, value: str) -> None:
        self._values[ref] = value

    def names(self, namespace: str) -> list[str]:
        prefix = f"vault://{namespace}/"
        return sorted(ref.removeprefix(prefix) for ref in self._values if ref.startswith(prefix))

    def remove(self, ref: str) -> bool:
        return self._values.pop(ref, None) is not None


def signin(bundle: Bundle, backend: MemorySecrets | None = None) -> tuple[TokenCheck, dict[str, str]]:
    """A token check over a fresh in-memory store (or `backend`, the store the app's supervisor writes its
    children's tokens to), with one service caller `SIGNIN_CALLER` issued, and the headers that send its token."""
    backend = MemorySecrets() if backend is None else backend
    namespace = namespace_for(bundle.name)
    token = issue(backend, namespace, SIGNIN_CALLER)
    return TokenCheck(backend, namespace), {"Authorization": f"Bearer {token}"}


def issue_on_disk(bundle: Bundle, root) -> dict[str, str]:
    """Issue `SIGNIN_CALLER`'s token into the secret store `python -m loom.api` reads from the working
    folder `root` (the caller changes into it), and return the headers that send it."""
    store = FileSecretBackend(Path(root) / DEFAULT_SECRETS_DIR)
    token = issue(store, namespace_for(bundle.name), SIGNIN_CALLER)
    return {"Authorization": f"Bearer {token}"}


def signed_app(bundle: Bundle, storage, **kwargs):
    """`create_app` signed in as `SIGNIN_CALLER`: the app keeps the headers that send its token in
    `app.state.test_headers`, which `SignedInClient` sends on every call, and the store its callers are
    checked in as `app.state.test_secrets`, the one a supervisor of its children is given (`Supervision.secrets`)."""
    backend = MemorySecrets()
    check, headers = signin(bundle, backend)
    app = create_app(bundle, storage, signin=check, **kwargs)
    app.state.test_headers = headers
    app.state.test_secrets = backend
    return app


class SignedInClient(TestClient):
    """A `TestClient` that signs in as the app it was built on: its HTTP calls send the token
    (`api/tokens.py`), and so does each WebSocket, offered as the viewer does
    (`clients/viewer/app.js`): subprotocols ``["loom.bearer", <token>]``."""

    def __init__(self, app, *args, **kwargs):
        headers = {**(getattr(app.state, "test_headers", None) or {}), **kwargs.pop("headers", {})}
        super().__init__(app, *args, headers=headers, **kwargs)

    def websocket_connect(self, url, subprotocols=None, **kwargs):
        authorization = self.headers.get("Authorization")
        if subprotocols is None and authorization is not None:
            subprotocols = ["loom.bearer", authorization.removeprefix("Bearer ")]
        return super().websocket_connect(url, subprotocols=subprotocols, **kwargs)


@pytest.fixture
def client(bundle, storage):
    """The app `python -m loom.api` serves, over the shared store, signed in as `SIGNIN_CALLER`."""
    with SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1") as c:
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
        client = SignedInClient(signed_app(bundle, reader), base_url="http://127.0.0.1")
        client.reader = reader
        return client

    yield make
    for reader in readers:
        reader.close()
