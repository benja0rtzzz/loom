"""Workspaces — where a ``workspace: true`` capability's handler may write (ADR 0008 §1).

``workspace_dir`` is the one resolver: ``<the store's data folder>/workspaces/
<bundle name>/<method>/``, under the folder the bundle's own SQLite file lives
in (Loom's own space, a tenant that touches only what it made). The bundle name
keeps two bundles sharing a data folder from sharing a workspace. The cycle
process and the API process (a release runs the handler there) both ask it, so
they get the same folder. It only resolves: ``Executor`` creates the folder
right before the handler runs, so the API can ask before its store exists.

See ``Capability.workspace`` (``contracts/bundle.py``) and
``safety/executor.py`` (delivery as the ``workspace=`` keyword).
"""

from __future__ import annotations

from pathlib import Path

from ..contracts.bundle import Bundle
from .sqlite_backend import _resolve_db_path

__all__ = ["WORKSPACES_DIRNAME", "workspace_dir"]

WORKSPACES_DIRNAME = "workspaces"


def workspace_dir(bundle: Bundle, method: str, base_dir: str | Path | None = None) -> Path:
    """``method``'s workspace folder for ``bundle``'s store; creates nothing. Both
    names are path segments: ``Bundle`` refuses a name that is not a plain one, and
    ``Capability`` a ``workspace: true`` method that is not. ``base_dir`` is the
    store's own (tests only, as for ``SqliteStorageBackend``)."""
    store_folder = _resolve_db_path(bundle, base_dir, create=False).parent
    return store_folder / WORKSPACES_DIRNAME / bundle.name / method
