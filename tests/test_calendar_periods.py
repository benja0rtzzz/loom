"""Calendar-aligned measure windows (ADR 0004 §9): `MeasureSpec.period` is the
current day / ISO week / month in the bundle's `timezone`, and `timezone: host`
makes the host pass the zone to `run_cycle` every cycle.

Layers, each with the tests that fail when its rule is removed: the schema
(`contracts/bundle.py`: exclusivity, the required zone, the closed vocabulary),
the engine's period bounds (`safety/measures.py::_period_start`, read off `now`'s
own zone), the store anchoring a bundle-named zone for every caller
(`storage/sqlite_backend.py`), `run_cycle`'s host-zone refusals
(`core/loop.py`, through `safety/zone.py::validate_host_timezone`), the CLI loader's
refusal of `host`, and retention (a period is a bounded measure: `MeasureSpec.reach`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from loom.config import load_bundle
from loom.config.loader import describe_agent
from loom.contracts import (
    Aggregation,
    Bundle,
    Envelope,
    MeasureSpec,
    ObjectiveSpec,
    OnConflict,
    Period,
    RetentionSpec,
    StorageConfig,
)
from loom.contracts.action import Principal, PrincipalKind
from loom.core.loop import run_cycle
from loom.errors import BundleInvalid
from loom.safety import MeasureComputationError
from loom.safety.executor import Executor
from loom.safety.measures import _period_start
from loom.safety.registry import Registry
from loom.safety.zone import validate_host_timezone
from loom.storage import ObjectiveStatus, SqliteStorageBackend
from loom.storage.rollup import describe_rollup

from .support import make_bundle, signed_app, SignedInClient
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

UTC = timezone.utc
MX = "America/Mexico_City"  # UTC-6 year-round since 2022: a fixed-offset zone for plain boundaries
NY = "America/New_York"  # DST: 2026-03-08 (spring forward), 2026-11-01 (fall back)
_ACTOR = Principal(id="calendar-test", kind=PrincipalKind.schedule)


def _bundle(measures: dict[str, MeasureSpec], **overrides) -> Bundle:
    return make_bundle("calendar-test", measures=measures, **overrides)


def _spent(period: Period, **kw) -> dict[str, MeasureSpec]:
    spec = MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", period=period, **kw)
    return {"spent": spec}


def _row(id: str, ts: datetime, amount: float = 1.0, **fields) -> Envelope:
    return Envelope(
        id=id, source="bank", type="txn", timestamp=ts, ingested_at=ts,
        fields={"amount": amount, **fields},
    )


def _store(tmp_path, measures, zone: str | None, rows: list[Envelope]) -> SqliteStorageBackend:
    b = SqliteStorageBackend(_bundle(measures, timezone=zone), base_dir=tmp_path)
    for r in rows:
        b.write_envelope(r, OnConflict.update)
    return b


def _utc(y, mo, d, h=0, mi=0, s=0, us=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, us, tzinfo=UTC)


def _local(zone: str, y, mo, d, h=0, mi=0, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo(zone))


# --- schema: E1 the period, E2 the zone ------------------------------------------------


def test_period_window_exclusive():
    # `1d` (the last 24 hours) and `day` (since local midnight) never share a spelling.
    with pytest.raises(ValidationError, match="mutually exclusive"):
        MeasureSpec(aggregation=Aggregation.count, window="1d", period=Period.day)


def test_period_is_a_closed_vocabulary():
    for good in ("day", "week", "month"):
        assert MeasureSpec(aggregation=Aggregation.count, period=good).period is Period(good)
    with pytest.raises(ValidationError):
        MeasureSpec(aggregation=Aggregation.count, period="fortnight")


def test_offset_with_period_refused():
    # E4: "previous month" comparisons are not built; the reason says so, rather
    # than the generic "offset requires window" (which would be a wrong fix).
    with pytest.raises(ValidationError, match="'offset' is not valid with 'period'"):
        MeasureSpec(aggregation=Aggregation.count, period=Period.month, offset="1d")


def test_period_needs_timezone():
    with pytest.raises(ValidationError, match="declares no `timezone`"):
        _bundle(_spent(Period.day))  # no timezone at all
    _bundle(_spent(Period.day), timezone=MX)  # the neighbour that declares one loads
    _bundle(_spent(Period.day), timezone="host")  # so does the host-supplied spelling


@pytest.mark.parametrize("zone", ["Not/AZone", "", "America", "/etc/localtime", "HOST"])
def test_unknown_blank_timezone_refused(zone):
    with pytest.raises(ValidationError, match="not a zone in the IANA tz database"):
        _bundle({}, timezone=zone)


def test_timezone_without_period_loads():
    # A zone is the bundle's own setting, not a period's: declaring one before any measure
    # reads it is allowed (and `host` still has the host pass it every cycle).
    _bundle({}, timezone=MX)
    _bundle({}, timezone="host")


# --- engine: the period start, in the zone, at the boundary (E1, E5) ------------------


def test_today_since_zone_midnight(tmp_path):
    # DoD: a record just before local midnight and one just after land in different
    # days. Mexico City midnight of 2026-07-15 is 06:00Z.
    just_before = _utc(2026, 7, 15, 5, 59, 59)  # 23:59:59 on the 14th, local
    at_midnight = _utc(2026, 7, 15, 6, 0, 0)
    just_after = _utc(2026, 7, 15, 6, 0, 1)
    later_than_now = _utc(2026, 7, 15, 22, 0)
    b = _store(tmp_path, _spent(Period.day), MX, [
        _row("before", just_before, 1),
        _row("midnight", at_midnight, 10),
        _row("after", just_after, 100),
        _row("future", later_than_now, 1000),  # past `now`: not in a period that ends at now
    ])
    now = _utc(2026, 7, 15, 21, 0)  # 15:00 local on the 15th
    assert b.compute_measures(_spent(Period.day), now=now)["spent"] == 110  # midnight is inclusive

    # The same two records, a day apart in the zone: at 23:59:59 on the 14th only
    # `before` has happened, and it is the 14th's, not the 15th's.
    assert b.compute_measures(_spent(Period.day), now=just_before)["spent"] == 1
    b.close()


def test_a_week_runs_monday_to_sunday(tmp_path):
    # 2026-07-13 is a Monday. Mexico City Monday 00:00 is 06:00Z.
    sunday_night = _utc(2026, 7, 13, 5, 59, 59)  # Sunday 23:59:59 local, the week before
    monday_start = _utc(2026, 7, 13, 6, 0, 0)
    measures = _spent(Period.week, default=0)
    b = _store(tmp_path, measures, MX, [
        _row("sun", sunday_night, 1),
        _row("mon", monday_start, 10),
        _row("fri", _utc(2026, 7, 17, 12), 100),
    ])
    sunday_evening = _local(MX, 2026, 7, 19, 23, 59)  # last minute of the same ISO week
    assert b.compute_measures(measures, now=sunday_evening)["spent"] == 110
    next_monday = _local(MX, 2026, 7, 20, 0, 0)  # the week resets at the boundary instant
    assert b.compute_measures(measures, now=next_monday)["spent"] == 0
    b.close()


def test_week_spans_new_year():
    # Thursday 2026-01-01: its ISO week began Monday 2025-12-29 (local midnight).
    start = _period_start(Period.week, _local(MX, 2026, 1, 1, 12, 0))
    assert start == _utc(2025, 12, 29, 6, 0, 0)


@pytest.mark.parametrize(
    "zone, now, month_start_utc, just_before_utc",
    [
        # Spring forward inside March: the month began at EST (-5), `now` is EDT (-4).
        (NY, _local(NY, 2026, 3, 31, 12), _utc(2026, 3, 1, 5, 0), _utc(2026, 3, 1, 4, 59, 59)),
        # Fall back inside November: the month began at EDT (-4), `now` is EST (-5).
        (NY, _local(NY, 2026, 11, 20, 12), _utc(2026, 11, 1, 4, 0), _utc(2026, 11, 1, 3, 59, 59)),
    ],
)
def test_month_resets_across_dst(
    tmp_path, zone, now, month_start_utc, just_before_utc
):
    # DoD: "this month" resets on the 1st in the zone, including across a DST change.
    # The boundary is the zone's offset AT the boundary; reading it off `now`'s
    # offset moves it an hour and counts the last hour of the previous month.
    b = _store(tmp_path, _spent(Period.month), zone, [
        _row("prev-month", just_before_utc, 1),
        _row("first", month_start_utc, 10),
        _row("mid", month_start_utc + timedelta(days=14), 100),
    ])
    assert b.compute_measures(_spent(Period.month), now=now.astimezone(UTC))["spent"] == 110
    b.close()


def test_month_reset_first_instant(tmp_path):
    measures = _spent(Period.month, default=0)
    b = _store(tmp_path, measures, MX, [
        _row("last-day", _utc(2026, 7, 31, 20), 5),  # 14:00 local on July 31
    ])
    assert b.compute_measures(measures, now=_local(MX, 2026, 7, 31, 23, 59))["spent"] == 5
    august = _local(MX, 2026, 8, 1, 0, 0)  # the calendar resets it, not a length of days
    assert b.compute_measures(measures, now=august)["spent"] == 0
    b.close()


def test_day_midnight_skipped():
    # Brazil's clocks jumped 00:00 -> 01:00 on 2018-11-04: that midnight does not
    # exist, so the day's first real instant is the jump (03:00Z), not an hour earlier.
    z = ZoneInfo("America/Sao_Paulo")
    assert _utc(2018, 11, 4, 2, 59, 59).astimezone(z).hour == 23  # pin the tz data: the
    assert _utc(2018, 11, 4, 3, 0, 0).astimezone(z).hour == 1  # clock really skips midnight
    start = _period_start(Period.day, datetime(2018, 11, 4, 12, tzinfo=z))
    assert start == _utc(2018, 11, 4, 3, 0, 0)


def test_day_midnight_twice():
    # Cuba's clocks fell 01:00 -> 00:00 on 2024-11-03: 00:30 happens at 04:30Z and
    # again at 05:30Z; the day began at the first midnight (04:00Z), so both are in it.
    z = ZoneInfo("America/Havana")
    assert _utc(2024, 11, 3, 4, 30).astimezone(z).time() == _utc(2024, 11, 3, 5, 30).astimezone(z).time()
    start = _period_start(Period.day, datetime(2024, 11, 3, 12, tzinfo=z))
    assert start == _utc(2024, 11, 3, 4, 0, 0)


def test_period_start_needs_named_zone():
    # No silent UTC: a UTC instant (or a bare offset) is not a zone to read a day in.
    for now in (_utc(2026, 7, 15, 12), datetime(2026, 7, 15, 12, tzinfo=timezone(timedelta(hours=-6)))):
        with pytest.raises(MeasureComputationError, match="needs `now` in a named zone"):
            _period_start(Period.day, now)
    _period_start(Period.day, datetime(2026, 7, 15, 12, tzinfo=ZoneInfo("UTC")))  # a named UTC is fine


def test_host_zone_refuses_unanchored_now(tmp_path):
    # `timezone: host` leaves the zone to the caller; the store does not guess one.
    b = _store(tmp_path, _spent(Period.day), "host", [_row("r", _utc(2026, 7, 15, 12))])
    with pytest.raises(MeasureComputationError, match="named zone"):
        b.compute_measures(_spent(Period.day), now=_utc(2026, 7, 15, 13))
    anchored = _local(MX, 2026, 7, 15, 12)
    assert b.compute_measures(_spent(Period.day), now=anchored)["spent"] == 1
    b.close()


def test_bundle_zone_anchors_all_callers(tmp_path):
    # `release.approve` and the API's `/reports` hand the store a UTC `now`; the
    # bundle's own zone still decides the day, whatever zone `now` arrived in.
    rows = [_row("a", _utc(2026, 7, 15, 5, 59, 59), 1), _row("b", _utc(2026, 7, 15, 6, 0, 0), 10)]
    b = _store(tmp_path, _spent(Period.day), MX, rows)
    utc_now = _utc(2026, 7, 15, 21, 0)
    assert b.compute_measures(_spent(Period.day), now=utc_now)["spent"] == 10
    other_zone_now = utc_now.astimezone(ZoneInfo("Pacific/Auckland"))  # would start the day at 12:00Z
    assert b.compute_measures(_spent(Period.day), now=other_zone_now)["spent"] == 10
    # `now=None` (a real clock) is anchored too: it neither raises nor reads a UTC day.
    assert b.compute_measures(_spent(Period.day, default=0))["spent"] == 0  # no 2026-07 row is today's
    b.close()


def test_rolling_window_is_elapsed(tmp_path):
    # `window: 24h` is a Duration, anchor-free. A zoned `now` is the same instant, but
    # wall-clock timedelta arithmetic across the 2026-03-08 spring-forward would make
    # "24h" 23 elapsed hours (the window's start slides an hour later).
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, window="24h", default=0)}
    b = _store(tmp_path, measures, "host", [
        _row("edge", _utc(2026, 3, 7, 16, 0, 0)),  # exactly 24 elapsed hours before `now`
        _row("out", _utc(2026, 3, 7, 15, 59, 59)),
    ])
    now = _local(NY, 2026, 3, 8, 12, 0)  # 16:00Z, after the clocks changed
    assert b.compute_measures(measures, now=now)["n"] == 1
    b.close()


@pytest.mark.parametrize(
    "spec, expected",
    [
        # Every execution path takes the period's lower bound: the SQL fast path ...
        (dict(aggregation=Aggregation.sum, field="fields.amount"), 10),
        # ... the narrowed-scan + celpy path (a filter) ...
        (dict(aggregation=Aggregation.count, filter="fields.amount > 0"), 1),
        # ... a selection (earliest-in-the-period is today's first, not yesterday's) ...
        (dict(aggregation=Aggregation.earliest, field="fields.amount"), 10),
        # ... grouped, and a ratio whose denominator is every row in the period.
        (dict(aggregation=Aggregation.sum, field="fields.amount", group_by="type"), {"txn": 10}),
        (dict(aggregation=Aggregation.ratio, filter="fields.amount > 0"), 0.5),
    ],
)
def test_every_shape_reads_current_period(tmp_path, spec, expected):
    yesterday = _local(MX, 2026, 7, 14, 20, 0).astimezone(UTC)
    today_a = _local(MX, 2026, 7, 15, 8, 0).astimezone(UTC)
    today_b = _local(MX, 2026, 7, 15, 9, 0).astimezone(UTC)
    rows = [_row("y", yesterday, 5), _row("a", today_a, 10), _row("b", today_b, 0)]
    measures = {"m": MeasureSpec(period=Period.day, **spec)}
    b = _store(tmp_path, measures, MX, rows)
    value = b.compute_measures(measures, now=_local(MX, 2026, 7, 15, 12).astimezone(UTC))["m"]
    assert value == expected
    b.close()


def test_period_within_reach_dst_zones():
    # `MeasureSpec.reach` is the retention floor (what a sweep may never roll up). It
    # must cover the longest a period can run, DST included -- checked against the tz
    # database, not argued: the real length of every day/week/month of 2025-2027 in
    # zones that move their clocks (London's October is 31 days plus the hour the
    # clocks fall back), measured start to next start, which is the farthest a `now`
    # inside the period can be from its start.
    zones = [NY, "Australia/Lord_Howe", "America/Sao_Paulo", "Antarctica/Troll", "Europe/London"]
    for period in Period:
        reach = MeasureSpec(aggregation=Aggregation.count, period=period).reach()
        for name in zones:
            zone = ZoneInfo(name)
            starts = sorted({
                _period_start(period, datetime(2025, 1, 1, 12, tzinfo=zone) + timedelta(days=n))
                for n in range(0, 3 * 365)
            })
            longest = max(b - a for a, b in zip(starts, starts[1:]))
            assert longest <= reach, (period, name, longest)


# --- run_cycle: E3 the host supplies the zone ------------------------------------------


def _host_bundle(zone: str | None = "host", **overrides) -> Bundle:
    return _bundle(
        _spent(Period.day, default=0),
        goal=ObjectiveSpec(objectives={"within_budget": "m.spent <= 1000"}),
        timezone=zone,
        **overrides,
    )


def _plain_bundle() -> Bundle:
    return _bundle({}, timezone=MX)  # names its own zone: the host may not override it


def test_a_host_zone_missing_is_refused():
    bundle = _host_bundle()
    for missing in (None, ""):
        with pytest.raises(ValueError, match="no timezone was given"):
            validate_host_timezone(bundle, missing, caller="run_cycle")


def test_zone_without_host_refused():
    # The same rule as `provider: host` / `transport: host` (ADR 0012): no silent override.
    for bundle in (_plain_bundle(), _bundle({})):  # a named zone; no zone at all
        with pytest.raises(ValueError, match="never silently overrides a bundle's own zone"):
            validate_host_timezone(bundle, MX, caller="run_cycle")
    # nothing supplied, nothing refused
    assert validate_host_timezone(_plain_bundle(), None, caller="run_cycle") is None


def test_host_zone_not_in_tzdb_refused():
    for bad in ("Not/AZone", "America", "../etc/passwd"):
        with pytest.raises(ValueError, match="not a zone in the IANA tz database"):
            validate_host_timezone(_host_bundle(), bad, caller="run_cycle")
    assert validate_host_timezone(_host_bundle(), MX, caller="run_cycle") == ZoneInfo(MX)


@pytest.mark.parametrize("caller", ["run_cycle", "approve"])
def test_zone_wrong_case(caller):
    # `ZoneInfo("europe/paris")` resolves on macOS (a case-insensitive file system)
    # and not on Linux. The host's zone gets the loader's spelling check, so every OS
    # gives the same answer (ADR 0012), and the reason names the key to pass instead.
    with pytest.raises(ValueError) as exc:
        validate_host_timezone(_host_bundle(), "europe/paris", caller=caller)
    reason = str(exc.value)
    assert f"timezone 'europe/paris' passed to {caller} is spelled in the wrong case" in reason
    assert "'Europe/Paris'" in reason
    assert validate_host_timezone(_host_bundle(), "Europe/Paris", caller=caller) == ZoneInfo(
        "Europe/Paris"
    )
    # a path `ZoneInfo` resolves on macOS but that is no zone name is no host zone either
    with pytest.raises(ValueError, match="passed to .* is not a zone in the IANA tz database"):
        validate_host_timezone(_host_bundle(), "posixrules", caller=caller)


def test_no_tzdata_advice(no_tz_database):
    # The loader lets a host with no database through (preflight reports it), but the
    # host's zone must load to be used: a ValueError saying so, never a bare KeyError.
    with pytest.raises(ValueError, match=r"is not a zone in the IANA tz database.*`tzdata`"):
        validate_host_timezone(_host_bundle(), MX, caller="run_cycle")


def test_refusal_names_its_call():
    # `run_cycle` and `release.approve` share this one check; the reason points at
    # the `timezone=` of whichever the host actually called.
    for caller in ("run_cycle", "approve"):
        with pytest.raises(ValueError, match=f"timezone= to {caller} on every call"):
            validate_host_timezone(_host_bundle(), None, caller=caller)
        with pytest.raises(ValueError, match=f"passed to {caller}, but the bundle's timezone"):
            validate_host_timezone(_plain_bundle(), MX, caller=caller)
        with pytest.raises(ValueError, match=f"passed to {caller} is not a zone"):
            validate_host_timezone(_host_bundle(), "Not/AZone", caller=caller)


# A host-zone bundle with no zone supplied, or one macOS resolves and
# Linux does not, is refused BEFORE the cycle runs: a ValueError at the door, not the
# engine's later "needs a named zone", and no status/history row from a cycle that
# never started.
async def _run_cycle_refused(tmp_path, reason, **zone):
    bundle = _host_bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    with pytest.raises(ValueError, match=reason):
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, now=_utc(2026, 7, 15, 21), **zone,
        )
    assert storage.list_status() == []
    storage.close()


async def test_run_cycle_missing_host_zone(tmp_path):
    await _run_cycle_refused(tmp_path, r"no timezone was given.*timezone= to run_cycle")


async def test_run_cycle_wrong_case_zone(tmp_path):
    await _run_cycle_refused(
        tmp_path, r"passed to run_cycle is spelled in the wrong case.*'Europe/Paris'",
        timezone="europe/paris",
    )


async def test_run_cycle_refuses_unrequested_zone(tmp_path):
    bundle = _plain_bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    with pytest.raises(ValueError, match="never silently overrides"):
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, now=_utc(2026, 7, 15, 21), timezone=MX
        )
    storage.close()


@pytest.mark.parametrize("zone, expected", [(MX, 11), ("Pacific/Auckland", 10)])
async def test_run_cycle_reads_host_zone(tmp_path, zone, expected):
    # Two records at 10:00Z and 15:00Z, now = 21:00Z: today began at 06:00Z in Mexico
    # City (both count) and at 12:00Z in Auckland (it is already the 16th there).
    bundle = _host_bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_envelope(_row("early", _utc(2026, 7, 15, 10), 1), OnConflict.update)
    storage.write_envelope(_row("late", _utc(2026, 7, 15, 15), 10), OnConflict.update)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, now=_utc(2026, 7, 15, 21), timezone=zone
    )
    assert result.measures["spent"] == expected
    assert result.objective_status == {"within_budget": ObjectiveStatus.passed}
    storage.close()


async def test_run_cycle_bundle_zone_no_host(tmp_path):
    bundle = _host_bundle(zone="Pacific/Auckland")
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_envelope(_row("early", _utc(2026, 7, 15, 10), 1), OnConflict.update)
    storage.write_envelope(_row("late", _utc(2026, 7, 15, 15), 10), OnConflict.update)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    now = _utc(2026, 7, 15, 21)
    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=now)
    assert result.measures["spent"] == 10
    storage.close()


def test_api_reports_bundle_zone(tmp_path, monkeypatch):
    # `GET /reports` hands the store a UTC `now`, like `release.approve`: a bundle that
    # names its zone still reads its day there, instead of failing every report.
    from fastapi.testclient import TestClient

    from loom.api import create_app

    monkeypatch.setattr("loom.api.reports.now_utc", lambda: _utc(2026, 7, 15, 21))
    bundle = _host_bundle(zone=MX)
    backend = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    backend.write_envelope(_row("yesterday", _utc(2026, 7, 15, 5, 59, 59), 1), OnConflict.update)
    backend.write_envelope(_row("today", _utc(2026, 7, 15, 6, 0, 0), 10), OnConflict.update)
    try:
        report = SignedInClient(signed_app(bundle, backend), base_url="http://127.0.0.1").get("/reports")
        assert report.status_code == 200
        assert report.json()["spent"]["value"] == 10
    finally:
        backend.close()


# --- loader: `python -m loom.core` / `loom.api` have no host to supply a zone -------------

_HOST_ZONE_YAML = """
name: host-zone-cli-test
schema_version: v1
timezone: host
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: test
inference:
  provider: local
  model: m
  endpoint: http://127.0.0.1:8080/v1
  location: local
