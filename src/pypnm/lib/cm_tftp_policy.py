# SPDX-License-Identifier: Apache-2.0
"""
Modem-side TFTP destination policy.

Modems behind a CommScope/Arris CMTS (hostname ``...-CCAP0xx``) must upload
their PNM files to the CommScope TFTP server (``TFTP_COMMSCOPE`` /
``TFTP_ARRIS``) with the CommScope root (``TFTP_ROOT_COMMSCOPE``). All other
modems keep the configured default.

The policy only replaces the generic default destination (the system bulk
TFTP address or ``TFTP_ALT`` / ``TFTP_IPV4_ALT``). An explicit, different
address in a request is respected.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

import pymysql
import pymysql.cursors

logger = logging.getLogger(__name__)

_COMMSCOPE_HOST = re.compile(r"(^|-)CCAP0\d+$", re.IGNORECASE)
_CACHE_TTL = 600.0
_cache: dict[str, tuple[float, str | None]] = {}
_cache_lock = threading.Lock()


def is_commscope_cmts(hostname: str | None) -> bool:
    return bool(hostname) and bool(_COMMSCOPE_HOST.search(str(hostname).strip()))


def _normalize_mac(mac: str) -> str:
    flat = re.sub(r"[^0-9a-fA-F]", "", str(mac)).lower()
    if len(flat) != 12:
        return ""
    return ":".join(flat[i:i + 2] for i in range(0, 12, 2))


def _lookup_cmts(mac: str) -> str | None:
    conn = pymysql.connect(
        host=os.environ.get("DATA_DB_HOST") or os.environ.get("AUTH_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DATA_DB_PORT") or os.environ.get("AUTH_DB_PORT", "3306")),
        user=os.environ.get("DATA_DB_USER") or os.environ.get("AUTH_DB_USER", "pypnm"),
        password=os.environ.get("DATA_DB_PASSWORD") or os.environ.get("AUTH_DB_PASSWORD", "pypnm"),
        database=os.environ.get("DATA_DB_NAME") or os.environ.get("AUTH_DB_NAME") or "pypnm_auth",
        cursorclass=pymysql.cursors.DictCursor, connect_timeout=5, read_timeout=10,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT cmts FROM modem_inventory_current WHERE mac=%s LIMIT 1", (mac,))
            row = cur.fetchone()
            return (row or {}).get("cmts") or None
    finally:
        conn.close()


def cmts_for_modem(mac: str) -> str | None:
    """Return the CMTS hostname serving ``mac`` (cached, primary-key lookup)."""
    key = _normalize_mac(mac)
    if not key:
        return None
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    try:
        cmts = _lookup_cmts(key)
    except Exception as exc:  # inventory unavailable: keep the default destination
        logger.warning("CM TFTP policy: CMTS lookup failed for %s: %s", key, exc)
        return None
    with _cache_lock:
        _cache[key] = (now, cmts)
    return cmts


def _generic_defaults() -> set[str]:
    values = {os.environ.get("TFTP_ALT", ""), os.environ.get("TFTP_IPV4_ALT", "")}
    try:
        from pypnm.config.system_config_settings import SystemConfigSettings
        values.add(str(SystemConfigSettings.bulk_tftp_ip_v4()))
    except Exception:
        pass
    return {v.strip() for v in values if v and v.strip()}


def resolve_cm_tftp(mac: str, requested_ipv4: str, requested_path: str,
                    cmts: str | None = None) -> tuple[str, str, str | None]:
    """
    Return ``(ipv4, path, cmts)`` for a modem-side PNM upload.

    ``cmts`` may be passed to skip the inventory lookup (tests, callers that
    already know it).
    """
    commscope_ip = (os.environ.get("TFTP_COMMSCOPE") or os.environ.get("TFTP_ARRIS") or "").strip()
    if not commscope_ip:
        return requested_ipv4, requested_path, cmts
    current = (requested_ipv4 or "").strip()
    if current and current != commscope_ip and current not in _generic_defaults():
        return requested_ipv4, requested_path, cmts
    if cmts is None:
        cmts = cmts_for_modem(mac)
    if not is_commscope_cmts(cmts):
        return requested_ipv4, requested_path, cmts
    path = requested_path or os.environ.get("TFTP_ROOT_COMMSCOPE", "")
    return commscope_ip, path, cmts


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


__all__ = ["is_commscope_cmts", "cmts_for_modem", "resolve_cm_tftp", "clear_cache"]
