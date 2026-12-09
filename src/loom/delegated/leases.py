"""Leases: the row Loom issues for one delegated run, in the store's own `delegated_leases` table
(`storage/sqlite_backend.py`, `_DELEGATED_LEASES_DDL`). A lease names the capability it binds, expires at
`expires_at`, and carries an `epoch`: a revoke bumps it and sets `revoked`, so a policy IR stamped with an
older epoch is refused (the policy verdict, goal #17). Each write is one `BEGIN IMMEDIATE`
transaction on a connection of its own, so a row is never half-written and no lease lives in module state.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..errors import LoomError
from ..util.time import from_utc_iso, now_utc, to_utc_iso

__all__ = ["IssuedLease", "Lease", "LeaseStore", "UnknownLease"]


class UnknownLease(LoomError):
    """No lease row carries this id."""


@dataclass(frozen=True)
class IssuedLease:
    """What `LeaseStore.issue_lease` hands back: the id to stamp into a policy IR, and its first epoch."""

    id: str
    epoch: int
    expires_at: datetime


@dataclass(frozen=True)
class Lease:
    """One stored lease, as `GET /delegated/leases/{lease_id}` reads it."""

    id: str
    capability: str
    epoch: int
    expires_at: datetime
    revoked: bool


@contextmanager
def _write_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """One connection, one write transaction: `BEGIN IMMEDIATE` takes the write lock up front, so a
    concurrent writer waits rather than racing a read-then-write, and any error rolls the whole thing back."""
    with closing(sqlite3.connect(str(path), timeout=10, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


class LeaseStore:
    """The leases of one bundle's store file. Built from the path, not a connection: each call opens and
    closes its own connection, so a store shared with the API's threads is never used across them."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def issue_lease(self, capability: str, ttl: timedelta, now: datetime | None = None) -> IssuedLease:
        """Issue a lease binding `capability` for `ttl` from `now` (UTC now when omitted), at epoch 1."""
        if not capability:
            raise ValueError("a lease names the capability it binds")
        if ttl <= timedelta(0):
            raise ValueError(f"a lease's ttl must be positive, got {ttl!r}")
        issued = now if now is not None else now_utc()
        expires = issued + ttl
        lease_id = str(uuid.uuid4())
        with _write_transaction(self._path) as conn:
            conn.execute(
                "INSERT INTO delegated_leases (id, capability, epoch, issued_at, expires_at, revoked) "
                "VALUES (?, ?, 1, ?, ?, 0)",
                (lease_id, capability, to_utc_iso(issued), to_utc_iso(expires)),
            )
        return IssuedLease(id=lease_id, epoch=1, expires_at=expires)

    def revoke(self, lease_id: str) -> None:
        """Take a lease back: its epoch goes up by one and it is marked revoked, in one transaction."""
        with _write_transaction(self._path) as conn:
            cursor = conn.execute(
                "UPDATE delegated_leases SET epoch = epoch + 1, revoked = 1 WHERE id = ?", (lease_id,)
            )
            if cursor.rowcount == 0:
                raise UnknownLease(f"no such lease: {lease_id!r}")

    def read(self, lease_id: str) -> Lease | None:
        """The stored lease, or `None` when no row carries this id."""
        with closing(sqlite3.connect(str(self._path), timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, capability, epoch, expires_at, revoked FROM delegated_leases WHERE id = ?",
                (lease_id,),
            ).fetchone()
        if row is None:
            return None
        return Lease(
            id=row["id"],
            capability=row["capability"],
            epoch=row["epoch"],
            expires_at=from_utc_iso(row["expires_at"]),
            revoked=bool(row["revoked"]),
        )