"""


def test_host_zone_refused_unless_allowed(tmp_path):
    path = tmp_path / "bundle.yaml"
    path.write_text(_HOST_ZONE_YAML)
    with pytest.raises(BundleInvalid, match="timezone 'host'"):
        load_bundle(path)
    assert load_bundle(path, allow_host=True).timezone == "host"
    path.write_text(_HOST_ZONE_YAML.replace("timezone: host", f"timezone: {MX}"))
    assert load_bundle(path).timezone == MX  # a named zone needs no host


def test_describe_shows_period_zone():
    text = describe_agent({
        "name": "a", "schema_version": "v1", "timezone": MX,
        "measures": {"spent_today": {"aggregation": "sum", "field": "fields.amount", "period": "day"}},
    })
    assert f"timezone: {MX}" in text
    assert "calendar day" in text and "all-time" not in text


# --- retention: a period is a bounded measure (ADR 0004) ----------------------------------


def test_period_measure_windowed_rollup():
    [mp] = describe_rollup(_spent(Period.month)).measures
    assert (mp.scope, mp.preserve) == ("windowed", "none")
    assert "period=month" in mp.reason


def test_raw_window_keeps_whole_period(tmp_path):
    # A sibling 1h window alone would derive a 1h retention and let a sweep roll up the
    # month's earlier days. The month's reach (31 days + a day of slack) wins.
    measures = {
        "recent": MeasureSpec(aggregation=Aggregation.count, window="1h"),
        **{"spent": _spent(Period.month)["spent"]},
    }
    b = SqliteStorageBackend(_bundle(measures, timezone=MX), base_dir=tmp_path)
    assert b._effective_raw_window() == timedelta(days=32)
    b.close()


def test_raw_window_below_reach_refused():
    storage = lambda w: StorageConfig(retention=RetentionSpec(raw_window=w))  # noqa: E731
    for too_short in ("7d", "31d"):  # 31d clears the month's length, not its slack
        reason = r"reach, a period's longest span plus a day \(32 days"
        with pytest.raises(ValidationError, match=reason):
            _bundle(_spent(Period.month), timezone=MX, storage=storage(too_short))
    _bundle(_spent(Period.month), timezone=MX, storage=storage("32d"))


def test_period_ignores_all_time_rollup(tmp_path):
    # Edit a bundle's `spent` from all-time to this-month: the state its compaction
    # folded must not leak into the month (a bounded measure never merges it).
    all_time = {"spent": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount")}
    now = _utc(2026, 7, 15, 21)
    rows = [_row("old", _utc(2026, 1, 5, 12), 1000), _row("new", _utc(2026, 7, 15, 12), 5)]
    b = _store(tmp_path, all_time, MX, rows)
    b.compact(all_time, cutoff=_utc(2026, 7, 1))
    assert b.compute_measures(all_time, now=now)["spent"] == 1005  # the state is real
    assert b.compute_measures(_spent(Period.month), now=now)["spent"] == 5
    b.close()


def test_definition_view_period_zone():
    from loom.core.definition import definition_view

    bundle = _bundle(
        {"today": MeasureSpec(aggregation="count", period="day")}, timezone="America/Mexico_City"
    )
    view = definition_view(bundle)
    assert view.measures["today"].period == "day" and view.measures["today"].window is None
    assert view.timezone == "America/Mexico_City"
