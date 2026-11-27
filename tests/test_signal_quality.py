from __future__ import annotations

import csv
import io
import json
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pypnm.api.routes.signal_quality import collect as c
from pypnm.api.routes.signal_quality import worker as worker_module
from pypnm.api.routes.signal_quality.package import build_package
from pypnm.api.routes.signal_quality.schema import SqPlanRequest
from pypnm.api.routes.signal_quality.service import SignalQualityService


def walk(base: str, rows: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {base: [{"oid": f"{base}.{suffix}", "value": value} for suffix, value in rows.items()]}


def merge(*parts: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for part in parts:
        out.update(part)
    return out


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 27, hour, minute).astimezone()


# ── Window logic ───────────────────────────────────────────────────────────
def test_window_inside_and_outside() -> None:
    assert c.in_window("01:00", "06:00", at(1, 0))
    assert c.in_window("01:00", "06:00", at(5, 59))
    assert not c.in_window("01:00", "06:00", at(6, 0))
    assert not c.in_window("01:00", "06:00", at(0, 59))


def test_window_wrapping_midnight() -> None:
    assert c.in_window("22:00", "04:00", at(23, 30))
    assert c.in_window("22:00", "04:00", at(3, 59))
    assert not c.in_window("22:00", "04:00", at(12, 0))


def test_next_window_open() -> None:
    now = at(12, 0)
    opening = c.next_window_open("01:00", "06:00", now)
    assert (opening.hour, opening.minute) == (1, 0)
    assert opening.date() > now.date()
    assert c.next_window_open("01:00", "06:00", at(2, 0)) == at(2, 0)
    assert c.next_window_open("13:00", "15:00", now).date() == now.date()


def test_window_validation() -> None:
    c.validate_window("01:00", "06:00")
    with pytest.raises(ValueError):
        c.validate_window("03:00", "03:00")
    with pytest.raises(ValueError):
        c.minutes_of_day("25:00")


# ── Parsers and units ──────────────────────────────────────────────────────
def test_downstream_scqam_units() -> None:
    results = merge(
        walk(c.OID_DS_ID, {"3": 1, "4": 2}),
        walk(c.OID_DS_FREQ, {"3": 387000000, "4": 393000000}),
        walk(c.OID_DS_POWER, {"3": 52, "4": -10}),
        walk(c.OID_DS_SNR, {"3": 380, "4": 371}),
    )
    rows = c.parse_ds_scqam(results)
    assert rows[0] == {"ifindex": 3, "channel_id": 1, "frequency_hz": 387000000,
                       "rx_power_dbmv": 5.2, "snr_db": 38.0}
    assert rows[1]["rx_power_dbmv"] == -1.0 and rows[1]["snr_db"] == 37.1


def test_downstream_ofdm_power_and_rxmer() -> None:
    results = merge(
        walk(c.OID_OFDM_CHAN_ID, {"10": 193}),
        walk(c.OID_OFDM_CENTER, {"10.0": 300000000, "10.1": 306000000}),
        walk(c.OID_OFDM_POWER, {"10.0": 25, "10.1": -30}),
        walk(c.OID_OFDM_RXMER_MEAN, {"10": 4150}),
    )
    power, rxmer = c.parse_ds_ofdm(results)
    assert [(r["band_index"], r["is_plc"], r["rx_power_dbmv"]) for r in power] == [(0, True, 2.5), (1, False, -3.0)]
    assert all(r["channel_id"] == 193 for r in power)
    assert rxmer == [{"ifindex": 10, "channel_id": 193, "rxmer_mean_db": 41.5}]


def test_upstream_scqam_is_modem_scoped_and_quarter_db() -> None:
    results = merge(
        walk(c.OID_US_STATUS, {"20": 1, "21": 1}),
        walk(c.OID_US_ID, {"20": 1, "21": 2, "99": 9}),  # 99 belongs to another modem
        walk(c.OID_US_FREQ, {"20": 21600000, "21": 28000000}),
        walk(c.OID_US_WIDTH, {"20": 6400000, "21": 6400000}),
        walk(c.OID_US_TXPSD, {"20": 140}),
    )
    rows = c.parse_us_scqam(results)
    assert [r["ifindex"] for r in rows] == [20, 21]
    assert rows[0]["tx_psd_dbmv"] == 35.0 and rows[1]["tx_psd_dbmv"] is None


def test_upstream_ofdma_is_modem_scoped_and_quarter_db() -> None:
    results = merge(
        walk(c.OID_OFDMA_STATUS, {"30": 1}),
        walk(c.OID_OFDMA_ID, {"30": 5, "77": 6}),
        walk(c.OID_OFDMA_TXPOWER, {"30": 162}),
        walk(c.OID_OFDMA_ZERO, {"30": 29600000}),
        walk(c.OID_OFDMA_ACTIVE, {"30": 1900}),
    )
    rows = c.parse_us_ofdma(results)
    assert rows == [{"ifindex": 30, "channel_id": 5, "subcarrier_zero_freq_hz": 29600000,
                     "num_active_subcarriers": 1900, "tx_power_dbmv": 40.5}]


def test_equalizer_rows_carry_channel_id_and_source() -> None:
    results = merge(
        walk(c.OID_EQ_US3, {"20": "01 02 AB", "21": ""}),
        walk(c.OID_EQ_ATDMA, {"1": "ff00"}),
    )
    rows = c.parse_equalizer(results, {20: 1})
    assert rows[0] == {"source": "docsIf3CmStatusUsEqData", "ifindex": 20, "channel_id": 1,
                       "length_bytes": 3, "data_hex": "0102ab"}
    assert [r["source"] for r in rows] == ["docsIf3CmStatusUsEqData", "docsIfCmStatusEqualizationData"]


def test_identity_check() -> None:
    results = walk(c.OID_IF_PHYS_ADDRESS, {"1": "", "2": "ac22053a0c00", "3": "ac22053a0c01"})
    assert c.identity_state(results, "AC:22:05:3A:0C:00") == "match"
    assert c.identity_state(results, "aa:bb:cc:dd:ee:ff") == "mismatch"
    assert c.identity_state(walk(c.OID_IF_PHYS_ADDRESS, {"1": "abc"}), "aa:bb:cc:dd:ee:ff") == "unverified"


def test_measurement_status() -> None:
    assert c.measurement([], "boom")["status"] == "failed"
    assert c.measurement([{"x": 1}], "late")["status"] == "partial"
    assert c.measurement([], None)["status"] == "ok"
    assert c.errors_for({"a": "t/o"}, ["a", "b"]) == "a: t/o"


# ── Package ────────────────────────────────────────────────────────────────
def record(mac: str, node: str, **extra: Any) -> dict[str, Any]:
    base = {
        "mac": mac, "cmts": "ccap1", "fiber_node": node, "modem_ip": "10.0.0.1",
        "collected_at": "2026-11-27T02:00:00+00:00", "identity": "match", "files": [],
        "measurements": {
            "ds_scqam": {"status": "ok", "error": None, "rows": [
                {"ifindex": 3, "channel_id": 1, "frequency_hz": 387000000, "rx_power_dbmv": 5.2, "snr_db": 38.0}]},
            "us_scqam": {"status": "ok", "error": None, "rows": [
                {"ifindex": 20, "channel_id": 1, "frequency_hz": 21600000, "width_hz": 6400000, "tx_psd_dbmv": 35.0}]},
            "us_ofdma": {"status": "ok", "error": None, "rows": [
                {"ifindex": 30, "channel_id": 5, "subcarrier_zero_freq_hz": 29600000,
                 "num_active_subcarriers": 1900, "tx_power_dbmv": 40.5}]},
            "ds_ofdm_rxmer": {"status": "failed", "error": "timeout", "rows": []},
        },
    }
    base.update(extra)
    return base


def read_csv(archive: zipfile.ZipFile, name: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(archive.read(name).decode("utf-8"))))


