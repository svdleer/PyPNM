from __future__ import annotations

import pytest

from pypnm.lib import cm_tftp_policy as policy

ALT = "212.178.218.234"
CS = "172.22.170.30"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    policy.clear_cache()
    monkeypatch.setenv("TFTP_ALT", ALT)
    monkeypatch.setenv("TFTP_COMMSCOPE", CS)
    monkeypatch.setenv("TFTP_ROOT_COMMSCOPE", "access/pnmupload/")
    monkeypatch.setattr(policy, "_generic_defaults", lambda: {ALT})
    yield
    policy.clear_cache()


@pytest.mark.parametrize("host,expected", [
    ("ZL-RC0001-CCAP002", True),
    ("DDT-LC0119-CCAP001", True),
    ("mnd-gt0002-ccap001", True),
    ("MND-GT0002-CCAP101", False),
    ("MND-GT0002-CCAP201", False),
    ("MND-RC0001-CCAPV002", False),
    ("", False),
    (None, False),
])
def test_commscope_hostname(host, expected):
    assert policy.is_commscope_cmts(host) is expected


def test_commscope_modem_switches_to_commscope_tftp():
    assert policy.resolve_cm_tftp("54:3c:ed:02:ab:4c", ALT, "", cmts="ZL-RC0001-CCAP002") == (
        CS, "access/pnmupload/", "ZL-RC0001-CCAP002")


def test_other_vendor_keeps_default():
    assert policy.resolve_cm_tftp("aa:bb:cc:dd:ee:ff", ALT, "", cmts="MND-GT0002-CCAP201") == (
        ALT, "", "MND-GT0002-CCAP201")


def test_explicit_other_address_is_respected():
    assert policy.resolve_cm_tftp("aa:bb:cc:dd:ee:ff", "10.1.2.3", "", cmts="X-CCAP001")[0] == "10.1.2.3"


def test_explicit_path_is_kept():
    assert policy.resolve_cm_tftp("aa:bb:cc:dd:ee:ff", ALT, "custom/", cmts="X-CCAP001")[:2] == (CS, "custom/")


def test_no_commscope_tftp_configured(monkeypatch):
    monkeypatch.delenv("TFTP_COMMSCOPE")
    monkeypatch.delenv("TFTP_ARRIS", raising=False)
    assert policy.resolve_cm_tftp("aa:bb:cc:dd:ee:ff", ALT, "", cmts="X-CCAP001")[0] == ALT


def test_lookup_is_cached_and_failure_keeps_default(monkeypatch):
    calls = []

    def fake(mac):
        calls.append(mac)
        return "ZL-RC0001-CCAP002"

    monkeypatch.setattr(policy, "_lookup_cmts", fake)
    assert policy.resolve_cm_tftp("543CED02AB4C", ALT, "")[0] == CS
    assert policy.resolve_cm_tftp("54-3c-ed-02-ab-4c", ALT, "")[0] == CS
    assert calls == ["54:3c:ed:02:ab:4c"]

    policy.clear_cache()
    monkeypatch.setattr(policy, "_lookup_cmts", lambda mac: (_ for _ in ()).throw(RuntimeError("db down")))
    assert policy.resolve_cm_tftp("54:3c:ed:02:ab:4c", ALT, "")[0] == ALT
