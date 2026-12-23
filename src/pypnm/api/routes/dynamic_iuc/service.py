"""
Casa Dynamic IUC (CASA-DYNAMIC-IUC-INFO-MIB) per-mini-slot upstream data.

The tables exist only on Casa C100G (``...-CCAP1xx``) and virtual CCAP
(``...-CCAPVxxx``) CMTS systems. Data is read from the CMTS through a
``cmts_reachable`` agent; nothing talks to the CMTS directly.

  casaDynamicIucMerTable               1.3.6.1.4.1.20858.10.101.10.1.1
      INDEX { ifIndex, casaDynamicIucMiniSlot }
      .1.1.2  casaDynamicIucMer                 (TenthdB)
  casaDynamicIucSchedulerProfileTable  1.3.6.1.4.1.20858.10.101.10.1.2
      INDEX { ifIndex, casaDynamicIucId, casaDynamicIucMiniSlot }
      .1.2.2  ConfigBitLoad  .1.2.3  SchedProfActIuc  .1.2.4  ActBitLoad
      .1.2.5  FecStatsCfec   .1.2.6  FecStatsUfec     .1.2.7  FecStatsMer
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Casa C100G = CCAP1xx, Casa virtual CCAP = CCAPVxxx. E6000 (CCAP0xx), cBR-8 (CCAP2xx) do not implement the MIB.
SUPPORTED_CMTS = re.compile(r"(^|-)CCAP(V\d*|1\d*)$", re.IGNORECASE)

MER_COLUMN = "1.3.6.1.4.1.20858.10.101.10.1.1.1.2"
SCHED_ENTRY = "1.3.6.1.4.1.20858.10.101.10.1.2.1"
SCHED_COLUMNS = {
    2: "config_bitload",
    3: "act_iuc",
    4: "act_bitload",
    5: "cfec",
    6: "ufec",
    7: "mer",
}
RAW_OCTET_COLUMNS = (2, 4)

MAX_ROWS_PER_OID = 30000
OVERVIEW_ROWS = 3000
SYS_DESCR = "1.3.6.1.2.1.1.1"
CASA_SUBTREE = "1.3.6.1.4.1.20858.10.101"
CASA_DYNAMIC_IUC_SUBTREE = "1.3.6.1.4.1.20858.10.101.10"
WALK_TIMEOUT_S = 4
OVERALL_TIMEOUT_S = 90
MIN_REFRESH_S = 4.0  # protect the CMTS from auto-refresh storms: reuse a result younger than this


def is_supported_cmts(name: str | None) -> bool:
    return bool(name) and bool(SUPPORTED_CMTS.search(str(name).strip()))


def _tenth(value: Any) -> float | None:
    try:
        return round(int(value) / 10.0, 1)
    except (TypeError, ValueError):
        return None


def _suffix(oid: str, prefix: str) -> list[int] | None:
    text = str(oid).lstrip(".")
    if not text.startswith(prefix + "."):
        return None
    try:
        return [int(part) for part in text[len(prefix) + 1:].split(".")]
    except ValueError:
        return None


def parse_mer(rows: list[dict[str, Any]], ifindex: int) -> dict[int, float]:
    """casaDynamicIucMer rows -> {mini_slot: MER dB}."""
    prefix = f"{MER_COLUMN}.{ifindex}"
    out: dict[int, float] = {}
    for row in rows or []:
        idx = _suffix(row.get("oid", ""), prefix)
        mer = _tenth(row.get("value"))
        if idx and len(idx) == 1 and mer is not None:
            out[idx[0]] = mer
    return out


def parse_scheduler(columns: dict[int, list[dict[str, Any]]], ifindex: int) -> dict[int, dict[int, dict[str, Any]]]:
    """Scheduler profile column rows -> {iuc_id: {mini_slot: {field: value}}}."""
    out: dict[int, dict[int, dict[str, Any]]] = {}
    for column, rows in columns.items():
        field = SCHED_COLUMNS.get(column)
        if not field:
            continue
        prefix = f"{SCHED_ENTRY}.{column}.{ifindex}"
        for row in rows or []:
            idx = _suffix(row.get("oid", ""), prefix)
            if not idx or len(idx) != 2:
                continue
            iuc_id, mini_slot = idx
            value = row.get("value")
            if field in ("cfec", "ufec", "mer"):
                value = _tenth(value)
            elif field == "act_iuc":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    value = None
            else:
                value = str(value or "")
            out.setdefault(iuc_id, {}).setdefault(mini_slot, {})[field] = value
    return out


class DynamicIucService:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    # ── modem / interface resolution ────────────────────────────────────────
    @staticmethod
    def resolve_modem(mac: str) -> dict[str, Any] | None:
        from pypnm.api.routes.poller.service import poller_service
        return poller_service.get_inventory_modem_by_mac(mac)

    async def resolve_ofdma_channels(self, modem: dict[str, Any]) -> list[dict[str, Any]]:
        """All OFDMA channels of the modem (ifIndex + description)."""
        from pypnm.api.routes.pnm.us.ofdma.rxmer.service import CmtsUsOfdmaRxMerService

        cmts_ip = modem.get("cmts_ip")
        svc = CmtsUsOfdmaRxMerService(cmts_ip=cmts_ip, community=None, write_community=None)
        try:
            multi = int(modem.get("ofdma_channel_count") or 0) > 1
            if multi:
                # The inventory stores a single ifIndex; ask the CMTS for every channel of this modem.
                cm_index = modem.get("cmts_index") or await svc.discover_cm_index(modem["mac_address"])
                if cm_index:
                    ifindexes = await svc.discover_ofdma_ifindex(int(cm_index))
                    if ifindexes:
                        return [{"ifindex": int(i), "description": None} for i in ifindexes]
            found = await svc.discover_modem_ofdma(modem["mac_address"])
            channels = found.get("ofdma_channels") or []
            return [{"ifindex": int(c["ifindex"]), "description": c.get("description")} for c in channels]
        finally:
            svc.close()

    # ── SNMP via cmts agent ─────────────────────────────────────────────────
    @staticmethod
    async def _walk(cmts_ip: str, oids: list[str], raw: list[str],
                    limit: int = MAX_ROWS_PER_OID) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
        from pypnm.api.agent.manager import get_agent_manager

        manager = get_agent_manager()
        if manager is None:
            raise RuntimeError("Agent manager unavailable")
        agent_id = manager.get_agent_id_for_capability("cmts_reachable", priority="interactive", warn_if_unavailable=False)
        if not agent_id:
            raise RuntimeError("No CMTS agent available")
        params = {
            "ip": cmts_ip,
            "oids": oids,
            "target_role": "cmts",
            "timeout": WALK_TIMEOUT_S,
            "max_repetitions": 50,
            "limit": limit,
            "overall_timeout": OVERALL_TIMEOUT_S,
            "raw_octet_oids": raw,
        }
        task_id = await manager.send_task(agent_id, "snmp_parallel_walk", params,
                                          timeout=OVERALL_TIMEOUT_S + 30, priority="interactive")
        response = await manager.wait_for_task_async(task_id, timeout=OVERALL_TIMEOUT_S + 30)
        if not isinstance(response, dict):
            raise RuntimeError("No response from agent")
        if response.get("type") == "error":
            raise RuntimeError(str(response.get("error") or "Agent error"))
        result = response.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(str(response.get("error") or "Agent returned no result"))
        errors = result.get("errors") or {}
        if result.get("success") is False and not errors and result.get("error"):
            raise RuntimeError(str(result["error"]))
        return result.get("results") or {}, errors

    async def _table_overview(self, cmts_ip: str) -> dict[str, Any]:
        """Which ifIndexes carry data in the two tables (bounded sample), to explain an empty result."""
        sched_root = f"{SCHED_ENTRY}.7"
        try:
            results, errors = await self._walk(cmts_ip, [MER_COLUMN, sched_root], [], limit=OVERVIEW_ROWS)
        except Exception as exc:
            return {"error": str(exc)[:200]}

        def index_counts(rows: list[dict[str, Any]], prefix: str) -> dict[str, int]:
            counts: dict[int, int] = {}
            for row in rows or []:
                idx = _suffix(row.get("oid", ""), prefix)
                if idx:
                    counts[idx[0]] = counts.get(idx[0], 0) + 1
            return {str(k): counts[k] for k in sorted(counts)}

        mer_rows = results.get(MER_COLUMN) or []
        sched_rows = results.get(sched_root) or []
        # Is the CMTS answering at all, and does its Casa enterprise tree show up for this SNMP view?
        reach: dict[str, Any] = {}
        try:
            probe, _ = await self._walk(cmts_ip, [SYS_DESCR, CASA_SUBTREE, CASA_DYNAMIC_IUC_SUBTREE], [], limit=8)
            descr = (probe.get(SYS_DESCR) or [{}])[0].get("value")
            reach = {
                "sys_descr": str(descr)[:200] if descr else None,
                "casa_tree_rows_sampled": len(probe.get(CASA_SUBTREE) or []),
                "dynamic_iuc_subtree_rows_sampled": len(probe.get(CASA_DYNAMIC_IUC_SUBTREE) or []),
                "casa_tree_first_oids": [r.get("oid") for r in (probe.get(CASA_SUBTREE) or [])[:3]],
            }
        except Exception as exc:
            reach = {"error": str(exc)[:200]}
        return {
            "reachability": reach,
            "mer_ifindexes": index_counts(mer_rows, MER_COLUMN),
            "scheduler_ifindexes": index_counts(sched_rows, sched_root),
            "sampled_rows": {"mer": len(mer_rows), "scheduler": len(sched_rows)},
            "truncated": len(mer_rows) >= OVERVIEW_ROWS or len(sched_rows) >= OVERVIEW_ROWS,
            "errors": errors,
        }

    async def read_channel(self, cmts_ip: str, channel: dict[str, Any], include_raw: bool = False) -> dict[str, Any]:
        ifindex = int(channel["ifindex"])
        key = (cmts_ip, ifindex)
        cached = self._cache.get(key)
        if cached and not include_raw and time.monotonic() - cached[0] < MIN_REFRESH_S:
            return {**cached[1], "cached": True}

        mer_oid = f"{MER_COLUMN}.{ifindex}"
        sched_oids = {col: f"{SCHED_ENTRY}.{col}.{ifindex}" for col in SCHED_COLUMNS}
        oids = [mer_oid, *sched_oids.values()]
        raw = [sched_oids[col] for col in RAW_OCTET_COLUMNS]
        started = time.monotonic()
        results, errors = await self._walk(cmts_ip, oids, raw)

        mer = parse_mer(results.get(mer_oid) or [], ifindex)
        scheduler = parse_scheduler({col: results.get(oid) or [] for col, oid in sched_oids.items()}, ifindex)
        data: dict[str, Any] = {
            "ifindex": ifindex,
            "description": channel.get("description"),
            "mer": [{"mini_slot": ms, "mer_db": v} for ms, v in sorted(mer.items())],
            "iucs": [
                {"iuc_id": iuc, "mini_slots": [{"mini_slot": ms, **fields} for ms, fields in sorted(slots.items())]}
                for iuc, slots in sorted(scheduler.items())
            ],
            "row_counts": {"mer": len(results.get(mer_oid) or []),
                           **{SCHED_COLUMNS[col]: len(results.get(oid) or []) for col, oid in sched_oids.items()}},
            "walk_seconds": round(time.monotonic() - started, 2),
            "errors": errors,
            "cached": False,
        }
        if not data["mer"] and not data["iucs"]:
            data["table_overview"] = await self._table_overview(cmts_ip)
        if include_raw:
            data["raw_sample"] = {oid: (results.get(oid) or [])[:6] for oid in oids}
        self._cache[key] = (time.monotonic(), {k: v for k, v in data.items() if k != "raw_sample"})
        return data

    async def modem_snapshot(self, mac: str, include_raw: bool = False) -> dict[str, Any]:
        modem = await asyncio.to_thread(self.resolve_modem, mac)
        if not modem:
            return {"success": False, "status": 404, "error": "Modem not found in inventory"}
        cmts = modem.get("cmts")
        if not is_supported_cmts(cmts):
            return {"success": False, "status": 400,
                    "error": f"Dynamic IUC is only available on Casa CMTS (CCAP1xx / CCAPVxxx); this modem is on {cmts or 'an unknown CMTS'}"}
        if not modem.get("cmts_ip"):
            return {"success": False, "status": 404, "error": "CMTS address unknown for this modem"}
        channels = await self.resolve_ofdma_channels(modem)
        if not channels:
            return {"success": False, "status": 404, "error": "This modem has no OFDMA channel on the CMTS"}

        out_channels = []
        for channel in channels:
            try:
                out_channels.append(await self.read_channel(modem["cmts_ip"], channel, include_raw))
            except Exception as exc:  # one channel failing must not hide the others
                logger.warning("Dynamic IUC read failed for %s ifIndex %s: %s", cmts, channel.get("ifindex"), exc)
                out_channels.append({"ifindex": channel["ifindex"], "description": channel.get("description"),
                                     "error": str(exc)[:200], "mer": [], "iucs": []})
        return {
            "success": True,
            "mac_address": mac,
            "cmts": cmts,
            "cmts_ip": modem.get("cmts_ip"),
            "modem": {"vendor": modem.get("vendor"), "model": modem.get("model"),
                      "upstream_interface": modem.get("upstream_interface")},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "channels": out_channels,
        }


dynamic_iuc_service = DynamicIucService()
