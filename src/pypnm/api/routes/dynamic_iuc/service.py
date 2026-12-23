"""
Casa Dynamic IUC (CASA-DYNAMIC-IUC-INFO-MIB) per-mini-slot upstream data.

The tables exist only on Casa C100G (``...-CCAP1xx``) and virtual CCAP
(``...-CCAPVxxx``) CMTS systems, and only where the feature is switched on.
Data is read from the CMTS through a ``cmts_reachable`` agent; nothing talks to
the CMTS directly.

  casaDynamicIucMerTable               1.3.6.1.4.1.20858.10.101.10.1.1
      INDEX { ifIndex, casaDynamicIucMiniSlot }
      .1.1.2  casaDynamicIucMer                 (TenthdB)
  casaDynamicIucSchedulerProfileTable  1.3.6.1.4.1.20858.10.101.10.1.2
      INDEX { ifIndex, casaDynamicIucId, casaDynamicIucMiniSlot }
      .1.2.2  ConfigBitLoad  .1.2.3  SchedProfActIuc  .1.2.4  ActBitLoad
      .1.2.5  FecStatsCfec   .1.2.6  FecStatsUfec     .1.2.7  FecStatsMer

The bit-load columns are text on the wire, for example ``1024qam``.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import statistics
import time
from collections import Counter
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

# DOCS-IF31-MIB docsIf31CmtsUsOfdmaChanEntry: channel edges, used for an approximate frequency axis.
OFDMA_LOWER_EDGE = "1.3.6.1.4.1.4491.2.1.28.1.23.1.4"
OFDMA_UPPER_EDGE = "1.3.6.1.4.1.4491.2.1.28.1.23.1.5"
OFDMA_SPACING = "1.3.6.1.4.1.4491.2.1.28.1.23.1.6"

MAX_ROWS_PER_OID = 30000
OVERVIEW_ROWS = 3000
SYS_DESCR = "1.3.6.1.2.1.1.1"
CASA_SUBTREE = "1.3.6.1.4.1.20858.10.101"
CASA_DYNAMIC_IUC_SUBTREE = "1.3.6.1.4.1.20858.10.101.10"
WALK_TIMEOUT_S = 4
OVERALL_TIMEOUT_S = 90
MIN_REFRESH_S = 4.0       # protect the CMTS from auto-refresh storms: reuse a result younger than this
GEOMETRY_TTL_S = 600.0    # channel edges do not change between refreshes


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


_QAM = re.compile(r"^\s*(\d+)\s*-?\s*qam\s*$", re.IGNORECASE)
_SIMPLE_BITS = {"bpsk": 1, "qpsk": 2}


def decode_bitload(value: Any) -> tuple[str | None, int | None]:
    """Casa reports bit loading as text (hex-encoded ASCII ``1024qam``) -> ('1024qam', 10 bits/symbol)."""
    if value in (None, ""):
        return None, None
    text = str(value).strip()
    if re.fullmatch(r"(?:[0-9a-fA-F]{2})+", text):
        try:
            decoded = bytes.fromhex(text).decode("ascii")
            if decoded.isprintable():
                text = decoded
        except (ValueError, UnicodeDecodeError):
            pass
    label = text.strip().lower()
    if not label:
        return None, None
    if label in _SIMPLE_BITS:
        return label, _SIMPLE_BITS[label]
    match = _QAM.match(label)
    if match:
        order = int(match.group(1))
        if order >= 2 and (order & (order - 1)) == 0:
            return f"{order}qam", int(math.log2(order))
    return label, None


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


def shape_channel(ifindex: int, description: str | None, mer: dict[int, float],
                  scheduler: dict[int, dict[int, dict[str, Any]]],
                  geometry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Aligned arrays (index = position in ``mini_slots``) so a graph can use them directly."""
    slots = sorted(set(mer) | {ms for per_iuc in scheduler.values() for ms in per_iuc})
    position = {ms: i for i, ms in enumerate(slots)}
    count = len(slots)

    iucs = []
    for iuc_id, per_slot in sorted(scheduler.items()):
        def column(field: str, _per_slot=per_slot) -> list[Any]:
            return [(_per_slot.get(ms) or {}).get(field) for ms in slots]

        config = [decode_bitload(v) for v in column("config_bitload")]
        active = [decode_bitload(v) for v in column("act_bitload")]
        changed = [bool(c[0] and a[0] and c[0] != a[0]) for c, a in zip(config, active)]
        labels = [a[0] for a in active if a[0]]
        iucs.append({
            "iuc_id": iuc_id,
            "config_mod": [c[0] for c in config],
            "config_bits": [c[1] for c in config],
            "act_mod": [a[0] for a in active],
            "act_bits": [a[1] for a in active],
            "act_iuc": column("act_iuc"),
            "mer_db": column("mer"),
            "cfec": column("cfec"),
            "ufec": column("ufec"),
            "changed": changed,
            "changed_count": sum(changed),
            "dominant_mod": Counter(labels).most_common(1)[0][0] if labels else None,
        })

    mer_values = [m for m in (mer.get(ms) for ms in slots) if m is not None]
    summary: dict[str, Any] = {"mini_slots": count, "iucs": len(iucs)}
    if mer_values:
        worst = min((m, ms) for ms, m in mer.items())
        summary.update({
            "mer_min": min(mer_values), "mer_max": max(mer_values),
            "mer_avg": round(statistics.fmean(mer_values), 1),
            "mer_worst_mini_slot": worst[1],
        })
    summary["changed_mini_slots"] = sum(1 for i in range(count) if any(iuc["changed"][i] for iuc in iucs))
    ufec_peak = [v for iuc in iucs for v in iuc["ufec"] if v is not None]
    cfec_peak = [v for iuc in iucs for v in iuc["cfec"] if v is not None]
    summary["ufec_max"] = max(ufec_peak) if ufec_peak else None
    summary["cfec_max"] = max(cfec_peak) if cfec_peak else None

    freq_mhz = None
    if geometry and geometry.get("lower_hz") and geometry.get("upper_hz") and count:
        lo, hi = float(geometry["lower_hz"]), float(geometry["upper_hz"])
        if hi > lo:
            width = (hi - lo) / count
            freq_mhz = [round((lo + (position[ms] + 0.5) * width) / 1e6, 3) for ms in slots]

    return {
        "ifindex": ifindex,
        "description": description,
        "mini_slots": slots,
        "mer_db": [mer.get(ms) for ms in slots],
        "freq_mhz": freq_mhz,
        "geometry": geometry,
        "iucs": iucs,
        "summary": summary,
    }