def make_job(tmp_path: Path) -> tuple[Path, list[dict[str, Any]]]:
    job = tmp_path / "job"
    spool = job / "targets"
    spool.mkdir(parents=True)
    (job / "captures").mkdir()

    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("plots/rxmer_ch193.png", b"png-bytes")
        z.writestr("aabbccddeeff_already_prefixed.csv", b"a,b")
    (job / "captures" / "rxmer.zip").write_bytes(inner.getvalue())

    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w:gz") as t:
        data = b"coeffs"
        info = tarfile.TarInfo("preeq/coeffs.csv")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    (job / "captures" / "preeq.tar.gz").write_bytes(tar_bytes.getvalue())
    (job / "captures" / "fbc.json").write_bytes(b'{"status": 0}')

    (spool / "bbbbbbbbbbbb.json").write_text(json.dumps(record("bb:bb:bb:bb:bb:bb", "FN2")))
    (spool / "aabbccddeeff.json").write_text(json.dumps(record(
        "aa:bb:cc:dd:ee:ff", "FN1", files=[
            {"kind": "ds_rxmer_capture", "path": "captures/rxmer.zip", "ext": "zip"},
            {"kind": "us_preeq_capture", "path": "captures/preeq.tar.gz", "ext": "tar.gz"},
            {"kind": "fbc", "path": "captures/fbc.json", "ext": "json"},
            {"kind": "evil", "path": "../../etc/passwd", "ext": "bin"},
        ])))
    targets = [
        {"mac": "bb:bb:bb:bb:bb:bb", "cmts": "ccap1", "fiber_node": "FN2", "state": "complete", "error_text": None},
        {"mac": "aa:bb:cc:dd:ee:ff", "cmts": "ccap1", "fiber_node": "FN1", "state": "complete", "error_text": None},
        {"mac": "cc:cc:cc:cc:cc:cc", "cmts": "ccap1", "fiber_node": "FN1", "state": "failed", "error_text": "No modem IP"},
    ]
    return job, targets


