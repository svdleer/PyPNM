"""Pure helpers for the signal-quality snapshot: OIDs, parsers and window logic.

Nothing here touches the database, agents or the network, so it is unit-testable.
Units follow the DOCSIS MIBs:
  docsIfDownChannelPower / docsIfSigQSignalNoise      TenthdBmV / TenthdB   (/10)
  docsIf31CmUsScQamChanTxPsd / ...UsOfdmaChanTxPower  QuarterdBmV           (/4)
  docsPnmCmDsOfdmRxMerMean                            HundredthdB           (/100)
  docsIf31CmDsOfdmChannelPowerTable (per 6 MHz band)  TenthdBmV             (/10)
"""
from __future__ import annotations

import random
import re
from datetime import datetime, timedelta
from typing import Any

# ── OIDs (verified against pypnm/snmp/compiled_oids.py and the DOCS-* MIBs) ──
OID_IF_PHYS_ADDRESS = "1.3.6.1.2.1.2.2.1.6"

OID_DS_ID = "1.3.6.1.2.1.10.127.1.1.1.1.1"          # docsIfDownChannelId
OID_DS_FREQ = "1.3.6.1.2.1.10.127.1.1.1.1.2"        # docsIfDownChannelFrequency
OID_DS_POWER = "1.3.6.1.2.1.10.127.1.1.1.1.6"       # docsIfDownChannelPower
OID_DS_SNR = "1.3.6.1.2.1.10.127.1.1.4.1.5"         # docsIfSigQSignalNoise

OID_OFDM_CHAN_ID = "1.3.6.1.4.1.4491.2.1.28.1.9.1.1"      # docsIf31CmDsOfdmChanChannelId
OID_OFDM_CENTER = "1.3.6.1.4.1.4491.2.1.28.1.11.1.2"      # per 6 MHz band center
OID_OFDM_POWER = "1.3.6.1.4.1.4491.2.1.28.1.11.1.3"       # docsIf31CmDsOfdmChannelPowerTable
OID_OFDM_RXMER_MEAN = "1.3.6.1.4.1.4491.2.1.27.1.2.5.1.3"  # docsPnmCmDsOfdmRxMerMean

OID_US_STATUS = "1.3.6.1.4.1.4491.2.1.20.1.2.1.1"   # docsIf3CmStatusUsTxPower (modem-scoped filter)
OID_US_ID = "1.3.6.1.2.1.10.127.1.1.2.1.1"          # docsIfUpChannelId
OID_US_FREQ = "1.3.6.1.2.1.10.127.1.1.2.1.2"        # docsIfUpChannelFrequency
OID_US_WIDTH = "1.3.6.1.2.1.10.127.1.1.2.1.3"       # docsIfUpChannelWidth
OID_US_TXPSD = "1.3.6.1.4.1.4491.2.1.28.1.31.1.1"   # docsIf31CmUsScQamChanTxPsd

OID_OFDMA_STATUS = "1.3.6.1.4.1.4491.2.1.28.1.3.1.4"   # modem-scoped OFDMA filter
OID_OFDMA_ID = "1.3.6.1.4.1.4491.2.1.28.1.13.1.12"     # docsIf31CmUsOfdmaChanChannelId
OID_OFDMA_TXPOWER = "1.3.6.1.4.1.4491.2.1.28.1.13.1.10"  # docsIf31CmUsOfdmaChanTxPower
OID_OFDMA_ZERO = "1.3.6.1.4.1.4491.2.1.28.1.13.1.2"    # SubcarrierZeroFreq
OID_OFDMA_ACTIVE = "1.3.6.1.4.1.4491.2.1.28.1.13.1.5"  # NumActiveSubcarriers

OID_EQ_ATDMA = "1.3.6.1.2.1.10.127.1.2.2.1.17"      # docsIfCmStatusEqualizationData
OID_EQ_US3 = "1.3.6.1.4.1.4491.2.1.20.1.2.1.6"      # docsIf3CmStatusUsEqData (per channel)

