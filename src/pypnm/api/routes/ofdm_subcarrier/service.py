"""
Downstream OFDM subcarrier modulation per profile (DOCS-IF31-MIB, read from the CMTS).

  docsIf31CmtsDsOfdmSubcarrierStatusTable   1.3.6.1.4.1.4491.2.1.28.1.21
      INDEX { ifIndex, docsIf31CmtsDsOfdmProfileStatsProfileId, StartId }
      .1.2 EndId  .1.3 MainModulation  .1.4 Skip  .1.5 SkipModulation
  docsIf31CmtsCmDsOfdmProfileStatusTable    1.3.6.1.4.1.4491.2.1.28.1.7
      INDEX { cmIndex, ifIndex, profileId }     -> the DS OFDM channels and profiles of ONE modem
  docsIf31CmtsDsOfdmChanTable               1.3.6.1.4.1.4491.2.1.28.1.19   (channel geometry)
  docsIf31CmtsDsOfdmProfileStatsTable       1.3.6.1.4.1.4491.2.1.28.1.20   (full channel speed per profile)

Everything is read through a ``cmts_reachable`` agent; the API never talks to a CMTS directly.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

SUBCARRIER_ENTRY = "1.3.6.1.4.1.4491.2.1.28.1.21.1"
CM_PROFILE_STATUS = "1.3.6.1.4.1.4491.2.1.28.1.7.1.1"      # column 1: partial channel reason (index: cm.if.profile)
DS_CHAN_ENTRY = "1.3.6.1.4.1.4491.2.1.28.1.19.1"
PROFILE_STATS_ENTRY = "1.3.6.1.4.1.4491.2.1.28.1.20.1"

# DOCS-IF31-MIB DsOfdmModulationType
MODULATION = {
    1: ("other", None), 2: ("zero-bit", 0), 3: ("qpsk", 2), 4: ("16qam", 4), 5: ("64qam", 6), 6: ("128qam", 7),
    7: ("256qam", 8), 8: ("512qam", 9), 9: ("1024qam", 10), 10: ("2048qam", 11), 11: ("4096qam", 12),
    12: ("8192qam", 13), 13: ("16384qam", 14),
}
SUBCARRIER_COLUMNS = {2: "end_id", 3: "main", 4: "skip", 5: "skip_mod"}

MAX_ROWS = 40000
WALK_TIMEOUT_S = 5
OVERALL_TIMEOUT_S = 90
MIN_REFRESH_S = 4.0
GEOMETRY_TTL_S = 600.0


def modulation(code: Any) -> tuple[str | None, int | None]:
    try:
        return MODULATION.get(int(code), (f"code {int(code)}", None))
    except (TypeError, ValueError):
        return None, None


def _suffix(oid: str, prefix: str) -> list[int] | None:
    text = str(oid).lstrip(".")
    if not text.startswith(prefix + "."):
        return None
    try:
        return [int(p) for p in text[len(prefix) + 1:].split(".")]
    except ValueError:
        return None


def spacing_khz(value: Any) -> int | None:
    """docsIf31CmtsDsOfdmChanSubcarrierSpacing is kHz on most CMTS, but the E6000 answers in Hz (50000)."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return v // 1000 if v >= 1000 else v


def _truth(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "true(1)"}


def parse_ranges(columns: dict[int, list[dict[str, Any]]], ifindex: int) -> dict[int, list[dict[str, Any]]]:
    """Subcarrier status column rows -> {profile_id: [ranges sorted by start subcarrier]}."""
    by_key: dict[tuple[int, int], dict[str, Any]] = {}
    for column, rows in columns.items():
        field = SUBCARRIER_COLUMNS.get(column)
        if not field:
            continue
        prefix = f"{SUBCARRIER_ENTRY}.{column}.{ifindex}"
        for row in rows or []:
            idx = _suffix(row.get("oid", ""), prefix)
            if not idx or len(idx) != 2:
                continue
            by_key.setdefault((idx[0], idx[1]), {})[field] = row.get("value")

    out: dict[int, list[dict[str, Any]]] = {}
    for (profile, start), raw in sorted(by_key.items()):
        try:
            end = int(raw.get("end_id"))
        except (TypeError, ValueError):
            continue
        main_label, main_bits = modulation(raw.get("main"))
        skip = _truth(raw.get("skip"))
        skip_label, skip_bits = modulation(raw.get("skip_mod")) if skip else (None, None)
        out.setdefault(profile, []).append({
            "start": start, "end": end, "count": max(0, end - start + 1),
            "main": main_label, "main_bits": main_bits,
            "skip": skip, "skip_mod": skip_label, "skip_bits": skip_bits,
        })
    return out


