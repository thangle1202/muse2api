"""videoaiaff admin (owner direction 2026-12-21): each video task reports the account making it as soon as it is
picked (and again after a switch), plus the bridge's egress IP, so failed and running clips show both too."""
import sys
import time
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import app
import egress
from engine import MuseQuotaExhausted, MuseGenerationError

ACCOUNTS = [
    {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}},
    {"id": "acc-2", "label": "A2", "enabled": True, "cookies": {"c": "2"}},
]


def _run(outcomes):
    seen, used = [], []

    def fake_generate(cookies, prompt, expect, timeout, expires=None, account_id=None, on_progress=None,
                      reference_image=None, **_):
        used.append(account_id)
        result = outcomes[len(used) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    orig = list(app.store.accounts)
    try:
        with patch("store._write", lambda *a, **k: None), \
             patch.object(app.store, "mark", lambda *a, **k: None), \
             patch.object(app, "_start_video_check"), \
             patch.object(app.engine, "start", return_value=None), \
             patch.object(app.engine, "generate", side_effect=fake_generate), \
             patch.object(app.engine, "reset_thread", return_value=None), \
             patch.object(app.engine, "close_current_page", return_value=None), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None):
            app.store.accounts = [dict(a) for a in ACCOUNTS]
            try:
                app._run_generation("prompt", "video", timeout=5, on_account=seen.append)
            except MuseGenerationError:
                pass
            return seen, used
    finally:
        app.store.accounts = orig


def test_account_is_reported_when_picked_and_after_a_switch():
    seen, used = _run([MuseQuotaExhausted("账号视频额度已用完"), {"filename": "x.mp4"}])
    assert seen == used and len(set(seen)) == 2, (seen, used)


def test_account_is_reported_for_a_failed_clip():
    seen, used = _run([MuseGenerationError("模型未生成媒体，仅返回文本: no")])
    assert seen == used and len(seen) == 1, (seen, used)


def test_egress_ip_is_cached_and_keeps_the_last_known_ip():
    egress.reset()
    calls = []

    def ok(_timeout):
        calls.append(1)
        return "203.0.113.7"

    assert egress.egress_ip(lookup=ok) == "203.0.113.7"
    assert egress.egress_ip(lookup=ok) == "203.0.113.7" and len(calls) == 1, "cached"

    def broken(_timeout):
        raise OSError("offline")

    assert egress.egress_ip(max_age=0, lookup=broken) == "203.0.113.7", "a failed lookup keeps the last IP"
    egress.reset()
    assert egress.egress_ip(lookup=broken) is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