# One agent task per group. The agent walks the trees of a task serially.
GROUP_PROBE = [OID_IF_PHYS_ADDRESS]
GROUP_DS_SCQAM = [OID_DS_ID, OID_DS_FREQ, OID_DS_POWER, OID_DS_SNR]
GROUP_DS_OFDM = [OID_OFDM_CHAN_ID, OID_OFDM_CENTER, OID_OFDM_POWER, OID_OFDM_RXMER_MEAN]
GROUP_US_SCQAM = [OID_US_STATUS, OID_US_ID, OID_US_FREQ, OID_US_WIDTH, OID_US_TXPSD]
GROUP_US_OFDMA = [OID_OFDMA_STATUS, OID_OFDMA_ID, OID_OFDMA_TXPOWER, OID_OFDMA_ZERO, OID_OFDMA_ACTIVE]
GROUP_EQUALIZER = [OID_EQ_US3, OID_EQ_ATDMA]
RAW_OCTET_OIDS = [OID_IF_PHYS_ADDRESS, OID_EQ_US3, OID_EQ_ATDMA]

# ── Low-traffic window (server local time) ────────────────────────────────
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def minutes_of_day(value: str) -> int:
    match = _HHMM.match(str(value or ""))
    if not match:
        raise ValueError(f"Invalid time '{value}', expected HH:MM")
    return int(match.group(1)) * 60 + int(match.group(2))


def validate_window(start: str, end: str) -> None:
    if minutes_of_day(start) == minutes_of_day(end):
        raise ValueError("Window start and end must differ")


def local_now() -> datetime:
    return datetime.now().astimezone()


def in_window(start: str, end: str, now: datetime | None = None) -> bool:
    """True when `now` is inside [start, end). Windows may wrap midnight."""
    now = now or local_now()
    current = now.hour * 60 + now.minute
    begin, finish = minutes_of_day(start), minutes_of_day(end)
    if begin < finish:
        return begin <= current < finish
    return current >= begin or current < finish


