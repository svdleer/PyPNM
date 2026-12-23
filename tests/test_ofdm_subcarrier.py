from __future__ import annotations

import asyncio
import base64

import pytest

from pypnm.api.routes.ofdm_subcarrier import service as svc
from pypnm.api.routes.ofdm_subcarrier.service import (
    SUBCARRIER_ENTRY,
    OfdmSubcarrierService,
    clip_ranges,
    expand_bits,
    modulation,
    parse_ranges,
    profile_stats,
    spacing_khz,
)

IFX = 140003459


def col(column: int, rows: list[tuple[int, int, object]]):
    """rows: (profile, start, value) -> agent walk rows for one column of the subcarrier status table."""
    return [{"oid": f"{SUBCARRIER_ENTRY}.{column}.{IFX}.{p}.{s}", "value": v} for p, s, v in rows]


@pytest.mark.parametrize("code,expected", [
    (2, ("zero-bit", 0)), (3, ("qpsk", 2)), (4, ("16qam", 4)), (7, ("256qam", 8)), (9, ("1024qam", 10)),
    (10, ("2048qam", 11)), (11, ("4096qam", 12)), (13, ("16384qam", 14)), ("9", ("1024qam", 10)),
    (99, ("code 99", None)), (None, (None, None)),
])
def test_modulation_uses_the_mib_enum(code, expected):
    # DOCS-IF31-MIB DsOfdmModulationType: 2 zeroValued, 3 qpsk, 4 qam16 ... 9 qam1024 (there is no qam32)
    assert modulation(code) == expected


@pytest.mark.parametrize("raw,expected", [(50, 50), (25, 25), (50000, 50), (25000, 25), (0, None), (None, None), ("x", None)])
def test_spacing_is_normalised_because_the_e6000_answers_in_hz(raw, expected):
    assert spacing_khz(raw) == expected


def test_parse_ranges_groups_by_profile_and_decodes_modulation():
    columns = {
        2: col(3, []) + col(2, [(0, 748, 3347), (1, 748, 1000), (1, 1002, 3347)]),
        3: col(3, [(0, 748, 7), (1, 748, 9), (1, 1002, 10)]),
        4: col(4, [(0, 748, 2), (1, 748, 2), (1, 1002, 2)]),     # TruthValue false(2)
        5: col(5, [(0, 748, 1), (1, 748, 1), (1, 1002, 1)]),
    }
    out = parse_ranges(columns, IFX)
    assert sorted(out) == [0, 1]
    assert out[0] == [{"start": 748, "end": 3347, "count": 2600, "main": "256qam", "main_bits": 8,
                       "skip": False, "skip_mod": None, "skip_bits": None}]
    assert [(r["start"], r["end"], r["main"]) for r in out[1]] == [(748, 1000, "1024qam"), (1002, 3347, "2048qam")]


def test_clip_ranges_cuts_to_the_active_band_and_reports_gaps():
    ranges = [
        {"start": 0, "end": 785, "count": 786, "main": "256qam", "main_bits": 8, "skip": False, "skip_mod": None, "skip_bits": None},
        {"start": 787, "end": 4095, "count": 3309, "main": "256qam", "main_bits": 8, "skip": False, "skip_mod": None, "skip_bits": None},
    ]
    clipped, gaps = clip_ranges(ranges, (748, 3947))
    assert (clipped[0]["start"], clipped[0]["end"]) == (748, 785)
    assert (clipped[1]["start"], clipped[1]["end"]) == (787, 3947)
    assert gaps == [{"start": 786, "end": 786, "count": 1}]       # the pilot/exclusion left out by the CMTS
    stats = profile_stats(clipped, gaps)
    assert stats["subcarriers"] == 3199 and stats["unlisted_subcarriers"] == 1
    assert stats["bits_per_symbol"] == 3199 * 8 and stats["avg_bits"] == 8.0


def test_without_geometry_ranges_are_left_alone():
    ranges = [{"start": 0, "end": 9, "count": 10, "main": "16qam", "main_bits": 4, "skip": False, "skip_mod": None, "skip_bits": None}]
    clipped, gaps = clip_ranges(ranges, None)
    assert clipped[0]["count"] == 10 and gaps == []


