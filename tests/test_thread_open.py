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


def run(state, videos=1, timeout=60):
    clock = Clock()
    eng = MuseEngine.__new__(MuseEngine)
    page = FakePage(clock, state)
    eng._ensure_local().page = page
    eng._scroll_bottom = lambda: None
    eng._wait_ws_ready = lambda *_a, **_k: None
    eng.attachments = lambda: [VIDEO] * videos
    with patch.object(engine_mod, "time", clock):
        ok = eng.open_thread(THREAD, timeout=timeout)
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


def test_default_timeout_is_configurable():
    assert MuseEngine.THREAD_OPEN_TIMEOUT >= 25


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL THREAD OPEN TESTS PASSED!")