def clip_ranges(ranges: list[dict[str, Any]], band: tuple[int, int] | None) -> tuple[list[dict[str, Any]], list[dict[str, int]]]:
    """Clip ranges to the channel's active band; return (ranges, gaps).

    Some CMTS list ranges over the whole FFT (Casa: 0-4095) and some leave single subcarriers out between
    ranges (cBR-8: pilots/exclusions). ``gaps`` are the subcarriers inside the band that no range covers.
    """
    clipped: list[dict[str, Any]] = []
    for r in ranges:
        start, end = r["start"], r["end"]
        if band:
            start, end = max(start, band[0]), min(end, band[1])
        if end < start:
            continue
        phase = (r.get("phase", 0) + (start - r["start"])) % 2
        clipped.append({**r, "start": start, "end": end, "count": end - start + 1, "phase": phase})
    gaps: list[dict[str, int]] = []
    if band:
        cursor = band[0]
        for r in sorted(clipped, key=lambda x: x["start"]):
            if r["start"] > cursor:
                gaps.append({"start": cursor, "end": r["start"] - 1, "count": r["start"] - cursor})
            cursor = max(cursor, r["end"] + 1)
        if cursor <= band[1]:
            gaps.append({"start": cursor, "end": band[1], "count": band[1] - cursor + 1})
    return clipped, gaps


def expand_bits(ranges: list[dict[str, Any]]) -> dict[int, int]:
    """{subcarrier id: bits/symbol}. With skip modulation the main/skip orders alternate within the range."""
    bits: dict[int, int] = {}
    for r in ranges:
        phase = r.get("phase", 0)
        for i, sc in enumerate(range(r["start"], r["end"] + 1)):
            value = r["skip_bits"] if (r["skip"] and (i + phase) % 2 == 1) else r["main_bits"]
            if value is not None:
                bits[sc] = value
    return bits


def profile_stats(ranges: list[dict[str, Any]], gaps: list[dict[str, int]] | None = None) -> dict[str, Any]:
    bits = expand_bits(ranges)
    values = list(bits.values())
    active = [v for v in values if v > 0]
    mix = Counter()
    for r in ranges:
        phase = r.get("phase", 0)
        for i in range(r["count"]):
            label = r["skip_mod"] if (r["skip"] and (i + phase) % 2 == 1) else r["main"]
            if label:
                mix[label] += 1
    total = sum(mix.values())
    return {
        "subcarriers": len(values),
        "active_subcarriers": len(active),
        "zero_bit_subcarriers": len(values) - len(active),
        "unlisted_subcarriers": sum(g["count"] for g in (gaps or [])),
        "bits_per_symbol": sum(values),
        "avg_bits": round(sum(active) / len(active), 2) if active else None,
        "min_bits": min(active) if active else None,
        "max_bits": max(active) if active else None,
        "ranges": len(ranges),
        "skip_ranges": sum(1 for r in ranges if r["skip"]),
        "mix": [{"modulation": k, "count": v, "pct": round(100.0 * v / total, 1)} for k, v in
                sorted(mix.items(), key=lambda kv: -kv[1])],
    }