def test_package_layout_sorting_and_mac_filenames(tmp_path: Path) -> None:
    job, targets = make_job(tmp_path)
    path, size = build_package(job, "11111111-2222-3333-4444-555555555555",
                               {"scope": {"type": "cmts", "cmts": "ccap1"}, "window_start": "01:00",
                                "window_end": "06:00", "override_window": False}, targets,
                               now=lambda: datetime(2026, 11, 27, 3, tzinfo=timezone.utc))
    assert path.name == "signal_quality_11111111_20261127T030000Z.zip" and size == path.stat().st_size
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        for expected in ("manifest.json", "capture_status.csv", "ds_scqam.csv", "ds_ofdm_power.csv",
                         "ds_ofdm_rxmer.csv", "us_scqam_tx.csv", "us_ofdma_tx.csv", "us_equalizer.csv",
                         "us_channel_plan.csv"):
            assert expected in names
        assert [r["mac"] for r in read_csv(z, "ds_scqam.csv")] == ["aa:bb:cc:dd:ee:ff", "bb:bb:bb:bb:bb:bb"]
        assert read_csv(z, "ds_scqam.csv")[0]["rx_power_dbmv"] == "5.2"
        assert read_csv(z, "ds_ofdm_rxmer.csv") == []  # failed measurement contributes no rows

        # PNM files: MAC in every file name, no double prefix, traversal ignored.
        assert "pnm/ds_rxmer_capture/aabbccddeeff_rxmer_ch193.png" in names
        assert "pnm/ds_rxmer_capture/aabbccddeeff_already_prefixed.csv" in names
        assert "pnm/us_preeq_capture/aabbccddeeff_coeffs.csv" in names
        assert "pnm/fbc/aabbccddeeff_fbc.json" in names
        assert not any("evil" in n or "passwd" in n for n in names)

        # The channel plan is aggregated per fiber node: FN1 and FN2 each saw one modem.
        plan = read_csv(z, "us_channel_plan.csv")
        assert {(p["fiber_node"], p["channel_type"], p["channel_id"], p["modems_observed"]) for p in plan} == {
            ("FN1", "SC-QAM", "1", "1"), ("FN1", "OFDMA", "5", "1"),
            ("FN2", "SC-QAM", "1", "1"), ("FN2", "OFDMA", "5", "1")}

        status = read_csv(z, "capture_status.csv")
        assert [r["mac"] for r in status if r["measurement"] == "(target)"] == [
            "aa:bb:cc:dd:ee:ff", "bb:bb:bb:bb:bb:bb", "cc:cc:cc:cc:cc:cc"]
        failed = [r for r in status if r["mac"] == "cc:cc:cc:cc:cc:cc"][0]
        assert failed["status"] == "failed" and failed["error"] == "No modem IP"
        assert any(r["measurement"] == "ds_ofdm_rxmer" and r["error"] == "timeout" for r in status)

        manifest = json.loads(z.read("manifest.json"))
        assert manifest["targets"] == {"total": 3, "complete": 2, "failed": 1, "other": 0}
        assert manifest["pnm_files"] == 4


