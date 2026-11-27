"""Fiber nodes of a CMTS: home-CMTS rule, background build, caching and back-off."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pymysql
import pytest

from pypnm.api.routes.signal_quality import service as service_module
from pypnm.api.routes.signal_quality.service import SignalQualityService, home_nodes

NOW = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
SNAPSHOT = (6, "20260619")


def test_home_nodes_lists_a_node_only_under_the_cmts_that_serves_most_of_it() -> None:
    distribution = {
        "UT-0091": {"ccap1": 260, "ccap2": 2},          # home: ccap1
        "AD00.315A": {"ccap1": 1, "ccap2": 79},         # a stray modem on ccap1: not listed there
        "TIE": {"ccap1": 5, "ccap2": 5},                # a tie is listed under both
        "SPREAD": {"ccap1": 4, "ccap2": 3, "ccap3": 3},
        "OTHER": {"ccap2": 9},                          # no modems here at all
    }
    here = home_nodes(distribution, "ccap1")
    assert [n["name"] for n in here] == ["SPREAD", "TIE", "UT-0091"]
    assert {"name": "UT-0091", "modems_here": 260, "modems_total": 262} in here
    assert [n["name"] for n in home_nodes(distribution, "ccap2")] == ["AD00.315A", "OTHER", "TIE"]
    assert home_nodes({}, "ccap1") == []


class FiberDb:
    """Stand-in for the few queries behind fiber_node_options()."""

    def __init__(self, known=("ccap1",), snapshot: Any = SNAPSHOT, state=None, details=None) -> None:
        self.known, self.snapshot, self.state, self.details = set(known), snapshot, state, details or []

    def query(self, sql: str, params=()):
        if "FROM modem_inventory_current WHERE cmts" in sql:
            return [{"x": 1}] if params[0] in self.known else []
        if "FROM topology_snapshots" in sql:
            if isinstance(self.snapshot, Exception):
                raise self.snapshot
            return [{"id": self.snapshot[0], "snapshot_date": self.snapshot[1]}] if self.snapshot else []
        if "FROM sq_fiber_node_state" in sql:
            return [self.state] if self.state else []
        if "FROM sq_fiber_node_cache" in sql:
            return [{"fiber_node": n, "modems_here": h, "modems_total": t} for n, h, t in self.details]
        raise AssertionError(f"unexpected query: {sql}")


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SignalQualityService:
    svc = SignalQualityService()
    svc.base_dir = tmp_path
    monkeypatch.setattr(svc, "ensure_schema", lambda: None)
    return svc


@pytest.fixture
def fiber(service: SignalQualityService, monkeypatch: pytest.MonkeyPatch):
    builds: list[tuple[str, tuple[int, str]]] = []
    started = threading.Event()

    def stub_worker(cmts: str, snapshot: tuple[int, str]) -> None:
        builds.append((cmts, snapshot))  # stays "building", like a long-running build
        started.set()

    monkeypatch.setattr(service, "_build_worker", stub_worker)

    def install(db: FiberDb) -> SignalQualityService:
        monkeypatch.setattr(service, "_query", db.query)
        return service

    install.builds, install.started = builds, started  # type: ignore[attr-defined]
    return install


def wait_for_build(fiber) -> None:
    assert fiber.started.wait(2), "background build was not started"


def state(**patch: Any) -> dict[str, Any]:
    base = {"cmts": "ccap1", "snapshot_id": 6, "snapshot_date": "20260619", "node_count": 1, "computed_at": NOW}
    return {**base, **patch}


def test_unknown_cmts_is_rejected_before_any_heavy_work(fiber) -> None:
    svc = fiber(FiberDb())
    for name in ("nope", "", "  "):
        with pytest.raises(ValueError, match="Unknown CMTS"):
            svc.fiber_node_options(name)
    assert fiber.builds == []


@pytest.mark.parametrize("snapshot", [None, pymysql.err.ProgrammingError(1146, "no topology table")])
def test_environment_without_topology_data_is_reported_not_built(fiber, snapshot) -> None:
    result = fiber(FiberDb(snapshot=snapshot)).fiber_node_options("ccap1")
    assert result["available"] is False and result["fiber_nodes"] == [] and not result["building"]
    assert fiber.builds == []


def test_cold_cache_starts_exactly_one_background_build(fiber) -> None:
    svc = fiber(FiberDb())
    first = svc.fiber_node_options("ccap1")
    wait_for_build(fiber)
    second = svc.fiber_node_options("ccap1")  # polled again while the build is still running
    assert first["building"] and second["building"] and first["fiber_nodes"] == []
    assert fiber.builds == [("ccap1", SNAPSHOT)]


def test_fresh_cache_is_served_without_a_build(fiber) -> None:
    svc = fiber(FiberDb(state=state(node_count=2), details=[("FN-A", 200, 210), ("FN-B", 50, 50)]))
    result = svc.fiber_node_options("ccap1")
    assert result["available"] and not result["building"] and not result["stale"]
    assert result["fiber_nodes"] == ["FN-A", "FN-B"]
    assert result["details"][0] == {"name": "FN-A", "modems_here": 200, "modems_total": 210}
    assert result["snapshot_date"] == "20260619"
    assert fiber.builds == []


@pytest.mark.parametrize("patch", [
    {"computed_at": NOW - timedelta(hours=25)},   # older than the 24 h TTL
    {"snapshot_id": 5},                             # a newer topology snapshot exists
])
def test_stale_cache_is_served_while_it_refreshes(fiber, patch) -> None:
    svc = fiber(FiberDb(state=state(**patch), details=[("FN-A", 9, 9)]))
    result = svc.fiber_node_options("ccap1")
    wait_for_build(fiber)
    assert result["stale"] and result["building"] and result["fiber_nodes"] == ["FN-A"]


def test_failed_build_is_reported_and_not_retried_in_a_tight_loop(service: SignalQualityService,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_query", FiberDb().query)
    clock = {"now": 1000.0}
    monkeypatch.setattr(service_module.time, "monotonic", lambda: clock["now"])

    def boom(cmts: str, snapshot: tuple[int, str]) -> list[Any]:
        raise RuntimeError("db gone")

    monkeypatch.setattr(service, "_build_fiber_nodes", boom)
    service.fiber_node_options("ccap1")  # real worker thread runs and fails
    deadline = time.time() + 2
    while service._fn_building and time.time() < deadline:
        time.sleep(0.01)
    assert service._fn_building == set()

    clock["now"] += 10
    failed = service.fiber_node_options("ccap1")
    assert failed["error"] == "db gone" and not failed["building"]

    calls: list[str] = []
    monkeypatch.setattr(service, "_build_worker", lambda cmts, snapshot: calls.append(cmts))
    service.fiber_node_options("ccap1")  # still inside the back-off window
    assert calls == []
    clock["now"] += service_module.FIBER_NODE_RETRY_AFTER + 1
    service.fiber_node_options("ccap1")
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == ["ccap1"]


# ── The build itself, against a fake connection ────────────────────────────
class FakeCursor:
    def __init__(self, script: list[Any], log: list[tuple[str, Any]]) -> None:
        self.script, self.log, self.last = script, log, []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        self.log.append((text, params))
        if text.startswith("SET SESSION"):
            if "max_statement_time" in text:  # pretend this is MySQL: fall back to MAX_EXECUTION_TIME
                raise pymysql.err.OperationalError(1193, "unknown system variable")
            return
        self.last = self.script.pop(0) if text.startswith("SELECT") else []

    def executemany(self, sql: str, rows: list[Any]) -> None:
        self.log.append((" ".join(sql.split()), rows))

    def fetchall(self) -> list[Any]:
        return self.last


class FakeConn:
    def __init__(self, script: list[Any]) -> None:
        self.log: list[tuple[str, Any]] = []
        self.script, self.committed, self.closed, self.rolled_back = script, False, False, False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.script, self.log)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def test_build_stores_only_home_nodes_and_replaces_the_previous_result(service: SignalQualityService,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn([
        [{"fiber_node": "HOME"}, {"fiber_node": "STRAY"}],  # nodes that have modems on ccap1
        [{"fiber_node": "HOME", "cmts": "ccap1", "n": 260}, {"fiber_node": "HOME", "cmts": "ccap2", "n": 2},
         {"fiber_node": "STRAY", "cmts": "ccap1", "n": 1}, {"fiber_node": "STRAY", "cmts": "ccap2", "n": 80}],
    ])
    monkeypatch.setattr(service, "_connect_long", lambda: conn)
    nodes = service._build_fiber_nodes("ccap1", SNAPSHOT)
    assert nodes == [{"name": "HOME", "modems_here": 260, "modems_total": 262}]
    statements = [s for s, _ in conn.log]
    assert any(s.startswith("SET SESSION MAX_EXECUTION_TIME") for s in statements)  # cap fell back cleanly
    assert any(s.startswith("DELETE FROM sq_fiber_node_cache") for s in statements)
    insert = next(p for s, p in conn.log if s.startswith("INSERT INTO sq_fiber_node_cache"))
    assert insert == [("ccap1", "HOME", 260, 262)]
    assert any(s.startswith("REPLACE INTO sq_fiber_node_state") for s in statements)
    sql, params = next((s, p) for s, p in conn.log if "GROUP BY t.fiber_node, m.cmts" in s)
    assert params == (6, "HOME", "STRAY") and sql.count("%s") == 3
    assert conn.committed and conn.closed and not conn.rolled_back


def test_build_with_no_nodes_skips_the_distribution_scan_but_records_the_result(service: SignalQualityService,
                                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn([[]])
    monkeypatch.setattr(service, "_connect_long", lambda: conn)
    assert service._build_fiber_nodes("ccap1", SNAPSHOT) == []
    assert not any("GROUP BY t.fiber_node, m.cmts" in s for s, _ in conn.log)
    assert any(s.startswith("REPLACE INTO sq_fiber_node_state") for s, _ in conn.log) and conn.committed


def test_failed_build_rolls_back_and_keeps_the_previous_result(service: SignalQualityService,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn([[{"fiber_node": "HOME"}]])  # the second SELECT has no scripted rows, so it raises
    monkeypatch.setattr(service, "_connect_long", lambda: conn)
    with pytest.raises(IndexError):
        service._build_fiber_nodes("ccap1", SNAPSHOT)
    assert conn.rolled_back and not conn.committed and conn.closed
    assert not any(s.startswith("DELETE FROM sq_fiber_node_cache") for s, _ in conn.log)
