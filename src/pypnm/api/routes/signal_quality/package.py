"""Build the end package of a signal-quality snapshot from spooled per-modem data.

Layout of the produced ZIP (every CSV is sorted by MAC address):

  manifest.json
  capture_status.csv        one row per modem plus one per measurement
  ds_scqam.csv              SC-QAM rx power + SNR per channel
  ds_ofdm_power.csv         OFDM rx power per 6 MHz band
  ds_ofdm_rxmer.csv         OFDM RxMER mean per channel
  us_scqam_tx.csv          SC-QAM TxPsd per channel
  us_ofdma_tx.csv          OFDMA TxPower per channel
  us_equalizer.csv          A-TDMA equalizer data per channel
  us_channel_plan.csv       upstream channel plan observed per CMTS / fiber node
  pnm/<kind>/<mac>_<file>   PNM capture files, MAC address in every file name
"""
from __future__ import annotations

import csv
import io
import json
import re
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .collect import mac_clean

COMMON = ["mac", "cmts", "fiber_node", "collected_at"]

# (file name, measurement key in the spool record, row columns)
CSV_SPECS: list[tuple[str, str, list[str]]] = [
    ("ds_scqam.csv", "ds_scqam", ["ifindex", "channel_id", "frequency_hz", "rx_power_dbmv", "snr_db"]),
    ("ds_ofdm_power.csv", "ds_ofdm_power", ["ifindex", "channel_id", "band_index", "is_plc", "center_frequency_hz", "rx_power_dbmv"]),
    ("ds_ofdm_rxmer.csv", "ds_ofdm_rxmer", ["ifindex", "channel_id", "rxmer_mean_db"]),
    ("us_scqam_tx.csv", "us_scqam", ["ifindex", "channel_id", "frequency_hz", "width_hz", "tx_psd_dbmv"]),
    ("us_ofdma_tx.csv", "us_ofdma", ["ifindex", "channel_id", "subcarrier_zero_freq_hz", "num_active_subcarriers", "tx_power_dbmv"]),
    ("us_equalizer.csv", "us_equalizer", ["source", "ifindex", "channel_id", "length_bytes", "data_hex"]),
]
USABLE = {"ok", "partial"}
MAX_MEMBER_BYTES = 200 * 1024 * 1024


def _safe_name(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", Path(str(name)).name)
    return base.strip(".") or "file"


def iter_records(spool: Path) -> Iterator[dict[str, Any]]:
    """Yield spooled modem records in MAC order (file names are bare MACs)."""
    if not spool.is_dir():
        return
    for path in sorted(spool.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("mac"):
            yield record


def _base(record: dict[str, Any]) -> list[Any]:
    return [
        record.get("mac"),
        record.get("cmts") or "",
        record.get("fiber_node") or "",
        record.get("collected_at") or "",
    ]


def _usable_rows(record: dict[str, Any], key: str) -> list[dict[str, Any]]:
    item = (record.get("measurements") or {}).get(key) or {}
    if item.get("status") not in USABLE:
        return []
    return item.get("rows") or []


def _write_csv(zf: zipfile.ZipFile, name: str, header: list[str], rows: Iterator[list[Any]]) -> None:
    with zf.open(name, "w", force_zip64=True) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
        writer = csv.writer(text)
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])
        text.flush()
        text.detach()


def _channel_plan_rows(spool: Path) -> list[list[Any]]:
    plan: dict[tuple, dict[str, Any]] = {}
    for record in iter_records(spool):
        node = (record.get("cmts") or "", record.get("fiber_node") or "")
        for row in _usable_rows(record, "us_scqam"):
            entry = plan.setdefault((*node, "SC-QAM", row.get("channel_id") or 0), {
                "frequency_hz": row.get("frequency_hz"), "width_hz": row.get("width_hz"),
                "zero": None, "active": None, "count": 0})
            entry["count"] += 1
        for row in _usable_rows(record, "us_ofdma"):
            entry = plan.setdefault((*node, "OFDMA", row.get("channel_id") or 0), {
                "frequency_hz": None, "width_hz": None,
                "zero": row.get("subcarrier_zero_freq_hz"), "active": row.get("num_active_subcarriers"), "count": 0})
            entry["count"] += 1
    return [
        [key[0], key[1], key[2], key[3], v["frequency_hz"], v["width_hz"], v["zero"], v["active"], v["count"]]
        for key, v in sorted(plan.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3]))
    ]


def _status_rows(spool: Path, targets: list[dict[str, Any]]) -> Iterator[list[Any]]:
    for target in sorted(targets, key=lambda t: str(t.get("mac") or "")):
        mac = target.get("mac")
        yield [mac, target.get("cmts") or "", target.get("fiber_node") or "", "",
               "(target)", target.get("state"), target.get("error_text") or ""]
        path = spool / f"{mac_clean(mac)}.json"
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for name, item in sorted((record.get("measurements") or {}).items()):
            yield [mac, record.get("cmts") or "", record.get("fiber_node") or "",
                   record.get("collected_at") or "", name, item.get("status"), item.get("error") or ""]