def test_channel_plan_counts_modems_sharing_a_fiber_node(tmp_path: Path) -> None:
    job = tmp_path / "job"
    spool = job / "targets"
    spool.mkdir(parents=True)
    for mac in ("aa:aa:aa:aa:aa:01", "aa:aa:aa:aa:aa:02", "aa:aa:aa:aa:aa:03"):
        (spool / f"{c.mac_clean(mac)}.json").write_text(json.dumps(record(mac, "FN1")))
    targets = [{"mac": m, "cmts": "ccap1", "fiber_node": "FN1", "state": "complete", "error_text": None}
               for m in ("aa:aa:aa:aa:aa:01", "aa:aa:aa:aa:aa:02", "aa:aa:aa:aa:aa:03")]
    path, _ = build_package(job, "11111111-2222-3333-4444-555555555555", {}, targets)
    with zipfile.ZipFile(path) as z:
        plan = read_csv(z, "us_channel_plan.csv")
    assert {(p["channel_type"], p["modems_observed"]) for p in plan} == {("SC-QAM", "3"), ("OFDMA", "3")}


def test_rebuild_replaces_previous_package(tmp_path: Path) -> None:
    job, targets = make_job(tmp_path)
    meta = {"scope": {}, "window_start": "01:00", "window_end": "06:00", "override_window": False}
    first, _ = build_package(job, "11111111-2222-3333-4444-555555555555", meta, targets,
                             now=lambda: datetime(2026, 11, 27, 3, tzinfo=timezone.utc))
    second, _ = build_package(job, "11111111-2222-3333-4444-555555555555", meta, targets,
                              now=lambda: datetime(2026, 11, 27, 4, tzinfo=timezone.utc))
    assert not first.exists() and second.exists()
    assert not list(job.glob("*.part"))


# ── Schema and service validation ──────────────────────────────────────────
def test_plan_request_validates_window_format() -> None:
    SqPlanRequest(scope={"type": "cmts", "cmts": "x"}, confirmation_password="p")
    with pytest.raises(ValidationError):
        SqPlanRequest(scope={}, window_start="25:00", confirmation_password="p")
    with pytest.raises(ValidationError):
        SqPlanRequest(scope={}, confirmation_password="")


def test_password_gate_matches_bulk_cm() -> None:
    assert SignalQualityService.password_valid("kensentme")
    assert not SignalQualityService.password_valid("nope")


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SignalQualityService:
    svc = SignalQualityService()
    svc.base_dir = tmp_path
    monkeypatch.setattr(svc, "ensure_schema", lambda: None)
    return svc