def test_skip_modulation_alternates_and_keeps_its_parity_when_clipped():
    rng = {"start": 10, "end": 15, "count": 6, "main": "1024qam", "main_bits": 10,
           "skip": True, "skip_mod": "256qam", "skip_bits": 8}
    assert expand_bits([rng]) == {10: 10, 11: 8, 12: 10, 13: 8, 14: 10, 15: 8}
    clipped, _ = clip_ranges([rng], (11, 15))      # first (main) subcarrier cut off: parity must follow
    assert expand_bits(clipped) == {11: 8, 12: 10, 13: 8, 14: 10, 15: 8}
    stats = profile_stats(clipped)
    assert stats["bits_per_symbol"] == 8 + 10 + 8 + 10 + 8 and stats["skip_ranges"] == 1
    assert {m["modulation"]: m["count"] for m in stats["mix"]} == {"256qam": 3, "1024qam": 2}


def test_zero_bit_loading_is_counted_but_not_active():
    ranges = [
        {"start": 0, "end": 3, "count": 4, "main": "zero-bit", "main_bits": 0, "skip": False, "skip_mod": None, "skip_bits": None},
        {"start": 4, "end": 7, "count": 4, "main": "64qam", "main_bits": 6, "skip": False, "skip_mod": None, "skip_bits": None},
    ]
    stats = profile_stats(ranges)
    assert stats["subcarriers"] == 8 and stats["active_subcarriers"] == 4 and stats["zero_bit_subcarriers"] == 4
    assert stats["min_bits"] == 6 and stats["bits_per_symbol"] == 24


def _fake_modem():
    return {"mac_address": "aa:bb:cc:dd:ee:ff", "cmts": "X-CCAP001", "cmts_ip": "10.0.0.1", "cmts_index": 7,
            "vendor": "V", "model": "M", "ofdm_ifindex": IFX}


def _walks(profile_rows=True):
    async def walk(cmts_ip, oids, limit=svc.MAX_ROWS):
        out = {}
        for oid in oids:
            if oid.startswith(svc.CM_PROFILE_STATUS):
                out[oid] = [{"oid": f"{oid}.{IFX}.0", "value": 1}, {"oid": f"{oid}.{IFX}.3", "value": 1}] if profile_rows else []
            elif oid == f"{SUBCARRIER_ENTRY}.2.{IFX}":
                out[oid] = col(2, [(0, 0, 4095), (3, 0, 4095)])
            elif oid == f"{SUBCARRIER_ENTRY}.3.{IFX}":
                out[oid] = col(3, [(0, 0, 7), (3, 0, 11)])
            elif oid == f"{SUBCARRIER_ENTRY}.4.{IFX}":
                out[oid] = col(4, [(0, 0, 2), (3, 0, 2)])
            elif oid == f"{SUBCARRIER_ENTRY}.5.{IFX}":
                out[oid] = col(5, [(0, 0, 1), (3, 0, 1)])
            elif oid.endswith(f".3.{IFX}") and oid.startswith(svc.PROFILE_STATS_ENTRY):
                out[oid] = [{"oid": f"{oid}.0", "value": 1146051200}, {"oid": f"{oid}.3", "value": 1713976576}]
            elif oid.endswith(f".11.{IFX}") and oid.startswith(svc.PROFILE_STATS_ENTRY):
                out[oid] = [{"oid": f"{oid}.0", "value": 22}, {"oid": f"{oid}.3", "value": 3}]
            else:
                out[oid] = []
        return out, {}
    return walk


def test_snapshot_end_to_end_with_mocked_cmts(monkeypatch):
    service = OfdmSubcarrierService()
    geometry = {"channel_id": 36, "zero_hz": 1595600000, "spacing_khz": 50, "first_active": 148, "last_active": 3947}

    async def geo(self, cmts_ip, ifindex):
        return geometry

    monkeypatch.setattr(OfdmSubcarrierService, "resolve_modem", staticmethod(lambda mac: _fake_modem()))
    monkeypatch.setattr(OfdmSubcarrierService, "_walk", staticmethod(_walks()))
    monkeypatch.setattr(OfdmSubcarrierService, "_channel_geometry", geo)
    result = asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff", current_profiles={36: 3}))

    assert result["success"] is True
    ch = result["channels"][0]
    assert ch["ifindex"] == IFX and ch["modem_profiles"] == [0, 3] and ch["current_profile"] == 3
    p0, p3 = ch["profiles"]
    # Casa lists 0-4095; only the 3800 subcarriers of the active band remain
    assert (p0["ranges"][0]["start"], p0["ranges"][0]["end"]) == (148, 3947)
    assert p0["stats"]["subcarriers"] == 3800 and p0["stats"]["bits_per_symbol"] == 3800 * 8
    assert p3["stats"]["avg_bits"] == 12.0 and p3["ranges"][0]["main"] == "4096qam" and p3["full_channel_speed_bps"] == 1713976576 and p3["assigned_cms"] == 3


