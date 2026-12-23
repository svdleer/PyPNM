from __future__ import annotations

import asyncio
import base64

import pytest

from pypnm.api.routes.dynamic_iuc import service as svc
from pypnm.api.routes.dynamic_iuc.service import (
    MER_COLUMN,
    SCHED_ENTRY,
    DynamicIucService,
    decode_bitload,
    is_supported_cmts,
    parse_mer,
    parse_scheduler,
    shape_channel,
)

IFX = 16000344


@pytest.mark.parametrize("name,expected", [
    ("WP-LC0113-CCAP101", True),
    ("AH-LC0100-CCAPV001", True),
    ("MND-RC0001-CCAPV002", True),
    ("mnd-gt0002-ccapv003", True),
    ("DDT-LC0119-CCAP001", False),   # E6000
    ("ZL-RC0001-CCAP002", False),    # E6000
    ("VENL-RC0003-CCAP003", False),
    ("MND-GT0002-CCAP201", False),   # cBR-8
    ("", False),
    (None, False),
])
def test_supported_cmts_hostnames(name, expected):
    assert is_supported_cmts(name) is expected


@pytest.mark.parametrize("raw,expected", [
    ("3130323471616d", ("1024qam", 10)),   # real value from a Casa vCCAP: ASCII "1024qam"
    ("35313271616d", ("512qam", 9)),
    ("363471616d", ("64qam", 6)),
    ("1024QAM", ("1024qam", 10)),
    ("qpsk", ("qpsk", 2)),
    ("", (None, None)),
    (None, (None, None)),
    ("3130323471616d00", ("3130323471616d00", None)),   # not printable text -> kept, no bits
    ("100qam", ("100qam", None)),                       # not a power of two
])
def test_decode_bitload(raw, expected):
    assert decode_bitload(raw) == expected


def test_parse_mer_scales_tenth_db_and_ignores_foreign_rows():
    rows = [
        {"oid": f"{MER_COLUMN}.{IFX}.1", "value": 385},
        {"oid": f".{MER_COLUMN}.{IFX}.2", "value": "372"},
        {"oid": f"{MER_COLUMN}.{IFX + 1}.1", "value": 100},   # other ifIndex
        {"oid": f"{MER_COLUMN}.{IFX}.3", "value": "n/a"},      # not a number
    ]
    assert parse_mer(rows, IFX) == {1: 38.5, 2: 37.2}


def _sched_cols():
    return {
        2: [{"oid": f"{SCHED_ENTRY}.2.{IFX}.9.4", "value": "3130323471616d"},
            {"oid": f"{SCHED_ENTRY}.2.{IFX}.9.5", "value": "3130323471616d"}],
        3: [{"oid": f"{SCHED_ENTRY}.3.{IFX}.9.4", "value": 9}],
        4: [{"oid": f"{SCHED_ENTRY}.4.{IFX}.9.4", "value": "3130323471616d"},
            {"oid": f"{SCHED_ENTRY}.4.{IFX}.9.5", "value": "35313271616d"}],   # lowered to 512qam on slot 5
        5: [{"oid": f"{SCHED_ENTRY}.5.{IFX}.9.4", "value": 951}],
        6: [{"oid": f"{SCHED_ENTRY}.6.{IFX}.9.5", "value": 12}],
        7: [{"oid": f"{SCHED_ENTRY}.7.{IFX}.9.4", "value": 401},
            {"oid": f"{SCHED_ENTRY}.7.{IFX}.10.1", "value": 390}],
    }


def test_parse_scheduler_groups_by_iuc_and_mini_slot():
    out = parse_scheduler(_sched_cols(), IFX)
    assert out[9][4] == {"config_bitload": "3130323471616d", "act_iuc": 9, "act_bitload": "3130323471616d",
                         "cfec": 95.1, "mer": 40.1}
    assert out[9][5]["ufec"] == 1.2
    assert out[10][1] == {"mer": 39.0}


def test_shape_channel_builds_aligned_arrays_and_detects_dynamic_changes():
    scheduler = parse_scheduler(_sched_cols(), IFX)
    mer = {4: 40.0, 5: 31.5, 6: 44.0}
    geometry = {"lower_hz": 10_000_000, "upper_hz": 40_000_000}
    ch = shape_channel(IFX, "OFDMA Upstream 1/11.0", mer, scheduler, geometry)

    assert ch["mini_slots"] == [1, 4, 5, 6]
    assert ch["mer_db"] == [None, 40.0, 31.5, 44.0]
    nine = next(i for i in ch["iucs"] if i["iuc_id"] == 9)
    assert nine["act_mod"] == [None, "1024qam", "512qam", None]
    assert nine["act_bits"] == [None, 10, 9, None]
    assert nine["changed"] == [False, False, True, False] and nine["changed_count"] == 1
    assert ch["summary"]["changed_mini_slots"] == 1
    assert ch["summary"]["mer_min"] == 31.5 and ch["summary"]["mer_worst_mini_slot"] == 5
    assert ch["summary"]["ufec_max"] == 1.2
    # 4 mini-slots spread evenly over 30 MHz starting at 10 MHz
    assert ch["freq_mhz"] == [13.75, 21.25, 28.75, 36.25]


def test_shape_channel_without_geometry_has_no_frequency_axis():
    ch = shape_channel(1, None, {0: 30.0}, {}, None)
    assert ch["freq_mhz"] is None and ch["summary"]["mini_slots"] == 1


