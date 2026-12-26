"""open_thread waits for a just-finished chat, reloads it once, and logs why it gave up."""
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import engine as engine_mod
from engine import MuseEngine

THREAD = "6576c085-3c45-4c6a-a379-c861129869c0"
TARGET = "/thread/" + THREAD
VIDEO = {"tid": "video", "hasVideo": True, "src": "https://cdn/old.mp4", "vSrc": "https://cdn/old.mp4"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


class FakePage:
    """state(t, navigations) -> dict of the page state at clock time t."""

    def __init__(self, clock, state):
        self.clock, self.state, self.navigations, self.start = clock, state, 0, clock.now

    def js(self, script, *_a, **_k):
        if script == "window.location.pathname":
            return TARGET if self.navigations else "/thread/new"
        if "JSON.stringify" in script:
            return json.dumps(self.state(self.clock.now - self.start, self.navigations))
        return None

    def send(self, method, params):
        assert method == "Page.navigate" and params["url"].endswith(TARGET)
        self.navigations += 1


def run(state, videos=1, timeout=60, **open_args):
    clock = Clock()
    eng = MuseEngine.__new__(MuseEngine)
    page = FakePage(clock, state)
    eng._ensure_local().page = page
    eng._scroll_bottom = lambda: None
    eng._wait_ws_ready = lambda *_a, **_k: None
    eng.attachments = lambda: [VIDEO] * videos
    with patch.object(engine_mod, "time", clock):
        ok = eng.open_thread(THREAD, timeout=timeout, **open_args)
    return ok, page, clock


def ready(**over):
    return {"path": TARGET, "ready": True, "stop": False, "bubbles": 4, **over}


def test_waits_out_a_stop_button_longer_than_the_old_25_seconds():
    ok, page, _ = run(lambda t, n: ready(stop=t < 30))
    assert ok and page.navigations == 1


def test_reloads_once_when_the_first_load_never_settles():
    # The first load keeps showing no messages; after the reload the history appears.
    ok, page, _ = run(lambda t, n: ready(bubbles=0 if n < 2 else 4))
    assert ok and page.navigations == 2


def test_gives_up_within_the_timeout_and_logs_the_reason(caplog=None):
    records = []
    handler = logging.Handler()
    handler.emit = lambda r: records.append(r.getMessage())
    engine_mod.log.addHandler(handler)
    try:
        ok, page, clock = run(lambda t, n: ready(), videos=0, timeout=40)
    finally:
        engine_mod.log.removeHandler(handler)
    assert not ok and page.navigations == 2
    assert clock.now - 1000.0 <= 41
    assert any("no-video-in-history" in m for m in records), records


def test_collect_opens_a_chat_that_has_no_video_yet():
    # videoaiaff 2026-12-26: clip 1 was refused for the weekly limit, so its chat only held text and never opened.
    ok, page, clock = run(lambda t, n: ready(), videos=0, timeout=25, need_video=False)
    assert ok and page.navigations == 1 and clock.now - 1000.0 < 10


def test_ignores_a_stop_button_that_never_goes_away():
    # Muse keeps "Stop task" for minutes after the video arrived: only the video matters (owner, 2026-12-07).
    ok, page, clock = run(lambda t, n: ready(stop=True))
    assert ok and page.navigations == 1 and clock.now - 1000.0 < 20


def test_stop_if_shown_clicks_stop_and_waits_for_it_to_go():
    clock = Clock()
    eng = MuseEngine.__new__(MuseEngine)
    clicked = []

    class P:
        def js(self, script, *_a, **_k):
            if script.endswith("(true)"):
                clicked.append(clock.now)
                return "clicked"
            return "none" if clicked and clock.now - clicked[0] >= 1 else "present"

    eng._ensure_local().page = P()
    with patch.object(engine_mod, "time", clock):
        assert eng.stop_if_shown() == "stopped" and len(clicked) == 1
        clicked.clear()
        eng.page.js = lambda script, *_a, **_k: "none"
        assert eng.stop_if_shown() == "none" and not clicked


def test_default_timeout_is_configurable():
    assert MuseEngine.THREAD_OPEN_TIMEOUT >= 25


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL THREAD OPEN TESTS PASSED!")
