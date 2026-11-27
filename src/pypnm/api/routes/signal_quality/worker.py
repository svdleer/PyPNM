from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import requests

from pypnm.api.agent.manager import AgentCapacityError, get_agent_manager

from . import collect as c
from .service import signal_quality_service as svc

logger = logging.getLogger(__name__)

LOOPBACK_URL = (os.environ.get("SQ_LOOPBACK_URL") or "http://127.0.0.1:8000").rstrip("/")
CAPTURE_TIMEOUT = (10, 420)
NODE_CONCURRENCY = 4
WINDOW_POLL_SECONDS = 15

# kind -> (endpoint, response format). Endpoints resolve SNMP community and
# TFTP server from the PyPNM system configuration when they are null.
CAPTURES = {
    "fbc": ("/docs/pnm/ds/spectrumAnalyzer/getCapture", "json"),
    "ds_rxmer_capture": ("/docs/pnm/ds/ofdm/rxMer/getCapture", "archive"),
    "us_preeq_capture": ("/pnm/us/ofdma/preEqualization/getCapture", "archive"),
}


def _cable_modem(mac: str, ip: str, snmp_key: str = "snmpV2C", capture: bool = False) -> dict[str, Any]:
    modem: dict[str, Any] = {
        "mac_address": mac,
        "ip_address": ip,
        "snmp": {snmp_key: {"community": None}},
        "pnm_parameters": {"tftp": {"ipv4": None, "ipv6": None}},
    }
    if capture:
        modem["pnm_parameters"]["capture"] = {"channel_ids": []}
    return modem


def capture_payload(kind: str, mac: str, ip: str) -> dict[str, Any]:
    plot = {"ui": {"theme": "light"}}
    if kind == "fbc":
        return {
            "cable_modem": _cable_modem(mac, ip, "snmp_v2c"),
            "analysis": {"type": "basic", "output": {"type": "json"}, "plot": plot,
                         "spectrum_analysis": {"moving_average": {"points": 10}}},
            "capture_parameters": {
                "inactivity_timeout": 60,
                "first_segment_center_freq": 108_000_000,
                "last_segment_center_freq": 1_850_000_000,
                "segment_freq_span": 12_800_000,
                "num_bins_per_segment": 256,
                "spectrum_retrieval_type": 1,
            },
        }
    analysis: dict[str, Any] = {"type": "basic", "output": {"type": "archive"}, "plot": plot}
    if kind == "us_preeq_capture":
        analysis["velocity_factor"] = 0.87
        return {"cable_modem": _cable_modem(mac, ip, capture=True), "analysis": analysis}
    return {"cable_modem": _cable_modem(mac, ip), "analysis": analysis}


def _error_text(body: bytes, status: int) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return f"HTTP {status}"
    if isinstance(data, dict):
        for key in ("message", "detail", "error"):
            if data.get(key):
                return str(data[key])[:300]
        if "status" in data:
            return f"PyPNM status {data['status']}"[:300]
    return f"HTTP {status}"


def _post_capture(path: str, payload: dict[str, Any]) -> tuple[int, bytes]:
    response = requests.post(f"{LOOPBACK_URL}{path}", json=payload, timeout=CAPTURE_TIMEOUT)
    return response.status_code, response.content


