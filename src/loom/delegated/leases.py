"""Leases: the row Loom issues for one delegated run, in the store's own `delegated_leases` table
(`storage/sqlite_backend.py`, `_DELEGATED_LEASES_DDL`). A lease names the capability it binds, expires at
`expires_at`, and carries an `epoch`: a revoke bumps it and sets `revoked`, so a policy IR stamped with an
older epoch is refused (the policy verdict, ADR 0016). Each write is one `BEGIN IMMEDIATE`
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
from typing import Literal

from ..errors import LoomError
from ..util.time import from_utc_iso, now_utc, to_utc_iso

__all__ = ["IssuedLease", "Lease", "LeaseStore", "UnknownLease", "lease_state"]

# The store-wide change counter a lease write stamps on its row (`change_seq`, ADR 0016): one more than the
# largest already stamped. Writes are `BEGIN IMMEDIATE`, so two writes never read the same maximum.
_NEXT_CHANGE = "(SELECT COALESCE(MAX(change_seq), 0) + 1 FROM delegated_leases)"


def _lease_of(row: sqlite3.Row) -> Lease:
    return Lease(
        id=row["id"],
        capability=row["capability"],
        epoch=row["epoch"],
        expires_at=from_utc_iso(row["expires_at"]),
        revoked=bool(row["revoked"]),
    )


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


def _read_only(path: Path) -> sqlite3.Connection:
    """A connection that never creates the file: the stream tails leases before any store exists, and a
    missing file raises `sqlite3.OperationalError`, which its callers read as no lease yet."""
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=10)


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
                "INSERT INTO delegated_leases (id, capability, epoch, issued_at, expires_at, revoked, change_seq) "
                f"VALUES (?, ?, 1, ?, ?, 0, {_NEXT_CHANGE})",
                (lease_id, capability, to_utc_iso(issued), to_utc_iso(expires)),
            )
        return IssuedLease(id=lease_id, epoch=1, expires_at=expires)

    def revoke(self, lease_id: str) -> None:
        """Take a lease back: its epoch goes up by one and it is marked revoked, in one transaction."""
        with _write_transaction(self._path) as conn:
            cursor = conn.execute(
                f"UPDATE delegated_leases SET epoch = epoch + 1, revoked = 1, change_seq = {_NEXT_CHANGE} "
                "WHERE id = ?",
                (lease_id,),
            )
            if cursor.rowcount == 0:
                raise UnknownLease(f"no such lease: {lease_id!r}")

    def renew(self, lease_id: str, ttl: timedelta) -> Lease | None:
        """Give a lease that is not revoked a new expiry, `ttl` from now, and its epoch one more, in one transaction: a
        policy IR stamped with the older epoch is refused from here on (ADR 0016 rule 3). None when it is revoked or no
        row carries the id."""
        if ttl <= timedelta(0):
            raise ValueError(f"a lease's ttl must be positive, got {ttl!r}")
        with _write_transaction(self._path) as conn:
            cursor = conn.execute(
                f"UPDATE delegated_leases SET epoch = epoch + 1, expires_at = ?, change_seq = {_NEXT_CHANGE} "
                "WHERE id = ? AND revoked = 0",
                (to_utc_iso(now_utc() + ttl), lease_id),
            )
            renewed = cursor.rowcount == 1
        return self.read(lease_id) if renewed else None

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
        return _lease_of(row)

    def latest_change(self) -> int:
        """The store-wide change counter now: the largest `change_seq` any lease write has set (0 when none has)."""
        with closing(_read_only(self._path)) as conn:
            (latest,) = conn.execute("SELECT COALESCE(MAX(change_seq), 0) FROM delegated_leases").fetchone()
        return int(latest)

    def changes_after(self, cursor: int, *, limit: int) -> list[tuple[int, Lease]]:
        """Up to `limit` lease rows whose last write came after `cursor`, oldest write first, each with the
        `change_seq` of its newest write: the tail `WS /stream` reads by. A lease is one row, so writes that land
        between two reads show once, at the state the row holds then."""
        with closing(_read_only(self._path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, capability, epoch, expires_at, revoked, change_seq FROM delegated_leases "
                "WHERE change_seq > ? ORDER BY change_seq LIMIT ?",
                (cursor, limit),
            ).fetchall()
        return [(row["change_seq"], _lease_of(row)) for row in rows]


def lease_state(lease: Lease | None, now: datetime) -> Literal["live", "revoked", "expired", "unknown"]:
    """What a stored lease allows at `now`: `revoked` once its flag is set, `expired` from `expires_at` on,
    `live` before it; `unknown` when there is no row to read (no lease store, or no such lease)."""
    if lease is None:
        return "unknown"
    if lease.revoked:
        return "revoked"
    if now >= lease.expires_at:
        return "expired"
    return "live"