def _add_capture_files(zf: zipfile.ZipFile, job_dir: Path, spool: Path) -> int:
    count = 0
    used: set[str] = set()
    root = job_dir.resolve()

    def add(arcname: str, data: bytes) -> None:
        nonlocal count
        if len(data) > MAX_MEMBER_BYTES:
            return
        name, n = arcname, 1
        while name in used:
            stem, dot, ext = arcname.rpartition(".")
            name = f"{stem}_{n}.{ext}" if dot else f"{arcname}_{n}"
            n += 1
        used.add(name)
        zf.writestr(name, data)
        count += 1

    for record in iter_records(spool):
        prefix = mac_clean(record.get("mac"))
        for item in record.get("files") or []:
            source = (job_dir / str(item.get("path") or "")).resolve()
            if root not in source.parents or not source.is_file():
                continue
            kind = _safe_name(item.get("kind") or "capture")
            data = source.read_bytes()

            def arc(member: str) -> str:
                base = _safe_name(member)
                if not base.lower().startswith(prefix):
                    base = f"{prefix}_{base}"
                return f"pnm/{kind}/{base}"

            if data[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(data)) as inner:
                    for info in inner.infolist():
                        if not info.is_dir() and info.file_size <= MAX_MEMBER_BYTES:
                            add(arc(info.filename), inner.read(info))
            elif data[:2] == b"\x1f\x8b":
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as inner:
                    for member in inner.getmembers():
                        handle = inner.extractfile(member) if member.isfile() else None
                        if handle is not None and member.size <= MAX_MEMBER_BYTES:
                            add(arc(member.name), handle.read())
            else:
                ext = _safe_name(item.get("ext") or "bin").lstrip(".")
                add(f"pnm/{kind}/{prefix}_{kind}.{ext}", data)
    return count


def build_package(
    job_dir: Path,
    public_id: str,
    job_meta: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> tuple[Path, int]:
    """Write the ZIP package and return (path, size in bytes)."""
    spool = job_dir / "targets"
    stamp = now().strftime("%Y%m%dT%H%M%SZ")
    final = job_dir / f"signal_quality_{public_id[:8]}_{stamp}.zip"
    partial = final.with_suffix(".zip.part")
    for old in job_dir.glob("signal_quality_*.zip"):
        old.unlink(missing_ok=True)

    counts = {"complete": 0, "failed": 0, "other": 0}
    for target in targets:
        counts[target.get("state") if target.get("state") in counts else "other"] += 1

    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for name, key, columns in CSV_SPECS:
            _write_csv(zf, name, COMMON + columns, (
                _base(record) + [row.get(column) for column in columns]
                for record in iter_records(spool)
                for row in _usable_rows(record, key)
            ))
        _write_csv(zf, "us_channel_plan.csv",
                   ["cmts", "fiber_node", "channel_type", "channel_id", "frequency_hz", "width_hz",
                    "subcarrier_zero_freq_hz", "num_active_subcarriers", "modems_observed"],
                   iter(_channel_plan_rows(spool)))
        _write_csv(zf, "capture_status.csv", COMMON + ["measurement", "status", "error"],
                   _status_rows(spool, targets))
        capture_files = _add_capture_files(zf, job_dir, spool)
        manifest = {
            "job": public_id,
            "generated_at": now().isoformat(),
            "scope": job_meta.get("scope"),
            "window": {"start": job_meta.get("window_start"), "end": job_meta.get("window_end"),
                       "override": bool(job_meta.get("override_window"))},
            "targets": {"total": len(targets), **counts},
            "pnm_files": capture_files,
            "units": {
                "ds_scqam.rx_power_dbmv": "dBmV (docsIfDownChannelPower, TenthdBmV / 10)",
                "ds_scqam.snr_db": "dB (docsIfSigQSignalNoise, TenthdB / 10)",
                "ds_ofdm_power.rx_power_dbmv": "dBmV per 6 MHz band (docsIf31CmDsOfdmChannelPowerTable / 10)",
                "ds_ofdm_rxmer.rxmer_mean_db": "dB (docsPnmCmDsOfdmRxMerMean, HundredthdB / 100)",
                "us_scqam_tx.tx_psd_dbmv": "dBmV (docsIf31CmUsScQamChanTxPsd, QuarterdBmV / 4)",
                "us_ofdma_tx.tx_power_dbmv": "dBmV (docsIf31CmUsOfdmaChanTxPower, QuarterdBmV / 4)",
            },
            "notes": [
                "All CSV files are sorted by MAC address.",
                "PNM capture files carry the modem MAC address (no separators) in the file name.",
                "us_equalizer.csv lists docsIf3CmStatusUsEqData (per channel) and docsIfCmStatusEqualizationData.",
                "OFDMA pre-equalization coefficients are delivered as PNM capture files under pnm/us_preeq_capture/.",
            ],
        }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, default=str))
    partial.replace(final)
    return final, final.stat().st_size
