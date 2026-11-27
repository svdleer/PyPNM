"""Modems-per-fiber-node sampling and how a plan is built from it."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pymysql
import pytest
from pydantic import ValidationError

from pypnm.api.routes.signal_quality import service as service_module
from pypnm.api.routes.signal_quality.collect import sample_per_node
from pypnm.api.routes.signal_quality.schema import SqPlanRequest
from pypnm.api.routes.signal_quality.service import DEFAULT_MODEMS_PER_NODE, SignalQualityService


def modems(node: str | None, count: int, *, with_ip: bool = True, prefix: str = "aa") -> list[dict[str, Any]]:
    return [
        {"mac": f"{prefix}:00:00:00:00:{i:02x}", "ip": f"10.0.0.{i + 1}" if with_ip else None,
         "cmts": "ccap1", "cmts_ip": "172.16.0.1", "fiber_node": node}
        for i in range(count)
    ]


def per_node_counts(chosen: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in chosen:
        counts[item["fiber_node"] or ""] = counts.get(item["fiber_node"] or "", 0) + 1
    return counts


# ── sample_per_node ────────────────────────────────────────────────────────
def test_limits_every_fiber_node_independently() -> None:
    pool = modems("FN-A", 25, prefix="aa") + modems("FN-B", 4, prefix="bb") + modems("FN-C", 10, prefix="cc")
    assert per_node_counts(sample_per_node(pool, 10, "seed")) == {"FN-A": 10, "FN-B": 4, "FN-C": 10}


def test_zero_keeps_every_modem_including_those_without_ip() -> None:
    pool = modems("FN-A", 5) + modems("FN-A", 3, with_ip=False, prefix="dd")
    assert len(sample_per_node(pool, 0, "seed")) == 8


def test_modems_without_ip_do_not_use_up_the_sample() -> None:
    pool = modems("FN-A", 20, with_ip=False, prefix="dd") + modems("FN-A", 12, prefix="aa")
    chosen = sample_per_node(pool, 10, "seed")
    assert len(chosen) == 10 and all(item["ip"] for item in chosen)


def test_node_with_only_unreachable_modems_contributes_nothing() -> None:
    pool = modems("FN-A", 5, with_ip=False) + modems("FN-B", 3, prefix="bb")
    assert per_node_counts(sample_per_node(pool, 10, "seed")) == {"FN-B": 3}


def test_pick_is_reproducible_for_a_seed_and_varies_between_seeds() -> None:
    pool = modems("FN-A", 200)
    first = [t["mac"] for t in sample_per_node(pool, 10, "job-1")]
    assert first == [t["mac"] for t in sample_per_node(pool, 10, "job-1")]
    assert first != [t["mac"] for t in sample_per_node(pool, 10, "job-2")]
    assert len(set(first)) == 10  # no modem is picked twice


def test_input_order_does_not_change_the_pick() -> None:
    pool = modems("FN-A", 60)
    assert {t["mac"] for t in sample_per_node(pool, 10, "s")} == {t["mac"] for t in sample_per_node(list(reversed(pool)), 10, "s")}


@pytest.mark.parametrize("node", [None, ""])
def test_modems_without_a_fiber_node_form_one_group(node: str | None) -> None:
    pool = modems(node, 30, prefix="ee") + modems("FN-A", 30, prefix="aa")
    assert per_node_counts(sample_per_node(pool, 10, "seed")) == {"": 10, "FN-A": 10}


def test_does_not_modify_its_input() -> None:
    pool = modems("FN-A", 30)
    snapshot = [dict(item) for item in pool]
    sample_per_node(pool, 10, "seed")
    assert pool == snapshot


# ── request schema ─────────────────────────────────────────────────────────
def test_request_defaults_to_ten_and_accepts_zero() -> None:
    base = {"scope": {"type": "cmts", "cmts": "x"}, "confirmation_password": "p"}
    assert SqPlanRequest(**base).modems_per_fiber_node == 10
    assert SqPlanRequest(**base, modems_per_fiber_node=0).modems_per_fiber_node == 0


@pytest.mark.parametrize("value", [-1, 100001, "ten"])
def test_request_rejects_invalid_counts(value: Any) -> None:
    with pytest.raises(ValidationError):
        SqPlanRequest(scope={}, confirmation_password="p", modems_per_fiber_node=value)


# ── building a plan ────────────────────────────────────────────────────────
class PlanCursor:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log, self.lastrowid = log, 77

    def __enter__(self) -> "PlanCursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.log.append((" ".join(sql.split()), params))

    def executemany(self, sql: str, rows: list[Any]) -> None:
        self.log.append((" ".join(sql.split()), list(rows)))


class PlanConn:
    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []
        self.committed = False

    def cursor(self) -> PlanCursor:
        return PlanCursor(self.log)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        raise AssertionError("plan should not roll back")

    def close(self) -> None:
        return None

    @property
    def job_options(self) -> dict[str, Any]:
        params = next(p for s, p in self.log if s.startswith("INSERT INTO sq_snapshot_job"))
        return json.loads(params[3])

    @property
    def target_rows(self) -> list[tuple[Any, ...]]:
        return next(p for s, p in self.log if s.startswith("INSERT INTO sq_snapshot_target"))


@pytest.fixture
def plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    svc = SignalQualityService()
    svc.base_dir = tmp_path
    conn = PlanConn()
    monkeypatch.setattr(svc, "ensure_schema", lambda: None)
    monkeypatch.setattr(svc, "_connect", lambda autocommit=True: conn)
    monkeypatch.setattr(svc, "get_job", lambda public_id: {"public_id": public_id})

    def run(resolved: list[dict[str, Any]], **payload: Any) -> PlanConn:
        monkeypatch.setattr(svc, "_resolve_plan_targets", lambda scope_type, cmts, scope: resolved)
        svc.create_plan({"scope": {"type": "cmts", "cmts": "ccap1"}, **payload})
        return conn

    run.service = svc  # type: ignore[attr-defined]
    return run


def test_plan_defaults_to_ten_modems_per_fiber_node(plan) -> None:
    conn = plan(modems("FN-A", 40, prefix="aa") + modems("FN-B", 3, prefix="bb"))
    assert len(conn.target_rows) == 13
    assert conn.job_options["modems_per_fiber_node"] == DEFAULT_MODEMS_PER_NODE == 10
    assert conn.job_options["modems_available"] == 43 and conn.job_options["fiber_nodes_planned"] == 2
    assert conn.committed


def test_plan_with_zero_takes_every_modem_and_records_the_unreachable_ones(plan) -> None:
    conn = plan(modems("FN-A", 30) + modems("FN-A", 2, with_ip=False, prefix="dd"), modems_per_fiber_node=0)
    assert len(conn.target_rows) == 32
    failed = [row for row in conn.target_rows if row[5] == "failed"]
    assert len(failed) == 2 and all("No modem IP" in row[6] for row in failed)
    assert conn.job_options["modems_per_fiber_node"] == 0 and conn.job_options["modems_available"] == 32


def test_plan_with_a_limit_never_plans_unreachable_modems(plan) -> None:
    conn = plan(modems("FN-A", 12, with_ip=False, prefix="dd") + modems("FN-A", 12, prefix="aa"), modems_per_fiber_node=5)
    assert len(conn.target_rows) == 5 and {row[5] for row in conn.target_rows} == {"planned"}
    assert conn.job_options["modems_available"] == 12  # only reachable modems count as available


def test_plan_stores_targets_ordered_by_node_then_mac(plan) -> None:
    conn = plan(modems("FN-B", 12, prefix="bb") + modems("FN-A", 12, prefix="aa"), modems_per_fiber_node=3)
    nodes = [row[4] for row in conn.target_rows]
    assert nodes == sorted(nodes)
    for node in ("FN-A", "FN-B"):
        macs = [row[1] for row in conn.target_rows if row[4] == node]
        assert macs == sorted(macs)


def test_plan_total_matches_the_sample(plan) -> None:
    conn = plan(modems("FN-A", 50), modems_per_fiber_node=10)
    job_params = next(p for s, p in conn.log if s.startswith("INSERT INTO sq_snapshot_job"))
    assert job_params[-3] == len(conn.target_rows) == 10  # targets_total column


def test_plan_rejects_bad_counts_and_unreachable_scopes(plan) -> None:
    with pytest.raises(ValueError, match="cannot be negative"):
        plan(modems("FN-A", 5), modems_per_fiber_node=-1)
    with pytest.raises(ValueError, match="whole number"):
        plan(modems("FN-A", 5), modems_per_fiber_node="ten")
    with pytest.raises(ValueError, match="No online modems"):
        plan([], modems_per_fiber_node=10)
    with pytest.raises(ValueError, match="has an IP address"):
        plan(modems("FN-A", 5, with_ip=False), modems_per_fiber_node=10)


def test_same_job_id_gives_the_same_sample(plan) -> None:
    pool = modems("FN-A", 100)
    assert [t["mac"] for t in sample_per_node(pool, 10, "11111111-2222-3333-4444-555555555555")] == \
           [t["mac"] for t in sample_per_node(pool, 10, "11111111-2222-3333-4444-555555555555")]


# ── resolving the scope ────────────────────────────────────────────────────
@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    svc = SignalQualityService()
    svc.base_dir = tmp_path
    seen: dict[str, Any] = {"queries": [], "reset": []}
    monkeypatch.setattr(svc, "_query", lambda sql, params=(): seen["queries"].append((" ".join(sql.split()), params)) or [{"mac": "m"}])
    monkeypatch.setattr(service_module.cm_reset_service, "_resolve_targets",
                        lambda cursor, scope_type, scope: seen["reset"].append((scope_type, scope)) or [{"mac": "r"}])
    return svc, seen


def test_cmts_plan_reads_each_modems_topology_node(resolver, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, seen = resolver
    monkeypatch.setattr(svc, "_latest_snapshot", lambda: (6, "20260619"))
    assert svc._resolve_plan_targets("cmts", "ccap1", {"cmts": ["ccap1"]}) == [{"mac": "m"}]
    sql, params = seen["queries"][0]
    assert "LEFT JOIN topology_fiber_node_map" in sql and params == (6, "ccap1") and seen["reset"] == []


@pytest.mark.parametrize("snapshot", [None, pymysql.err.ProgrammingError(1146, "no topology table")])
def test_cmts_plan_without_topology_falls_back_to_the_inventory(resolver, monkeypatch: pytest.MonkeyPatch, snapshot: Any) -> None:
    svc, seen = resolver

    def latest() -> Any:
        if isinstance(snapshot, Exception):
            raise snapshot
        return snapshot

    monkeypatch.setattr(svc, "_latest_snapshot", latest)
    assert svc._resolve_plan_targets("cmts", "ccap1", {"cmts": ["ccap1"]}) == [{"mac": "r"}]
    assert seen["reset"] == [("cmts", {"cmts": ["ccap1"]})] and seen["queries"] == []


def test_fiber_node_plan_uses_the_selected_nodes(resolver, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, seen = resolver
    monkeypatch.setattr(svc, "_latest_snapshot", lambda: (6, "20260619"))
    scope = {"cmts": "ccap1", "fiber_nodes": ["FN-A", "FN-B"]}
    assert svc._resolve_plan_targets("fiber_node", "ccap1", scope) == [{"mac": "r"}]
    assert seen["reset"] == [("fiber_node", scope)] and seen["queries"] == []


def test_job_view_reports_the_sampling_choice(plan) -> None:
    svc = plan.service
    row = {"public_id": "p", "status": "scheduled", "scope_type": "cmts", "scope_json": '{"cmts": "ccap1"}',
           "options_json": json.dumps({"include_captures": True, "modems_per_fiber_node": 10,
                                       "modems_available": 4200, "fiber_nodes_planned": 446}),
           "window_start": "01:00", "window_end": "06:00", "override_window": 1, "targets_total": 4460,
           "targets_complete": 0, "targets_failed": 0}
    view = svc._format_job(row)
    assert (view["modems_per_fiber_node"], view["modems_available"], view["fiber_nodes_planned"]) == (10, 4200, 446)
    legacy = svc._format_job({**row, "options_json": json.dumps({"include_captures": True})})
    assert legacy["modems_per_fiber_node"] == 0  # jobs planned before this option covered every modem