def test_modem_without_profile_rows_falls_back_to_the_inventory_interface(monkeypatch):
    service = OfdmSubcarrierService()
    monkeypatch.setattr(OfdmSubcarrierService, "_walk", staticmethod(_walks(profile_rows=False)))
    channels = asyncio.run(service.modem_channels(_fake_modem()))
    assert channels == [{"ifindex": IFX, "modem_profiles": []}]


def test_unknown_modem_and_missing_cmts_ip_are_clean_errors(monkeypatch):
    service = OfdmSubcarrierService()
    monkeypatch.setattr(OfdmSubcarrierService, "resolve_modem", staticmethod(lambda mac: None))
    assert asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))["status"] == 404
    monkeypatch.setattr(OfdmSubcarrierService, "resolve_modem", staticmethod(lambda mac: {**_fake_modem(), "cmts_ip": None}))
    assert asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))["status"] == 404


def test_one_failing_channel_does_not_hide_the_others(monkeypatch):
    service = OfdmSubcarrierService()
    monkeypatch.setattr(OfdmSubcarrierService, "resolve_modem", staticmethod(lambda mac: _fake_modem()))

    async def channels(self, modem):
        return [{"ifindex": IFX, "modem_profiles": []}, {"ifindex": 999, "modem_profiles": []}]

    async def walk(cmts_ip, oids, limit=svc.MAX_ROWS):
        if any(str(999) in o for o in oids):
            raise RuntimeError("agent timeout")
        return await _walks()(cmts_ip, oids, limit)

    async def geo(self, cmts_ip, ifindex):
        return None

    monkeypatch.setattr(OfdmSubcarrierService, "modem_channels", channels)
    monkeypatch.setattr(OfdmSubcarrierService, "_walk", staticmethod(walk))
    monkeypatch.setattr(OfdmSubcarrierService, "_channel_geometry", geo)
    result = asyncio.run(service.modem_snapshot("aa:bb:cc:dd:ee:ff"))
    good, bad = result["channels"]
    assert good["has_data"] is True and bad["has_data"] is False and "agent timeout" in bad["error"]


def test_plot_renders_flat_mixed_and_gappy_profiles():
    from pypnm.api.routes.ofdm_subcarrier.plot import render_channel_png

    def prof(pid, ranges, band=(748, 3347)):
        clipped, gaps = clip_ranges(ranges, band)
        return {"profile_id": pid, "ranges": clipped, "gaps": gaps, "stats": profile_stats(clipped, gaps),
                "full_channel_speed_bps": 1e9, "assigned_cms": 2}

    def rng(s, e, name, bits):
        return {"start": s, "end": e, "count": e - s + 1, "main": name, "main_bits": bits, "skip": False,
                "skip_mod": None, "skip_bits": None}

    channel = {"ifindex": IFX, "has_data": True, "modem_profiles": [0], "current_profile": 1,
               "geometry": {"channel_id": 33, "zero_hz": 797600000, "spacing_khz": 50, "first_active": 748, "last_active": 3347},
               "profiles": [prof(0, [rng(748, 3347, "256qam", 8)]),
                            prof(1, [rng(748, 1000, "1024qam", 10), rng(1002, 2000, "2048qam", 11), rng(2001, 3347, "1024qam", 10)])]}
    png = base64.b64decode(render_channel_png(channel, {"cmts": "X-CCAP001", "mac": "aa", "fetched_at": "now"}))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 20_000
    flat = {**channel, "profiles": [prof(0, [rng(748, 3347, "256qam", 8)]), prof(1, [rng(748, 3347, "1024qam", 10)])]}
    assert base64.b64decode(render_channel_png(flat, {"cmts": "X", "mac": "aa", "fetched_at": "now"}))[:4] == b"\x89PNG"
