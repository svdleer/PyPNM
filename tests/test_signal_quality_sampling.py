"""Modems-per-fiber-node sampling and how a plan is built from it."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pymysql
import pytest
from pydantic import ValidationError

from pypnm.api.routes.signal_quality import service as service_module
from pypnm.api.routes.signal_quality.collect import linecard_of, sample_per_node, sample_spread
from pypnm.api.routes.signal_quality.schema import SqPlanRequest
from pypnm.api.routes.signal_quality.service import (
    DEFAULT_MODEMS_PER_CMTS,
    DEFAULT_MODEMS_PER_NODE,
    MAX_MODEMS_PER_CMTS,
    SignalQualityService,
)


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

    monkeypatch.setattr(svc, "_attach_topology_nodes", lambda chosen: None)
    node_scope = {"type": "fiber_node", "cmts": "ccap1", "fiber_nodes": ["FN-A", "FN-B", "FN-C"]}

    def run(resolved: list[dict[str, Any]], scope: dict[str, Any] | None = None, **payload: Any) -> PlanConn:
        monkeypatch.setattr(svc, "_resolve_plan_targets", lambda scope_type, cmts, resolve: resolved)
        svc.create_plan({"scope": scope or node_scope, **payload})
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


# ── whole-CMTS plans: a small total spread over line cards ─────────────────
def e6000(slot: int, count: int, prefix: str) -> list[dict[str, Any]]:
    return [{**item, "upstream_interface": f"cable-upstream {slot}/0/{i % 4}.0", "cable_mac": f"cable-mac {slot}{i % 3}"}
            for i, item in enumerate(modems(None, count, prefix=prefix))]


def odd(count: int, prefix: str) -> list[dict[str, Any]]:
    """Modems whose interface names no line card, each in its own MAC domain (as seen on production)."""
    return [{**item, "upstream_interface": f"US-CH {5000 + i}", "cable_mac": f"cable-mac {90 + i}"}
            for i, item in enumerate(modems(None, count, prefix=prefix))]


def per_card(chosen: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in chosen:
        key = linecard_of(item) or "none"
        counts[key] = counts.get(key, 0) + 1
    return counts


@pytest.mark.parametrize("interface,expected", [
    ("cable-upstream 3/0/1.0", "3"),
    ("cable-us-ofdma 12/0/25.0", "12"),
    ("Cable-Upstream 4/1/2.0", "4"),
    ("US-CH 51032097", None),
    ("RPHY Logical Upstream Channel 0:0/0.0/0", None),
    ("", None),
    (None, None),
])
def test_linecard_of(interface: str | None, expected: str | None) -> None:
    assert linecard_of({"upstream_interface": interface}) == expected


def test_sample_touches_every_line_card_before_repeating_one() -> None:
    pool = e6000(1, 300, "a1") + e6000(2, 300, "a2") + e6000(3, 300, "a3") + e6000(4, 40, "a4")
    four, cards_used = sample_spread(pool, 4, "seed")
    assert per_card(four) == {"1": 1, "2": 1, "3": 1, "4": 1} and cards_used == 4
    ten, _ = sample_spread(pool, 10, "seed")
    counts = per_card(ten)
    assert sum(counts.values()) == 10 and len(counts) == 4 and max(counts.values()) - min(counts.values()) <= 1


def test_odd_modems_do_not_crowd_out_the_real_line_cards() -> None:
    """Production regression: 13 odd modems among 9,200 used to take 7 of 10 default picks."""
    pool = e6000(1, 3000, "a1") + e6000(2, 2900, "a2") + e6000(3, 2800, "a3") + e6000(4, 500, "a4") + odd(13, "ff")
    for seed in ("s1", "s2", "s3", "s4", "s5"):
        ten, cards_used = sample_spread(pool, 10, seed)
        assert "none" not in per_card(ten) and cards_used == 4, (seed, per_card(ten))
        fifty, _ = sample_spread(pool, 50, seed)
        counts = per_card(fifty)
        assert "none" not in counts and set(counts) == {"1", "2", "3", "4"}
        assert max(counts.values()) - min(counts.values()) <= 1


def test_sample_with_fewer_amount_than_line_cards_picks_distinct_cards() -> None:
    pool = [m for slot in range(1, 9) for m in e6000(slot, 20, f"b{slot}")]
    picked, cards_used = sample_spread(pool, 5, "seed")
    assert cards_used == 5 and set(per_card(picked).values()) == {1}


def test_unplaced_modems_are_used_only_when_the_line_cards_run_dry() -> None:
    pool = e6000(1, 2, "a1") + e6000(2, 3, "a2") + odd(20, "ff")
    chosen, cards_used = sample_spread(pool, 10, "seed")
    assert len(chosen) == 10 and cards_used == 2
    assert per_card(chosen)["1"] == 2 and per_card(chosen)["2"] == 3 and per_card(chosen)["none"] == 5


def test_sample_uses_what_is_left_when_one_line_card_runs_dry() -> None:
    pool = e6000(1, 2, "a1") + e6000(2, 30, "a2")
    assert per_card(sample_spread(pool, 10, "seed")[0]) == {"1": 2, "2": 8}


def test_sample_returns_everything_when_the_cmts_has_fewer_modems_than_asked() -> None:
    chosen, _ = sample_spread(e6000(1, 4, "a1"), 50, "seed")
    assert len(chosen) == 4


def test_sample_ignores_modems_without_ip_and_never_repeats_one() -> None:
    pool = e6000(1, 20, "a1") + [{**m, "ip": None} for m in e6000(2, 20, "a2")]
    chosen, cards_used = sample_spread(pool, 30, "seed")
    assert len(chosen) == 20 and per_card(chosen) == {"1": 20} and cards_used == 1
    assert len({m["mac"] for m in chosen}) == len(chosen)


def test_cmts_without_line_cards_gets_a_plain_random_pick() -> None:
    pool = odd(200, "cc")
    first, cards_used = sample_spread(pool, 10, "j1")
    assert len(first) == 10 and cards_used == 0
    assert [m["mac"] for m in first] == [m["mac"] for m in sample_spread(pool, 10, "j1")[0]]
    assert [m["mac"] for m in first] != [m["mac"] for m in sample_spread(pool, 10, "j2")[0]]
    assert len({m["mac"] for m in first}) == 10


def test_sample_choice_varies_with_the_seed_but_not_with_input_order() -> None:
    pool = e6000(1, 100, "a1") + e6000(2, 100, "a2")
    pick = lambda items, seed: {m["mac"] for m in sample_spread(items, 10, seed)[0]}  # noqa: E731
    assert pick(pool, "s") == pick(list(reversed(pool)), "s")
    assert pick(pool, "s") != pick(pool, "t")


CMTS_SCOPE = {"type": "cmts", "cmts": "ccap1"}


def test_cmts_plan_defaults_to_ten_spread_over_line_cards(plan) -> None:
    conn = plan(e6000(1, 500, "a1") + e6000(2, 500, "a2") + e6000(3, 500, "a3"), scope=CMTS_SCOPE)
    assert len(conn.target_rows) == 10
    assert conn.job_options["modems_per_cmts"] == DEFAULT_MODEMS_PER_CMTS == 10
    assert conn.job_options["modems_available"] == 1500 and conn.job_options["line_cards_planned"] == 3
    assert "modems_per_fiber_node" not in conn.job_options


def test_cmts_plan_accepts_one_to_fifty(plan) -> None:
    pool = e6000(1, 500, "a1") + e6000(2, 500, "a2")
    conn = plan(pool, scope=CMTS_SCOPE, modems_per_cmts=1)
    assert len(conn.target_rows) == 1
    conn.log.clear()  # both plans share one fake connection
    conn = plan(pool, scope=CMTS_SCOPE, modems_per_cmts=MAX_MODEMS_PER_CMTS)
    assert len(conn.target_rows) == 50 and len({row[1] for row in conn.target_rows}) == 50


@pytest.mark.parametrize("value,message", [(0, "between 1 and 50"), (51, "between 1 and 50"), (-3, "between 1 and 50"),
                                          ("many", "whole number")])
def test_cmts_plan_rejects_amounts_outside_one_to_fifty(plan, value: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        plan(e6000(1, 100, "a1"), scope=CMTS_SCOPE, modems_per_cmts=value)


def test_cmts_plan_ignores_the_per_fiber_node_setting(plan) -> None:
    conn = plan(e6000(1, 100, "a1"), scope=CMTS_SCOPE, modems_per_fiber_node=0)
    assert len(conn.target_rows) == 10  # 0 (all) must not turn a CMTS plan into every modem


def test_cmts_plan_with_no_reachable_modems_is_refused(plan) -> None:
    with pytest.raises(ValueError, match="has an IP address"):
        plan([{**m, "ip": None} for m in e6000(1, 5, "a1")], scope=CMTS_SCOPE)


def test_request_schema_limits_modems_per_cmts() -> None:
    base = {"scope": CMTS_SCOPE, "confirmation_password": "p"}
    assert SqPlanRequest(**base).modems_per_cmts == 10
    assert SqPlanRequest(**base, modems_per_cmts=50).modems_per_cmts == 50
    for bad in (0, 51, -1, "x"):
        with pytest.raises(ValidationError):
            SqPlanRequest(**base, modems_per_cmts=bad)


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


def test_cmts_plan_reads_only_reachable_online_modems_with_their_line_card_fields(resolver) -> None:
    svc, seen = resolver
    assert svc._resolve_plan_targets("cmts", "ccap1", {"cmts": ["ccap1"]}) == [{"mac": "m"}]
    sql, params = seen["queries"][0]
    assert params == ("ccap1",) and seen["reset"] == []
    assert "upstream_interface" in sql and "cable_mac" in sql and "ip IS NOT NULL" in sql and "'retired'" in sql
    assert "topology" not in sql  # the heavy topology join is not needed to pick modems


def test_fiber_node_plan_uses_the_selected_nodes(resolver) -> None:
    svc, seen = resolver
    scope = {"cmts": "ccap1", "fiber_nodes": ["FN-A", "FN-B"]}
    assert svc._resolve_plan_targets("fiber_node", "ccap1", scope) == [{"mac": "r"}]
    assert seen["reset"] == [("fiber_node", scope)] and seen["queries"] == []


def test_chosen_modems_get_their_topology_fiber_node(resolver, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, seen = resolver
    monkeypatch.setattr(svc, "_latest_snapshot", lambda: (6, "20260619"))
    monkeypatch.setattr(svc, "_query", lambda sql, params=(): seen["queries"].append((sql, params)) or [
        {"bare_mac": "aa0000000000", "fiber_node": "UT-0091"}, {"bare_mac": "ffffffffffff", "fiber_node": "NOT-CHOSEN"}])
    chosen = [{"mac": "aa:00:00:00:00:00", "fiber_node": None}, {"mac": "bb:00:00:00:00:00", "fiber_node": "keep-me"}]
    svc._attach_topology_nodes(chosen)
    assert [c["fiber_node"] for c in chosen] == ["UT-0091", "keep-me"]
    sql, params = seen["queries"][0]
    assert params == (6, "aa0000000000", "bb0000000000") and sql.count("%s") == 3  # one lookup for just the chosen modems


@pytest.mark.parametrize("snapshot", [None, pymysql.err.ProgrammingError(1146, "no topology table")])
def test_without_topology_data_the_inventory_fiber_node_is_kept(resolver, monkeypatch: pytest.MonkeyPatch, snapshot: Any) -> None:
    svc, seen = resolver

    def latest() -> Any:
        if isinstance(snapshot, Exception):
            raise snapshot
        return snapshot

    monkeypatch.setattr(svc, "_latest_snapshot", latest)
    chosen = [{"mac": "aa:00:00:00:00:00", "fiber_node": "inventory-name"}]
    svc._attach_topology_nodes(chosen)
    assert chosen[0]["fiber_node"] == "inventory-name" and seen["queries"] == []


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