class DynamicIucService:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._geometry: dict[tuple[str, int], tuple[float, dict[str, Any] | None]] = {}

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

    async def _channel_geometry(self, cmts_ip: str, ifindex: int) -> dict[str, Any] | None:
        """OFDMA channel edges (Hz) for an approximate frequency axis; None when the CMTS does not say."""
        key = (cmts_ip, ifindex)
        hit = self._geometry.get(key)
        if hit and time.monotonic() - hit[0] < GEOMETRY_TTL_S:
            return hit[1]
        geometry: dict[str, Any] | None = None
        try:
            from pypnm.api.routes.pnm.us.ofdma.rxmer.service import CmtsUsOfdmaRxMerService
            svc = CmtsUsOfdmaRxMerService(cmts_ip=cmts_ip, community=None, write_community=None)
            try:
                values = {}
                for name, base in (("lower_hz", OFDMA_LOWER_EDGE), ("upper_hz", OFDMA_UPPER_EDGE), ("spacing_khz", OFDMA_SPACING)):
                    raw = svc._parse_get_value(await svc._snmp_get(f"{base}.{ifindex}"))
                    try:
                        values[name] = int(str(raw).strip())
                    except (TypeError, ValueError):
                        values[name] = None
            finally:
                svc.close()
            if values.get("lower_hz") and values.get("upper_hz") and values["upper_hz"] > values["lower_hz"]:
                geometry = {**values, "width_hz": values["upper_hz"] - values["lower_hz"]}
        except Exception as exc:
            logger.debug("Dynamic IUC geometry unavailable for %s/%s: %s", cmts_ip, ifindex, exc)
        self._geometry[key] = (time.monotonic(), geometry)
        return geometry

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
        try:
            probe, _ = await self._walk(cmts_ip, [SYS_DESCR, CASA_SUBTREE, CASA_DYNAMIC_IUC_SUBTREE], [], limit=8)
            descr = (probe.get(SYS_DESCR) or [{}])[0].get("value")
            reach: dict[str, Any] = {
                "sys_descr": str(descr)[:200] if descr else None,
                "casa_tree_rows_sampled": len(probe.get(CASA_SUBTREE) or []),
                "dynamic_iuc_subtree_rows_sampled": len(probe.get(CASA_DYNAMIC_IUC_SUBTREE) or []),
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
        has_data = bool(mer or scheduler)
        geometry = await self._channel_geometry(cmts_ip, ifindex) if has_data else None
        data = shape_channel(ifindex, channel.get("description"), mer, scheduler, geometry)
        data.update({
            "has_data": has_data,
            "row_counts": {"mer": len(results.get(mer_oid) or []),
                           **{SCHED_COLUMNS[col]: len(results.get(oid) or []) for col, oid in sched_oids.items()}},
            "walk_seconds": round(time.monotonic() - started, 2),
            "errors": errors,
            "cached": False,
        })
        if not has_data:
            data["table_overview"] = await self._table_overview(cmts_ip)
        self._cache[key] = (time.monotonic(), dict(data))
        if include_raw:
            data["raw_sample"] = {oid: (results.get(oid) or [])[:6] for oid in oids}
        return data

    async def modem_snapshot(self, mac: str, include_raw: bool = False, render: bool = False) -> dict[str, Any]:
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
                                     "error": str(exc)[:200], "has_data": False, "mini_slots": [], "mer_db": [], "iucs": []})
        result = {
            "success": True,
            "mac_address": mac,
            "cmts": cmts,
            "cmts_ip": modem.get("cmts_ip"),
            "modem": {"vendor": modem.get("vendor"), "model": modem.get("model"),
                      "upstream_interface": modem.get("upstream_interface")},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "channels": out_channels,
        }
        if render:
            from .plot import render_channel_png
            for ch in out_channels:
                if ch.get("has_data"):
                    try:
                        ch["plot_png_base64"] = await asyncio.to_thread(
                            render_channel_png, ch, {"cmts": cmts, "mac": mac, "fetched_at": result["fetched_at"]})
                    except Exception as exc:
                        logger.warning("Dynamic IUC plot failed: %s", exc)
                        ch["plot_error"] = str(exc)[:160]
        return result


dynamic_iuc_service = DynamicIucService()