def test_plot_renders_a_png():
    scheduler = parse_scheduler(_sched_cols(), IFX)
    ch = shape_channel(IFX, "x", {4: 40.0, 5: 31.5, 6: 44.0}, scheduler, {"lower_hz": 10_000_000, "upper_hz": 40_000_000})
    from pypnm.api.routes.dynamic_iuc.plot import render_channel_png
    png = base64.b64decode(render_channel_png(ch, {"cmts": "X-CCAPV001", "mac": "aa", "fetched_at": "now"}))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 20_000


def test_unsupported_cmts_is_refused_before_any_snmp(monkeypatch):
    service = DynamicIucService()
    monkeypatch.setattr(DynamicIucService, "resolve_modem",
                        staticmethod(lambda mac: {"mac_address": mac, "cmts": "DDT-LC0119-CCAP001", "cmts_ip": "10.0.0.1"}))

    async def boom(*a, **k):
        raise AssertionError("must not query the CMTS")

    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(boom))
    result = asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))
    assert result["success"] is False and result["status"] == 400
    assert "Casa" in result["error"]


def test_snapshot_reads_each_channel_and_survives_one_failure(monkeypatch):
    service = DynamicIucService()
    modem = {"mac_address": "aa:bb:cc:dd:ee:ff", "cmts": "WP-LC0113-CCAP101", "cmts_ip": "10.0.0.2",
             "vendor": "X", "model": "Y", "upstream_interface": "OFDMA Upstream 1/11.0"}
    monkeypatch.setattr(DynamicIucService, "resolve_modem", staticmethod(lambda mac: modem))

    async def channels(self, m):
        return [{"ifindex": 1, "description": "a"}, {"ifindex": 2, "description": "b"}]

    async def walk(cmts_ip, oids, raw, **kw):
        if f"{MER_COLUMN}.2" in oids:
            raise RuntimeError("agent timeout")
        return {f"{MER_COLUMN}.1": [{"oid": f"{MER_COLUMN}.1.7", "value": 400}]}, {}

    async def no_geometry(self, cmts_ip, ifindex):
        return None

    monkeypatch.setattr(DynamicIucService, "resolve_ofdma_channels", channels)
    monkeypatch.setattr(DynamicIucService, "_channel_geometry", no_geometry)
    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(walk))
    result = asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))
    assert result["success"] is True and result["cmts"] == "WP-LC0113-CCAP101"
    first, second = result["channels"]
    assert first["mini_slots"] == [7] and first["mer_db"] == [40.0] and first["has_data"] is True
    assert "error" in second and second["has_data"] is False


def test_empty_channel_reports_which_ifindexes_have_data(monkeypatch):
    service = DynamicIucService()

    async def walk(cmts_ip, oids, raw, **kw):
        if MER_COLUMN in oids:  # overview walk (table roots)
            return {MER_COLUMN: [{"oid": f"{MER_COLUMN}.77.1", "value": 1}, {"oid": f"{MER_COLUMN}.77.2", "value": 2},
                                 {"oid": f"{MER_COLUMN}.88.1", "value": 3}],
                    f"{SCHED_ENTRY}.7": []}, {}
        return {}, {}

    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(walk))
    data = asyncio.run(service.read_channel("10.0.0.9", {"ifindex": 5, "description": None}))
    assert data["has_data"] is False and data["mini_slots"] == [] and data["iucs"] == []
    assert data["table_overview"]["mer_ifindexes"] == {"77": 2, "88": 1}


def test_refresh_burst_is_served_from_cache(monkeypatch):
    service = DynamicIucService()
    calls = []

    async def walk(cmts_ip, oids, raw, **kw):
        calls.append(1)
        return {f"{MER_COLUMN}.5": [{"oid": f"{MER_COLUMN}.5.1", "value": 300}]}, {}

    async def no_geometry(self, cmts_ip, ifindex):
        return None

    monkeypatch.setattr(DynamicIucService, "_channel_geometry", no_geometry)
    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(walk))
    channel = {"ifindex": 5, "description": None}
    asyncio.run(service.read_channel("10.0.0.3", channel))
    again = asyncio.run(service.read_channel("10.0.0.3", channel))
    assert len(calls) == 1 and again["cached"] is True
    assert svc.MIN_REFRESH_S > 0


def test_plot_renders_a_channel_without_any_impairment():
    """Flat MER, no dynamic changes, no FEC errors: the render explains it instead of showing empty panels."""
    ah = lambda text: text.encode().hex()  # noqa: E731
    mer = {i: 44.0 + (i % 3) * 0.1 for i in range(40)}
    sched = {9: {i: {"config_bitload": ah("1024qam"), "act_iuc": 9, "act_bitload": ah("1024qam"),
                     "cfec": 0.0, "ufec": 0.0, "mer": 53.7} for i in range(40)}}
    ch = shape_channel(IFX, "flat", mer, sched, {"lower_hz": 10_000_000, "upper_hz": 40_000_000})
    assert ch["summary"]["changed_mini_slots"] == 0 and ch["summary"]["ufec_max"] == 0.0
    from pypnm.api.routes.dynamic_iuc.plot import render_channel_png
    png = base64.b64decode(render_channel_png(ch, {"cmts": "X-CCAPV001", "mac": "aa", "fetched_at": "now"}))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 20_000
