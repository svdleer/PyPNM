from __future__ import annotations

import asyncio

import pytest

from pypnm.api.routes.dynamic_iuc import service as svc
from pypnm.api.routes.dynamic_iuc.service import (
    MER_COLUMN,
    SCHED_ENTRY,
    DynamicIucService,
    is_supported_cmts,
    parse_mer,
    parse_scheduler,
)

IFX = 16000344


@pytest.mark.parametrize("name,expected", [
    ("WP-LC0113-CCAP101", True),
    ("AH-LC0100-CCAPV001", True),
    ("MND-RC0001-CCAPV002", True),
    ("zl-rc0001-ccapv001", True),
    ("DDT-LC0119-CCAP001", False),   # E6000
    ("ZL-RC0001-CCAP002", False),    # E6000
    ("VENL-RC0003-CCAP003", False),
    ("MND-GT0002-CCAP201", False),   # cBR-8
    ("", False),
    (None, False),
])
def test_supported_cmts_hostnames(name, expected):
    assert is_supported_cmts(name) is expected


def test_parse_mer_scales_tenth_db_and_ignores_foreign_rows():
    rows = [
        {"oid": f"{MER_COLUMN}.{IFX}.1", "value": 385},
        {"oid": f".{MER_COLUMN}.{IFX}.2", "value": "372"},
        {"oid": f"{MER_COLUMN}.{IFX + 1}.1", "value": 100},   # other ifIndex
        {"oid": f"{MER_COLUMN}.{IFX}.3", "value": "n/a"},      # not a number
    ]
    assert parse_mer(rows, IFX) == {1: 38.5, 2: 37.2}


def test_parse_scheduler_groups_by_iuc_and_mini_slot():
    cols = {
        2: [{"oid": f"{SCHED_ENTRY}.2.{IFX}.9.4", "value": "0a0b"}],
        3: [{"oid": f"{SCHED_ENTRY}.3.{IFX}.9.4", "value": 13}],
        4: [{"oid": f"{SCHED_ENTRY}.4.{IFX}.9.4", "value": "0c0d"}],
        5: [{"oid": f"{SCHED_ENTRY}.5.{IFX}.9.4", "value": 951}],
        6: [{"oid": f"{SCHED_ENTRY}.6.{IFX}.9.4", "value": 12}],
        7: [{"oid": f"{SCHED_ENTRY}.7.{IFX}.9.4", "value": 401},
            {"oid": f"{SCHED_ENTRY}.7.{IFX}.10.1", "value": 390}],
    }
    out = parse_scheduler(cols, IFX)
    assert out[9][4] == {"config_bitload": "0a0b", "act_iuc": 13, "act_bitload": "0c0d",
                         "cfec": 95.1, "ufec": 1.2, "mer": 40.1}
    assert out[10][1] == {"mer": 39.0}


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

    monkeypatch.setattr(DynamicIucService, "resolve_ofdma_channels", channels)
    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(walk))
    result = asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))
    assert result["success"] is True and result["cmts"] == "WP-LC0113-CCAP101"
    first, second = result["channels"]
    assert first["mer"] == [{"mini_slot": 7, "mer_db": 40.0}]
    assert "error" in second and second["mer"] == []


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
    assert data["mer"] == [] and data["iucs"] == []
    assert data["table_overview"]["mer_ifindexes"] == {"77": 2, "88": 1}


def test_refresh_burst_is_served_from_cache(monkeypatch):
    service = DynamicIucService()
    calls = []

    async def walk(cmts_ip, oids, raw, **kw):
        calls.append(1)
        return {f"{MER_COLUMN}.5": [{"oid": f"{MER_COLUMN}.5.1", "value": 300}]}, {}

    monkeypatch.setattr(DynamicIucService, "_walk", staticmethod(walk))
    channel = {"ifindex": 5, "description": None}
    asyncio.run(service.read_channel("10.0.0.3", channel))
    again = asyncio.run(service.read_channel("10.0.0.3", channel))
    assert len(calls) == 1 and again["cached"] is True
    assert svc.MIN_REFRESH_S > 0