class SignalQualityWorker:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._scheduler: asyncio.Task | None = None
        self._total: asyncio.Semaphore | None = None
        self._captures: asyncio.Semaphore | None = None
        self._waiting: set[str] = set()
        self._window_locks: dict[str, asyncio.Lock] = {}

    async def start_scheduler(self) -> None:
        if self._total is None:
            self._total = asyncio.Semaphore(max(1, int(os.environ.get("SQ_MAX_TOTAL_CONCURRENCY", "8"))))
            self._captures = asyncio.Semaphore(max(1, int(os.environ.get("SQ_CAPTURE_CONCURRENCY", "4"))))
        if self._scheduler is None or self._scheduler.done():
            self._scheduler = asyncio.create_task(self._schedule_loop(), name="sq-scheduler")

    async def _schedule_loop(self) -> None:
        while True:
            try:
                for row in await asyncio.to_thread(svc.due_jobs):
                    public_id = row["public_id"]
                    task = self._tasks.get(public_id)
                    if task is None or task.done():
                        self._tasks[public_id] = asyncio.create_task(self._run(public_id), name=f"sq-{public_id}")
            except Exception:
                logger.exception("Signal-quality scheduler failed")
            await asyncio.sleep(5)

    # ── Job execution ─────────────────────────────────────────────────────
    async def _run(self, public_id: str) -> None:
        try:
            job_id = await asyncio.to_thread(svc.get_job_id, public_id)
            if not await asyncio.to_thread(svc.disk_ok):
                gb = svc.min_free_bytes // 1024**3
                await asyncio.to_thread(svc.finalize, public_id, "failed", f"Less than {gb} GB free in {svc.base_dir}")
                return
            await asyncio.to_thread(svc.set_status, public_id, "running")
            await asyncio.to_thread(svc.reset_running_targets, job_id)
            node_semaphores: dict[str, asyncio.Semaphore] = {}
            while True:
                if await asyncio.to_thread(svc.cancelled, job_id):
                    break
                batch = await asyncio.to_thread(svc.claim_targets, job_id, 100)
                if not batch:
                    break
                await asyncio.gather(*(self._run_target(public_id, job_id, t, node_semaphores) for t in batch))
            await asyncio.to_thread(svc.refresh_counts, job_id)
            if await asyncio.to_thread(svc.cancelled, job_id):
                await asyncio.to_thread(svc.finalize, public_id, "cancelled")
                return
            await asyncio.to_thread(svc.set_status, public_id, "packaging")
            path, size = await asyncio.to_thread(svc.build_job_package, public_id)
            status = await asyncio.to_thread(svc.final_status, job_id)
            await asyncio.to_thread(svc.finalize, public_id, status, None, path, size)
        except Exception as exc:
            logger.exception("Signal-quality job %s failed", public_id)
            try:
                await asyncio.to_thread(svc.finalize, public_id, "failed", str(exc)[:500])
            except Exception:
                logger.exception("Could not record failure of job %s", public_id)
        finally:
            self._waiting.discard(public_id)
            self._window_locks.pop(public_id, None)

    async def _window_open(self, job_id: int) -> bool | None:
        """True when the job may run now, False outside its window, None when it was cancelled."""
        flags = await asyncio.to_thread(svc.job_flags, job_id)
        if not flags or flags.get("cancel_requested_at"):
            return None
        return bool(flags.get("override_window") or c.in_window(flags["window_start"], flags["window_end"]))

    async def _wait_for_window(self, public_id: str, job_id: int) -> bool:
        """Block until the job may run. Returns False when the job was cancelled.

        Must be called without holding any concurrency slot: a job that waits for its
        window would otherwise starve every other job. One waiter per job polls; the
        others queue behind it instead of all hitting the database.
        """
        lock = self._window_locks.setdefault(public_id, asyncio.Lock())
        async with lock:
            while True:
                state = await self._window_open(job_id)
                if state is None:
                    return False
                if state:
                    if public_id in self._waiting:
                        self._waiting.discard(public_id)
                        await asyncio.to_thread(svc.set_status, public_id, "running")
                    return True
                if public_id not in self._waiting:
                    self._waiting.add(public_id)
                    await asyncio.to_thread(svc.set_status, public_id, "waiting_window")
                await asyncio.sleep(WINDOW_POLL_SECONDS)

    async def _run_target(self, public_id: str, job_id: int, target: dict[str, Any],
                          node_semaphores: dict[str, asyncio.Semaphore]) -> None:
        node = target.get("fiber_node") or ""
        node_semaphore = node_semaphores.setdefault(node, asyncio.Semaphore(NODE_CONCURRENCY))
        try:
            while True:
                if not await self._wait_for_window(public_id, job_id):  # holds no slot while waiting
                    return
                async with node_semaphore, self._total:  # type: ignore[union-attr]
                    if await self._window_open(job_id) is not True:
                        continue  # the window closed (or the job was cancelled) while queued for a slot
                    try:
                        await asyncio.to_thread(svc.mark_target, target["id"], "running")
                        record, error = await self._collect(public_id, job_id, target)
                        await asyncio.to_thread(svc.write_record, public_id, record)
                        await asyncio.to_thread(svc.mark_target, target["id"], "failed" if error else "complete", error)
                    except Exception as exc:
                        logger.exception("Signal-quality target %s failed", target.get("mac"))
                        await asyncio.to_thread(svc.mark_target, target["id"], "failed", f"Collection error: {exc}")
                    return
        finally:
            await asyncio.to_thread(svc.refresh_counts, job_id)

    # ── Per-modem collection ──────────────────────────────────────────────
    async def _walk(self, ip: str, oids: list[str], raw: list[str] | None = None,
                    overall: int = 90) -> tuple[dict[str, Any], dict[str, str]]:
        manager = get_agent_manager()
        if manager is None:
            raise RuntimeError("Agent manager unavailable")
        params = {
            "ip": ip, "oids": list(oids), "target_role": "cm", "timeout": 5,
            "max_repetitions": 25, "overall_timeout": overall,
            "raw_octet_oids": [o for o in (raw or []) if o in oids],
        }
        deadline = time.monotonic() + 300
        while True:
            agent_id = manager.get_agent_id_for_capability("cm_reachable", priority="bulk", warn_if_unavailable=False)
            if agent_id:
                try:
                    task_id = await manager.send_task(agent_id, "snmp_parallel_walk", params,
                                                      timeout=overall + 30, priority="bulk")
                    break
                except AgentCapacityError:
                    pass
            if time.monotonic() > deadline:
                raise RuntimeError("No cm_reachable agent with free bulk capacity")
            await asyncio.sleep(2)
        response = await manager.wait_for_task_async(task_id, timeout=overall + 30)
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

    async def _capture(self, public_id: str, kind: str, mac: str, ip: str,
                       record: dict[str, Any]) -> dict[str, Any]:
        if not await asyncio.to_thread(svc.disk_ok):
            return {"status": "failed", "error": "Insufficient free disk space", "rows": []}
        path, fmt = CAPTURES[kind]
        try:
            async with self._captures:  # type: ignore[union-attr]
                status, body = await asyncio.to_thread(_post_capture, path, capture_payload(kind, mac, ip))
        except Exception as exc:
            return {"status": "failed", "error": f"Capture request failed: {exc}"[:300], "rows": []}
        extension = None
        if fmt == "archive":
            if body[:2] == b"PK":
                extension = "zip"
            elif body[:2] == b"\x1f\x8b":
                extension = "tar.gz"
        else:
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("status") == 0 and data.get("data"):
                extension = "json"
        if extension is None:
            return {"status": "failed", "error": _error_text(body, status), "rows": []}
        relative = await asyncio.to_thread(svc.save_capture, public_id, mac, kind, extension, body)
        record["files"].append({"kind": kind, "path": relative, "ext": extension})
        return {"status": "ok", "error": None, "rows": []}

    async def _collect(self, public_id: str, job_id: int, target: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        mac, ip = target["mac"], target.get("modem_ip")
        record: dict[str, Any] = {
            "mac": mac, "cmts": target.get("cmts"), "fiber_node": target.get("fiber_node"), "modem_ip": ip,
            "collected_at": datetime.now(timezone.utc).isoformat(), "identity": None,
            "measurements": {}, "files": [],
        }
        measurements = record["measurements"]
        if not ip:
            return record, "No modem IP address in inventory"

        try:
            probe, probe_errors = await self._walk(ip, c.GROUP_PROBE, c.RAW_OCTET_OIDS, overall=30)
        except Exception as exc:
            return record, f"Probe failed: {exc}"[:500]
        if not c.table1(probe, c.OID_IF_PHYS_ADDRESS):
            detail = c.errors_for(probe_errors, c.GROUP_PROBE)
            return record, f"Modem did not answer SNMP{f' ({detail})' if detail else ''}"[:500]
        record["identity"] = c.identity_state(probe, mac)
        if record["identity"] == "mismatch":
            return record, "Identity mismatch: the inventory IP answers as a different modem"

        async def group(oids: list[str]) -> tuple[dict[str, Any] | None, str | None]:
            """Return (results, error). `error` is a failure or a partial-walk warning."""
            try:
                results, errors = await self._walk(ip, oids, c.RAW_OCTET_OIDS)
            except Exception as exc:
                return None, str(exc)[:300]
            return results, c.errors_for(errors, oids)

        def failed(error: str | None) -> dict[str, Any]:
            return {"status": "failed", "error": error, "rows": []}

        results, error = await group(c.GROUP_DS_SCQAM)
        measurements["ds_scqam"] = failed(error) if results is None else c.measurement(c.parse_ds_scqam(results), error)

        results, error = await group(c.GROUP_DS_OFDM)
        if results is None:
            measurements["ds_ofdm_power"] = measurements["ds_ofdm_rxmer"] = failed(error)
        else:
            power_rows, rxmer_rows = c.parse_ds_ofdm(results)
            measurements["ds_ofdm_power"] = c.measurement(power_rows, error)
            measurements["ds_ofdm_rxmer"] = c.measurement(rxmer_rows, error)

        us_channel_ids: dict[int, int | None] = {}
        results, error = await group(c.GROUP_US_SCQAM)
        if results is None:
            measurements["us_scqam"] = failed(error)
        else:
            rows = c.parse_us_scqam(results)
            us_channel_ids.update({r["ifindex"]: r["channel_id"] for r in rows})
            measurements["us_scqam"] = c.measurement(rows, error)

        results, error = await group(c.GROUP_US_OFDMA)
        if results is None:
            measurements["us_ofdma"] = failed(error)
        else:
            rows = c.parse_us_ofdma(results)
            us_channel_ids.update({r["ifindex"]: r["channel_id"] for r in rows})
            measurements["us_ofdma"] = c.measurement(rows, error)

        results, error = await group(c.GROUP_EQUALIZER)
        measurements["us_equalizer"] = (
            failed(error) if results is None
            else c.measurement(c.parse_equalizer(results, us_channel_ids), error)
        )

        if all(item["status"] == "failed" for item in measurements.values()):
            return record, "All SNMP measurements failed"

        flags = await asyncio.to_thread(svc.job_flags, job_id)
        if svc._json(flags.get("options_json")).get("include_captures", True):
            def known_absent(name: str) -> bool:
                item = measurements.get(name) or {}
                return item.get("status") in ("ok", "partial") and not item.get("rows")

            plan = [
                ("fbc", None),
                ("ds_rxmer_capture", "No OFDM downstream channels on this modem"
                 if known_absent("ds_ofdm_power") and known_absent("ds_ofdm_rxmer") else None),
                ("us_preeq_capture", "No OFDMA upstream channels on this modem" if known_absent("us_ofdma") else None),
            ]
            for kind, skip_reason in plan:
                if await asyncio.to_thread(svc.cancelled, job_id):
                    break
                if skip_reason:
                    measurements[kind] = {"status": "skipped", "error": skip_reason, "rows": []}
                else:
                    measurements[kind] = await self._capture(public_id, kind, mac, ip, record)
        return record, None


signal_quality_worker = SignalQualityWorker()
