"""Consecutive clips can continue in the earlier clip's Muse thread on the same account."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import app
import engine as engine_mod
from engine import MuseEngine, MuseGenerationError

THREAD = "6576c085-3c45-4c6a-a379-c861129869c0"
ACCOUNTS = [
    {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}},
    {"id": "acc-2", "label": "A2", "enabled": True, "cookies": {"c": "2"}},
]


def _run(continue_thread, errors=(), busy=()):
    calls = []

    def fake_generate(cookies, prompt, expect, timeout, expires=None, account_id=None,
                      on_progress=None, reference_image=None, thread_id=None):
        calls.append((account_id, thread_id))
        if len(calls) <= len(errors):
            raise MuseGenerationError(errors[len(calls) - 1])
        return {"filename": "x.mp4", "size": 1, "kind": "video", "thread": thread_id or THREAD,
                "continued": bool(thread_id)}

    orig = list(app.store.accounts)
    try:
        with patch("store._write", lambda *a, **k: None), \
             patch.object(app.store, "mark", lambda *a, **k: None), \
             patch.object(app.engine, "start", return_value=None), \
             patch.object(app.engine, "generate", side_effect=fake_generate), \
             patch.object(app.engine, "reset_thread", return_value=None), \
             patch.object(app.engine, "close_current_page", return_value=None), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None), \
             patch.object(app, "THREAD_WAIT", 1):
            app.store.accounts = ACCOUNTS
            app.ACCOUNT_POOL.busy_accounts |= set(busy)
            try:
                res, acc = app._run_generation("p", "video", timeout=5, continue_thread=continue_thread)
            finally:
                app.ACCOUNT_POOL.busy_accounts -= set(busy)
    finally:
        app.store.accounts = orig
    assert not app.ACCOUNT_POOL.busy_accounts
    return calls, res, acc


def test_continues_thread_on_its_account():
    calls, res, acc = _run((THREAD, "acc-2"))
    assert calls == [("acc-2", THREAD)] and acc == "acc-2" and res["continued"]


def test_busy_thread_account_falls_back_to_new_chat():
    calls, _res, acc = _run((THREAD, "acc-2"), busy=["acc-2"])
    assert calls == [("acc-1", None)] and acc == "acc-1"


def test_invalid_or_avoided_thread_is_ignored():
    assert app._acquire_thread_account(("../x", "acc-1"), 5) == (None, None)
    assert app._acquire_thread_account((THREAD, "acc-1"), 5, avoid_ids=["acc-1"]) == (None, None)
    assert app._acquire_thread_account(None, 5) == (None, None)


def test_backup_account_retry_uses_new_chat():
    calls, _res, _acc = _run((THREAD, "acc-1"), errors=["生成失败: page crashed"])
    assert calls[0] == ("acc-1", THREAD)
    assert calls[1][0] == "acc-2" and calls[1][1] is None


def _engine_with(attachment_frames):
    eng = MuseEngine.__new__(MuseEngine)
    frames = iter(attachment_frames)
    current = {"atts": []}

    def attachments():
        current["atts"] = next(frames, current["atts"])
        return current["atts"]
    eng.attachments = attachments
    eng._scroll_bottom = lambda: None
    eng._ensure_local().page = SimpleNamespace(js=lambda *_a, **_k: "{}")
    return eng


def test_existing_video_reloading_is_not_taken_as_the_new_clip():
    old = {"tid": "video", "hasVideo": True, "src": "https://cdn/old.mp4?sig=2",
           "vSrc": "https://cdn/old.mp4?sig=2", "w": 720, "h": 1280}
    new = {"tid": "video", "hasVideo": True, "src": "https://cdn/new.mp4",
           "vSrc": "https://cdn/new.mp4", "w": 720, "h": 1280}
    # The old clip's URL is re-signed (not in the baseline) before the new clip shows up.
    eng = _engine_with([[old], [old], [old, new]])
    with patch.object(engine_mod.time, "sleep", lambda *_: None):
        att = eng._wait_attachment("https://cdn/old.mp4?sig=1", 30, "video",
                                   baseline_sources={"https://cdn/old.mp4?sig=1"}, min_matching=2)
    assert att["src"] == "https://cdn/new.mp4"


def test_valid_thread_id():
    assert engine_mod.valid_thread_id(THREAD)
    assert not engine_mod.valid_thread_id("new")
    assert not engine_mod.valid_thread_id(None)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL THREAD CONTINUATION TESTS PASSED!")