def next_window_open(start: str, end: str, now: datetime | None = None) -> datetime:
    """Now when already inside the window, otherwise the next opening (local)."""
    now = now or local_now()
    if in_window(start, end, now):
        return now
    begin = minutes_of_day(start)
    candidate = now.replace(hour=begin // 60, minute=begin % 60, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


# ── Value helpers ─────────────────────────────────────────────────────────
def to_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def to_int(value: Any) -> int | None:
    number = to_float(value)
    return None if number is None else int(number)


def scaled(value: Any, divisor: float) -> float | None:
    number = to_float(value)
    return None if number is None else round(number / divisor, 3)


def clean_hex(value: Any) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", str(value or "")).lower()


def mac_clean(mac: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", str(mac or "")).lower()


# Arris E6000 interface names carry <slot>/<port>/<channel>: "cable-upstream 3/0/1.0",
# "cable-us-ofdma 3/0/25.0". The slot is the line card. Virtual and remote-PHY platforms
# name their interfaces differently ("US-CH 51032097") and have no line cards.
_E6000_INTERFACE = re.compile(r"^\s*cable-(?:upstream|us-ofdma|downstream|ds-ofdm)\s+(\d+)/\d+/\d+", re.IGNORECASE)


def linecard_of(modem: dict[str, Any]) -> str | None:
    """E6000 line-card slot of a modem, or None when its interface does not name one."""
    match = _E6000_INTERFACE.match(str(modem.get("upstream_interface") or ""))
    return match.group(1) if match else None


def sample_spread(targets: list[dict[str, Any]], amount: int, seed: str) -> tuple[list[dict[str, Any]], int]:
    """Pick `amount` reachable modems at random, spread evenly over the CMTS's line cards.

    Returns (chosen modems, number of distinct line cards among them).

    Where the CMTS reports line cards (E6000) the pick takes one random modem from each
    line card in turn, so the sample touches as many line cards as possible and the work
    can run in parallel. Modems whose interface names no line card are used only to fill
    up when the line cards run dry: a handful of odd modems must not crowd out the real
    line cards. Where there are no line cards the pick is a plain random sample.
    Reproducible for a given seed.
    """
    reachable = [t for t in targets if str(t.get("ip") or "").strip()]
    reachable.sort(key=lambda t: str(t["mac"]).lower())
    rng = random.Random(seed)
    groups: dict[str, list[dict[str, Any]]] = {}
    unplaced: list[dict[str, Any]] = []
    for target in reachable:
        slot = linecard_of(target)
        (groups.setdefault(slot, []) if slot is not None else unplaced).append(target)
    if not groups:
        return rng.sample(unplaced, min(amount, len(unplaced))), 0

    order = sorted(groups, key=lambda s: (len(s), s))
    rng.shuffle(order)
    for slot in order:
        rng.shuffle(groups[slot])
    chosen: list[dict[str, Any]] = []
    while len(chosen) < amount and any(groups.values()):
        for slot in order:
            if groups[slot] and len(chosen) < amount:
                chosen.append(groups[slot].pop())
    used = len({linecard_of(t) for t in chosen})
    if len(chosen) < amount and unplaced:
        chosen.extend(rng.sample(unplaced, min(amount - len(chosen), len(unplaced))))
    return chosen, used


def sample_per_node(targets: list[dict[str, Any]], per_node: int, seed: str) -> list[dict[str, Any]]:
    """Pick at most `per_node` modems from every fiber node; 0 keeps every modem.

    The pick is random but reproducible for a given seed. When limiting, only
    modems with an IP address compete for the slots, because the others cannot be
    measured anyway. Modems without a fiber node form one group of their own.
    """
    if per_node <= 0:
        return list(targets)
    groups: dict[str, list[dict[str, Any]]] = {}
    for target in targets:
        if str(target.get("ip") or "").strip():
            groups.setdefault(str(target.get("fiber_node") or ""), []).append(target)
    rng = random.Random(seed)
    chosen: list[dict[str, Any]] = []
    for node in sorted(groups):
        members = sorted(groups[node], key=lambda t: str(t["mac"]).lower())
        chosen.extend(rng.sample(members, min(per_node, len(members))))
    return chosen


# ── Walk-result parsing ───────────────────────────────────────────────────
def table(results: dict[str, Any], base: str) -> dict[tuple[int, ...], Any]:
    """Map the numeric OID suffix after `base` to its value."""
    prefix = base + "."
    out: dict[tuple[int, ...], Any] = {}
    for item in (results or {}).get(base) or []:
        oid = str(item.get("oid") or "").lstrip(".")
        if not oid.startswith(prefix):
            continue
        try:
            index = tuple(int(part) for part in oid[len(prefix):].split("."))
        except ValueError:
            continue
        out[index] = item.get("value")
    return out


def table1(results: dict[str, Any], base: str) -> dict[int, Any]:
    return {key[0]: value for key, value in table(results, base).items() if len(key) == 1}


def table2(results: dict[str, Any], base: str) -> dict[tuple[int, int], Any]:
    return {(key[0], key[1]): value for key, value in table(results, base).items() if len(key) == 2}


def identity_state(results: dict[str, Any], mac: str) -> str:
    """'match', 'mismatch' or 'unverified' from the modem's ifPhysAddress values."""
    wanted = mac_clean(mac)
    candidates = {
        clean_hex(value)
        for value in table1(results, OID_IF_PHYS_ADDRESS).values()
    }
    candidates = {c for c in candidates if len(c) == 12}
    if not candidates:
        return "unverified"
    return "match" if wanted in candidates else "mismatch"


def measurement(rows: list[dict[str, Any]], errors: str | None) -> dict[str, Any]:
    if errors and not rows:
        return {"status": "failed", "error": errors, "rows": []}
    return {"status": "partial" if errors else "ok", "error": errors or None, "rows": rows}


def errors_for(errors: dict[str, str], oids: list[str]) -> str | None:
    parts = [f"{oid}: {errors[oid]}" for oid in oids if oid in errors]
    return "; ".join(parts) or None


def parse_ds_scqam(results: dict[str, Any]) -> list[dict[str, Any]]:
    ids = table1(results, OID_DS_ID)
    freq = table1(results, OID_DS_FREQ)
    power = table1(results, OID_DS_POWER)
    snr = table1(results, OID_DS_SNR)
    return [
        {
            "ifindex": ifindex,
            "channel_id": to_int(ids.get(ifindex)),
            "frequency_hz": to_int(freq.get(ifindex)),
            "rx_power_dbmv": scaled(power.get(ifindex), 10),
            "snr_db": scaled(snr.get(ifindex), 10),
        }
        for ifindex in sorted(set(power) | set(snr))
    ]


def parse_ds_ofdm(results: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (per-6MHz-band power rows, per-channel RxMER mean rows)."""
    ids = table1(results, OID_OFDM_CHAN_ID)
    centers = table2(results, OID_OFDM_CENTER)
    powers = table2(results, OID_OFDM_POWER)
    power_rows = []
    for ifindex, band in sorted(set(centers) | set(powers)):
        power_rows.append({
            "ifindex": ifindex,
            "channel_id": to_int(ids.get(ifindex)),
            "band_index": band,
            "is_plc": band == 0,
            "center_frequency_hz": to_int(centers.get((ifindex, band))),
            "rx_power_dbmv": scaled(powers.get((ifindex, band)), 10),
        })
    rxmer_rows = [
        {
            "ifindex": ifindex,
            "channel_id": to_int(ids.get(ifindex)),
            "rxmer_mean_db": scaled(value, 100),
        }
        for ifindex, value in sorted(table1(results, OID_OFDM_RXMER_MEAN).items())
    ]
    return power_rows, rxmer_rows


def parse_us_scqam(results: dict[str, Any]) -> list[dict[str, Any]]:
    status = table1(results, OID_US_STATUS)
    ids = table1(results, OID_US_ID)
    freq = table1(results, OID_US_FREQ)
    width = table1(results, OID_US_WIDTH)
    psd = table1(results, OID_US_TXPSD)
    # docsIfUpChannelTable may be CMTS-wide on some platforms; the CM status
    # table is modem-scoped, so use it to filter when present.
    scope = (set(status) & set(ids)) if status else set(ids)
    return [
        {
            "ifindex": ifindex,
            "channel_id": to_int(ids.get(ifindex)),
            "frequency_hz": to_int(freq.get(ifindex)),
            "width_hz": to_int(width.get(ifindex)),
            "tx_psd_dbmv": scaled(psd.get(ifindex), 4),
        }
        for ifindex in sorted(scope)
    ]


def parse_us_ofdma(results: dict[str, Any]) -> list[dict[str, Any]]:
    status = table1(results, OID_OFDMA_STATUS)
    ids = table1(results, OID_OFDMA_ID)
    power = table1(results, OID_OFDMA_TXPOWER)
    zero = table1(results, OID_OFDMA_ZERO)
    active = table1(results, OID_OFDMA_ACTIVE)
    scope = (set(status) & set(ids)) if status else set(ids)
    return [
        {
            "ifindex": ifindex,
            "channel_id": to_int(ids.get(ifindex)),
            "subcarrier_zero_freq_hz": to_int(zero.get(ifindex)),
            "num_active_subcarriers": to_int(active.get(ifindex)),
            "tx_power_dbmv": scaled(power.get(ifindex), 4),
        }
        for ifindex in sorted(scope)
    ]


def parse_equalizer(results: dict[str, Any], us_channel_ids: dict[int, int | None]) -> list[dict[str, Any]]:
    rows = []
    for source, base in (
        ("docsIf3CmStatusUsEqData", OID_EQ_US3),
        ("docsIfCmStatusEqualizationData", OID_EQ_ATDMA),
    ):
        for key, value in sorted(table(results, base).items()):
            data = clean_hex(value)
            if not data:
                continue
            rows.append({
                "source": source,
                "ifindex": key[0],
                "channel_id": us_channel_ids.get(key[0]),
                "length_bytes": len(data) // 2,
                "data_hex": data,
            })
    return rows