@pytest.mark.parametrize("payload,message", [
    ({"scope": {"type": "single", "mac": "aa"}}, "per CMTS or per fiber node"),
    ({"scope": {"type": "cmts", "cmts": ""}}, "CMTS is required"),
    ({"scope": {"type": "cmts", "cmts": ["a", "b"]}}, "exactly one CMTS"),
    ({"scope": {"type": "fiber_node", "cmts": "a", "fiber_nodes": []}}, "at least one fiber node"),
    ({"scope": {"type": "cmts", "cmts": "a"}, "window_start": "03:00", "window_end": "03:00"}, "must differ"),
])
def test_plan_rejects_invalid_input(service: SignalQualityService, payload: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        service.create_plan(payload)


def test_options_do_not_depend_on_the_cm_reset_schema(service: SignalQualityService,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Lab regression: cm_reset tables cannot be created there, so options must not need them."""
    from pypnm.api.routes.signal_quality import service as service_module

    def broken_schema() -> None:
        raise RuntimeError("cm_reset schema must not be touched")

    reset = service_module.cm_reset_service
    monkeypatch.setattr(reset, "ensure_schema", broken_schema)
    monkeypatch.setattr(reset, "get_cmts_options", lambda: ["ccap1", "ccap2"])
    monkeypatch.setattr(reset, "get_fiber_node_options", lambda cmts: [f"{cmts}-FN1"])
    assert service.options_cmts() == ["ccap1", "ccap2"]
    assert service.options_fiber_nodes("ccap1") == ["ccap1-FN1"]


def test_job_dir_rejects_non_uuid(service: SignalQualityService) -> None:
    with pytest.raises(ValueError):
        service.job_dir("../../etc")


def test_record_spool_and_capture_paths_stay_inside_job_dir(service: SignalQualityService) -> None:
    public_id = "11111111-2222-3333-4444-555555555555"
    service.write_record(public_id, {"mac": "AA:BB:CC:DD:EE:FF", "measurements": {}})
    assert (service.job_dir(public_id) / "targets" / "aabbccddeeff.json").is_file()
    relative = service.save_capture(public_id, "AA:BB:CC:DD:EE:FF", "fbc", "json", b"{}")
    assert relative == "captures/aabbccddeeff/fbc.json"


# ── Worker: payloads and agent-response handling ───────────────────────────
def test_capture_payloads_delegate_tftp_and_community() -> None:
    for kind in worker_module.CAPTURES:
        payload = worker_module.capture_payload(kind, "aa:bb:cc:dd:ee:ff", "10.0.0.1")
        modem = payload["cable_modem"]
        assert modem["pnm_parameters"]["tftp"] == {"ipv4": None, "ipv6": None}
        (snmp,) = modem["snmp"].values()
        assert snmp == {"community": None}
    fbc = worker_module.capture_payload("fbc", "aa:bb:cc:dd:ee:ff", "10.0.0.1")
    assert fbc["analysis"]["output"]["type"] == "json"
    assert fbc["capture_parameters"]["first_segment_center_freq"] == 108_000_000
    assert fbc["capture_parameters"]["last_segment_center_freq"] == 1_850_000_000
    assert worker_module.capture_payload("ds_rxmer_capture", "a", "b")["analysis"]["output"]["type"] == "archive"
    assert worker_module.capture_payload("us_preeq_capture", "a", "b")["cable_modem"]["pnm_parameters"]["capture"] == {"channel_ids": []}


def test_error_text_prefers_message() -> None:
    assert worker_module._error_text(b'{"message": "Modem not reachable"}', 200) == "Modem not reachable"
    assert worker_module._error_text(b"<html>", 502) == "HTTP 502"


class FakeManager:
    def __init__(self, response: Any, agent_ids: list[str | None] | None = None) -> None:
        self.response = response
        self.agent_ids = list(agent_ids or ["cm-agent-1"])
        self.sent: list[dict[str, Any]] = []

    def get_agent_id_for_capability(self, capability: str, **kwargs: Any) -> str | None:
        assert capability == "cm_reachable" and kwargs.get("priority") == "bulk"
        return self.agent_ids.pop(0) if len(self.agent_ids) > 1 else self.agent_ids[0]

    async def send_task(self, agent_id: str, command: str, params: dict[str, Any], **kwargs: Any) -> str:
        self.sent.append({"agent": agent_id, "command": command, "params": params, **kwargs})
        return "task-1"

    async def wait_for_task_async(self, task_id: str, timeout: float = 0) -> Any:
        return self.response


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch):
    def install(response: Any, agent_ids: list[str | None] | None = None) -> FakeManager:
        manager = FakeManager(response, agent_ids)
        monkeypatch.setattr(worker_module, "get_agent_manager", lambda: manager)
        return manager
    return install


async def test_walk_uses_bulk_priority_and_returns_results(agent) -> None:
    manager = agent({"type": "response", "result": {"success": True, "results": {"x": []}, "errors": {"y": "t/o"}}})
    results, errors = await worker_module.SignalQualityWorker()._walk(
        "10.0.0.1", [c.OID_IF_PHYS_ADDRESS, c.OID_DS_ID], raw=c.RAW_OCTET_OIDS)
    assert results == {"x": []} and errors == {"y": "t/o"}
    sent = manager.sent[0]
    assert sent["command"] == "snmp_parallel_walk" and sent["priority"] == "bulk"
    assert sent["params"]["target_role"] == "cm" and "community" not in sent["params"]
    assert sent["params"]["raw_octet_oids"] == [c.OID_IF_PHYS_ADDRESS]
    assert sent["timeout"] == 120  # API wait must exceed the agent's overall budget (90s)


async def test_walk_treats_empty_result_without_errors_as_legitimately_empty(agent) -> None:
    agent({"type": "response", "result": {"success": False, "results": {}, "errors": {}}})
    assert await worker_module.SignalQualityWorker()._walk("10.0.0.1", [c.OID_DS_ID]) == ({}, {})


@pytest.mark.parametrize("response,message", [
    ({"success": False, "error": "Agent task timeout after 120s"}, "timeout"),
    ({"type": "error", "error": "No SNMP community configured"}, "community"),
    ({"type": "response", "result": {"success": False, "error": "pysnmp not available"}}, "pysnmp"),
    (None, "No response"),
])
async def test_walk_raises_on_agent_failures(agent, response: Any, message: str) -> None:
    agent(response)
    with pytest.raises(RuntimeError, match=message):
        await worker_module.SignalQualityWorker()._walk("10.0.0.1", [c.OID_DS_ID])


# ── Worker: per-modem collection ───────────────────────────────────────────
@pytest.fixture
def collector(monkeypatch: pytest.MonkeyPatch):
    svc = worker_module.svc
    monkeypatch.setattr(svc, "job_flags", lambda job_id: {"options_json": json.dumps({"include_captures": True})})
    monkeypatch.setattr(svc, "cancelled", lambda job_id: False)
    worker = worker_module.SignalQualityWorker()
    calls: list[str] = []

    def install(walks: dict[str, Any], captures: dict[str, dict[str, Any]] | None = None) -> worker_module.SignalQualityWorker:
        async def fake_walk(ip, oids, raw=None, overall=90):
            key = oids[0]
            calls.append(key)
            value = walks.get(key)
            if isinstance(value, Exception):
                raise value
            return value or ({}, {})

        async def fake_capture(public_id, kind, mac, ip, record):
            calls.append(kind)
            return (captures or {}).get(kind, {"status": "ok", "error": None, "rows": []})

        monkeypatch.setattr(worker, "_walk", fake_walk)
        monkeypatch.setattr(worker, "_capture", fake_capture)
        worker.calls = calls  # type: ignore[attr-defined]
        return worker
    return install


TARGET = {"id": 1, "mac": "ac:22:05:3a:0c:00", "modem_ip": "10.0.0.9", "cmts": "ccap1", "fiber_node": "FN1"}
PROBE_OK = (walk(c.OID_IF_PHYS_ADDRESS, {"2": "ac22053a0c00"}), {})


async def test_collect_fails_fast_without_ip(collector) -> None:
    worker = collector({})
    record, error = await worker._collect("p", 1, {**TARGET, "modem_ip": None})
    assert error == "No modem IP address in inventory" and worker.calls == []


async def test_collect_fails_fast_when_modem_silent(collector) -> None:
    worker = collector({c.OID_IF_PHYS_ADDRESS: ({}, {c.OID_IF_PHYS_ADDRESS: "No SNMP response"})})
    record, error = await worker._collect("p", 1, TARGET)
    assert "did not answer" in error and worker.calls == [c.OID_IF_PHYS_ADDRESS]


async def test_collect_rejects_identity_mismatch_before_any_measurement(collector) -> None:
    other = (walk(c.OID_IF_PHYS_ADDRESS, {"2": "ffffffffffff"}), {})
    worker = collector({c.OID_IF_PHYS_ADDRESS: other})
    record, error = await worker._collect("p", 1, TARGET)
    assert "Identity mismatch" in error and record["measurements"] == {} and worker.calls == [c.OID_IF_PHYS_ADDRESS]


async def test_collect_full_modem_runs_all_groups_then_captures(collector) -> None:
    ds = (merge(walk(c.OID_DS_POWER, {"3": 52}), walk(c.OID_DS_SNR, {"3": 380})), {})
    ofdm = (merge(walk(c.OID_OFDM_POWER, {"10.0": 25}), walk(c.OID_OFDM_CENTER, {"10.0": 300000000}),
                  walk(c.OID_OFDM_RXMER_MEAN, {"10": 4100})), {})
    scqam_us = (merge(walk(c.OID_US_ID, {"20": 1}), walk(c.OID_US_TXPSD, {"20": 140})), {})
    ofdma_us = (merge(walk(c.OID_OFDMA_ID, {"30": 5}), walk(c.OID_OFDMA_TXPOWER, {"30": 160})), {})
    eq = (walk(c.OID_EQ_US3, {"20": "aabb"}), {})
    worker = collector({
        c.OID_IF_PHYS_ADDRESS: PROBE_OK, c.OID_DS_ID: ds, c.OID_OFDM_CHAN_ID: ofdm,
        c.OID_US_STATUS: scqam_us, c.OID_OFDMA_STATUS: ofdma_us, c.OID_EQ_US3: eq,
    })
    record, error = await worker._collect("p", 1, TARGET)
    assert error is None and record["identity"] == "match"
    m = record["measurements"]
    assert m["ds_scqam"]["rows"][0]["rx_power_dbmv"] == 5.2
    assert m["us_scqam"]["rows"][0]["tx_psd_dbmv"] == 35.0
    assert m["us_ofdma"]["rows"][0]["tx_power_dbmv"] == 40.0
    assert m["us_equalizer"]["rows"][0]["channel_id"] in (1, 5, None)
    assert [k for k in worker.calls if k in worker_module.CAPTURES] == ["fbc", "ds_rxmer_capture", "us_preeq_capture"]
    assert all(m[k]["status"] == "ok" for k in worker_module.CAPTURES)


async def test_collect_skips_captures_for_channels_the_modem_lacks(collector) -> None:
    empty_ok = ({}, {})
    worker = collector({c.OID_IF_PHYS_ADDRESS: PROBE_OK,
                        c.OID_DS_ID: (walk(c.OID_DS_POWER, {"3": 52}), {})})
    record, error = await worker._collect("p", 1, TARGET)
    assert error is None
    assert record["measurements"]["ds_rxmer_capture"]["status"] == "skipped"
    assert record["measurements"]["us_preeq_capture"]["status"] == "skipped"
    assert record["measurements"]["fbc"]["status"] == "ok"
    assert "ds_rxmer_capture" not in worker.calls and "us_preeq_capture" not in worker.calls


async def test_collect_fails_when_every_snmp_group_fails(collector) -> None:
    boom = RuntimeError("agent gone")
    worker = collector({c.OID_IF_PHYS_ADDRESS: PROBE_OK, c.OID_DS_ID: boom, c.OID_OFDM_CHAN_ID: boom,
                        c.OID_US_STATUS: boom, c.OID_OFDMA_STATUS: boom, c.OID_EQ_US3: boom})
    record, error = await worker._collect("p", 1, TARGET)
    assert error == "All SNMP measurements failed"
    assert not any(k in worker.calls for k in worker_module.CAPTURES)


async def test_collect_respects_scalar_only_option(collector, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module.svc, "job_flags", lambda job_id: {"options_json": json.dumps({"include_captures": False})})
    worker = collector({c.OID_IF_PHYS_ADDRESS: PROBE_OK, c.OID_DS_ID: (walk(c.OID_DS_POWER, {"3": 52}), {})})
    record, error = await worker._collect("p", 1, TARGET)
    assert error is None and not any(k in worker.calls for k in worker_module.CAPTURES)