class OfdmSubcarrierService:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._geometry: dict[tuple[str, int], tuple[float, dict[str, Any] | None]] = {}

    @staticmethod
    def resolve_modem(mac: str) -> dict[str, Any] | None:
        from pypnm.api.routes.poller.service import poller_service
        return poller_service.get_inventory_modem_by_mac(mac)

    # ── SNMP via cmts agent ─────────────────────────────────────────────────
    @staticmethod
    async def _walk(cmts_ip: str, oids: list[str], limit: int = MAX_ROWS) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
        from pypnm.api.agent.manager import get_agent_manager

        manager = get_agent_manager()
        if manager is None:
            raise RuntimeError("Agent manager unavailable")
        agent_id = manager.get_agent_id_for_capability("cmts_reachable", priority="interactive", warn_if_unavailable=False)
        if not agent_id:
            raise RuntimeError("No CMTS agent available")
        params = {"ip": cmts_ip, "oids": oids, "target_role": "cmts", "timeout": WALK_TIMEOUT_S,
                  "max_repetitions": 50, "limit": limit, "overall_timeout": OVERALL_TIMEOUT_S}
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

    async def _cm_index(self, modem: dict[str, Any]) -> int | None:
        if modem.get("cmts_index"):
            try:
                return int(modem["cmts_index"])
            except (TypeError, ValueError):
                pass
        from pypnm.api.routes.pnm.us.ofdma.rxmer.service import CmtsUsOfdmaRxMerService
        svc = CmtsUsOfdmaRxMerService(cmts_ip=modem["cmts_ip"], community=None, write_community=None)
        try:
            return await svc.discover_cm_index(modem["mac_address"])
        finally:
            svc.close()

    async def modem_channels(self, modem: dict[str, Any]) -> list[dict[str, Any]]:
        """DS OFDM ifIndexes and profile ids the CMTS has assigned to this modem."""
        cm_index = await self._cm_index(modem)
        if cm_index:
            prefix = f"{CM_PROFILE_STATUS}.{cm_index}"
            results, _ = await self._walk(modem["cmts_ip"], [prefix], limit=500)
            found: dict[int, set[int]] = {}
            for row in results.get(prefix) or []:
                idx = _suffix(row.get("oid", ""), prefix)
                if idx and len(idx) == 2:
                    found.setdefault(idx[0], set()).add(idx[1])
            if found:
                return [{"ifindex": i, "modem_profiles": sorted(p)} for i, p in sorted(found.items())]
        if modem.get("ofdm_ifindex"):          # fall back to the single interface the inventory knows
            return [{"ifindex": int(modem["ofdm_ifindex"]), "modem_profiles": []}]
        return []

    async def _channel_geometry(self, cmts_ip: str, ifindex: int) -> dict[str, Any] | None:
        key = (cmts_ip, ifindex)
        hit = self._geometry.get(key)
        if hit and time.monotonic() - hit[0] < GEOMETRY_TTL_S:
            return hit[1]
        geometry: dict[str, Any] | None = None
        try:
            from pypnm.api.routes.pnm.us.ofdma.rxmer.service import CmtsUsOfdmaRxMerService
            svc = CmtsUsOfdmaRxMerService(cmts_ip=cmts_ip, community=None, write_community=None)
            try:
                values: dict[str, int | None] = {}
                for name, col in (("channel_id", 1), ("lower_hz", 2), ("upper_hz", 3), ("plc_hz", 6), ("zero_hz", 7),
                                  ("first_active", 8), ("last_active", 9), ("num_active", 10), ("spacing_khz", 11)):
                    raw = svc._parse_get_value(await svc._snmp_get(f"{DS_CHAN_ENTRY}.{col}.{ifindex}"))
                    try:
                        values[name] = int(str(raw).strip())
                    except (TypeError, ValueError):
                        values[name] = None
            finally:
                svc.close()
            values["spacing_khz"] = spacing_khz(values.get("spacing_khz"))
            if values.get("zero_hz") is not None and values.get("spacing_khz"):
                geometry = values
        except Exception as exc:
            logger.debug("DS OFDM geometry unavailable for %s/%s: %s", cmts_ip, ifindex, exc)
        self._geometry[key] = (time.monotonic(), geometry)
        return geometry

    async def read_channel(self, cmts_ip: str, channel: dict[str, Any]) -> dict[str, Any]:
        ifindex = int(channel["ifindex"])
        key = (cmts_ip, ifindex)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < MIN_REFRESH_S:
            return {**cached[1], "modem_profiles": channel.get("modem_profiles", []), "cached": True}

        oids = {col: f"{SUBCARRIER_ENTRY}.{col}.{ifindex}" for col in SUBCARRIER_COLUMNS}
        speed_oid = f"{PROFILE_STATS_ENTRY}.3.{ifindex}"
        cms_oid = f"{PROFILE_STATS_ENTRY}.11.{ifindex}"
        started = time.monotonic()
        results, errors = await self._walk(cmts_ip, [*oids.values(), speed_oid, cms_oid])
        ranges = parse_ranges({col: results.get(o) or [] for col, o in oids.items()}, ifindex)

        speeds, cms = {}, {}
        for row in results.get(speed_oid) or []:
            idx = _suffix(row.get("oid", ""), speed_oid)
            if idx and len(idx) == 1:
                speeds[idx[0]] = row.get("value")
        for row in results.get(cms_oid) or []:
            idx = _suffix(row.get("oid", ""), cms_oid)
            if idx and len(idx) == 1:
                cms[idx[0]] = row.get("value")

        has_data = bool(ranges)
        geometry = await self._channel_geometry(cmts_ip, ifindex)
        band = (geometry["first_active"], geometry["last_active"]) if geometry and \
            geometry.get("first_active") is not None and geometry.get("last_active") is not None else None
        profiles = []
        for profile_id, rng in sorted(ranges.items()):
            speed = speeds.get(profile_id)
            clipped, gaps = clip_ranges(rng, band)
            profiles.append({
                "profile_id": profile_id,
                "ranges": clipped,
                "gaps": gaps,
                "raw_range_count": len(rng),
                "stats": profile_stats(clipped, gaps),
                "full_channel_speed_bps": int(speed) if str(speed).lstrip("-").isdigit() else None,
                "assigned_cms": int(cms[profile_id]) if str(cms.get(profile_id, "")).isdigit() else None,
            })
        data = {
            "ifindex": ifindex, "has_data": has_data, "geometry": geometry, "profiles": profiles,
            "row_counts": {SUBCARRIER_COLUMNS[c]: len(results.get(o) or []) for c, o in oids.items()},
            "walk_seconds": round(time.monotonic() - started, 2), "errors": errors, "cached": False,
        }
        self._cache[key] = (time.monotonic(), dict(data))
        data["modem_profiles"] = channel.get("modem_profiles", [])
        return data

    async def modem_snapshot(self, mac: str, render: bool = False,
                             current_profiles: dict[int, int] | None = None) -> dict[str, Any]:
        modem = await asyncio.to_thread(self.resolve_modem, mac)
        if not modem:
            return {"success": False, "status": 404, "error": "Modem not found in inventory"}
        if not modem.get("cmts_ip"):
            return {"success": False, "status": 404, "error": "CMTS address unknown for this modem"}
        channels = await self.modem_channels(modem)
        if not channels:
            return {"success": False, "status": 404, "error": "No downstream OFDM channel found for this modem on the CMTS"}
        out = []
        for channel in channels:
            try:
                out.append(await self.read_channel(modem["cmts_ip"], channel))
            except Exception as exc:
                logger.warning("DS OFDM subcarrier read failed for %s ifIndex %s: %s", modem.get("cmts"), channel["ifindex"], exc)
                out.append({"ifindex": channel["ifindex"], "has_data": False, "profiles": [], "error": str(exc)[:200],
                            "modem_profiles": channel.get("modem_profiles", [])})
        result = {
            "success": True, "mac_address": mac, "cmts": modem.get("cmts"), "cmts_ip": modem.get("cmts_ip"),
            "modem": {"vendor": modem.get("vendor"), "model": modem.get("model")},
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "channels": out,
        }
        # The modem itself knows which profile it is on (channel id -> profile id); attach it by CMTS channel id.
        for ch in out:
            channel_id = (ch.get("geometry") or {}).get("channel_id")
            if current_profiles and channel_id in current_profiles:
                ch["current_profile"] = current_profiles[channel_id]
        if render:
            from .plot import render_channel_png
            for ch in out:
                if ch.get("has_data"):
                    try:
                        ch["plot_png_base64"] = await asyncio.to_thread(
                            render_channel_png, ch, {"cmts": result["cmts"], "mac": mac, "fetched_at": result["fetched_at"]})
                    except Exception as exc:
                        logger.warning("DS OFDM subcarrier plot failed: %s", exc)
                        ch["plot_error"] = str(exc)[:160]
        return result


ofdm_subcarrier_service = OfdmSubcarrierService()
