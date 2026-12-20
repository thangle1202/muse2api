"""The bridge's public (egress) IP, reported with each video task so the app's admin can see which IP made a clip.

Behind the Canada VPN container this is the VPN's exit IP. Looked up from Cloudflare's trace page (the tunnel
already uses Cloudflare; nothing about the task is sent), cached for a few minutes, never blocking a task for long."""
from __future__ import annotations

import ipaddress
import threading
import time
import urllib.request

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
MAX_AGE = 300
_lock = threading.Lock()
_cache = {"ip": None, "at": 0.0}


def _lookup(timeout: float) -> str | None:
    with urllib.request.urlopen(TRACE_URL, timeout=timeout) as r:
        for line in r.read(4096).decode("utf-8", "replace").splitlines():
            if line.startswith("ip="):
                return str(ipaddress.ip_address(line[3:].strip()))
    return None


def egress_ip(max_age: float = MAX_AGE, timeout: float = 5.0, lookup=None) -> str | None:
    """The current egress IP, or the last one seen when the lookup fails (None if never seen)."""
    with _lock:
        if _cache["ip"] and time.monotonic() - _cache["at"] < max_age:
            return _cache["ip"]
        try:
            ip = (lookup or _lookup)(timeout)
        except Exception:  # noqa: BLE001
            ip = None
        if ip:
            _cache.update(ip=ip, at=time.monotonic())
        return ip or _cache["ip"]


def reset():
    with _lock:
        _cache.update(ip=None, at=0.0)
