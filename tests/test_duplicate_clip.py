"""videoaiaff live failure 2026-12-12: in a continued chat the bridge returned clip 1's video as clip 2 about 15 s
after sending, before Muse had replied, so every 20 s+ video was two identical 10 s halves. A result is now taken
only after Muse replies to the message just sent, never from a source already on the page, and never when its
bytes match a result already delivered in that chat. No Chromium, account or API calls."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine as engine_mod
from engine import MuseEngine, MusePendingInThread

THREAD = "68b51b4c-2419-4f6d-b65a-18959ad8c615"


def _engine(tmp, frames=None, results=None):
    eng = MuseEngine.__new__(MuseEngine)
    eng.cfg = SimpleNamespace(data_dir=tmp, media_dir=os.path.join(tmp, "media"))
    eng._ensure_local().page = SimpleNamespace(js=lambda *_a, **_k: "{}")
    eng._scroll_bottom = lambda: None
    seq = iter(frames or [])
    current = {"atts": []}

    def attachments():
        current["atts"] = next(seq, current["atts"])
        return current["atts"]
    eng.attachments = attachments
    # Generation plumbing that needs a browser.
    eng.ensure_page = lambda *a, **k: None
    eng.open_thread = lambda *a, **k: True
    eng.reset_thread = lambda *a, **k: None
    eng._attach_image = lambda *a, **k: None
    eng._clear_attachments = lambda *a, **k: None
    eng._agent_count = lambda: 0
    eng._mark_sent_user_bubbles = lambda: None
    eng._send = lambda prompt: "clicked"
    eng.current_thread_id = lambda: THREAD
    eng._debug_dump = lambda *_: None
    eng._log_chat_state = lambda *a, **k: None
    eng.close_dialogs = lambda: None
    eng._thread_stop_shown = False
    if results is not None:
        files = iter(results)

        def save(att, expect, thread_info):
            os.makedirs(eng.cfg.media_dir, exist_ok=True)
            path = os.path.join(eng.cfg.media_dir, att["vSrc"].split(":")[-1] + ".mp4")
            with open(path, "wb") as f:
                f.write(next(files))
            return {"path": path, "kind": "video", **thread_info}
        eng._save_attachment = save
    return eng


def video(src, **extra):
    return {"tid": "agent-media", "hasVideo": True, "src": src, "vSrc": src, "w": 720, "h": 1280,
            "afterUser": True, "userFresh": True, **extra}


def test_video_before_muse_replies_is_not_the_new_clip():
    with tempfile.TemporaryDirectory() as tmp:
        eng = _engine(tmp, [[video("blob:a", agentAfter=0)]])
        with patch.object(engine_mod.time, "sleep", lambda *_: None):
            assert eng._wait_attachment("", 1, "video", after_last_user=True, require_fresh_user=True) is None
            eng = _engine(tmp, [[video("blob:a", agentAfter=0)], [video("blob:b", agentAfter=1)]])
            assert eng._wait_attachment("", 5, "video", after_last_user=True, require_fresh_user=True)["vSrc"] == "blob:b"


def test_source_already_on_the_page_is_never_the_new_clip():
    with tempfile.TemporaryDirectory() as tmp:
        eng = _engine(tmp, [[video("blob:old", agentAfter=1)]])
        with patch.object(engine_mod.time, "sleep", lambda *_: None):
            assert eng._wait_attachment("", 1, "video", baseline_sources={"blob:old"},
                                        after_last_user=True, require_fresh_user=True) is None


def test_continued_chat_skips_a_result_identical_to_an_earlier_clip():
    with tempfile.TemporaryDirectory() as tmp:
        # Clip 1 in a new chat, then clip 2 in the same chat: the page first offers clip 1 again (other URL).
        eng = _engine(tmp, [[], [video("blob:c1")]], results=[b"clip-one"])
        with patch.object(engine_mod.time, "sleep", lambda *_: None):
            first = eng.generate({}, "p1", expect="video", timeout=5)
        assert first["thread"] == THREAD
        # Before sending, clip 1 is on the page; it then re-renders under a new URL before clip 2 arrives.
        eng = _engine(tmp, [[video("blob:c1")], [video("blob:again")], [video("blob:again"), video("blob:c2")]],
                      results=[b"clip-one", b"clip-two"])
        with patch.object(engine_mod.time, "sleep", lambda *_: None):
            second = eng.generate({}, "p2", expect="video", timeout=30, thread_id=THREAD)
        assert open(second["path"], "rb").read() == b"clip-two"
        assert not os.path.exists(os.path.join(tmp, "media", "again.mp4"))
        assert len(eng._thread_results(THREAD)) == 2


def test_only_the_earlier_clip_until_timeout_leaves_the_task_pending():
    with tempfile.TemporaryDirectory() as tmp:
        eng = _engine(tmp, results=[])
        eng._remember_result(THREAD, engine_mod.hashlib.sha256(b"clip-one").hexdigest())
        eng = _engine(tmp, [[], [video("blob:again")]], results=[b"clip-one"])
        clock = iter(range(0, 10000, 3))
        with patch.object(engine_mod.time, "sleep", lambda *_: None), \
             patch.object(engine_mod.time, "time", lambda: next(clock)):
            try:
                eng.generate({}, "p2", expect="video", timeout=4, thread_id=THREAD)
                raise AssertionError("duplicate delivered")
            except MusePendingInThread as exc:
                assert exc.thread == THREAD


def test_collect_refuses_an_earlier_clip():
    with tempfile.TemporaryDirectory() as tmp:
        eng = _engine(tmp, [[video("blob:again")]], results=[b"clip-one"])
        eng._remember_result(THREAD, engine_mod.hashlib.sha256(b"clip-one").hexdigest())
        with patch.object(engine_mod.time, "sleep", lambda *_: None):
            try:
                eng.collect({}, THREAD, timeout=5)
                raise AssertionError("duplicate collected")
            except MusePendingInThread:
                pass


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
