"""Thread tracking (videoaiaff live failure 2026-12-07): in a long chat Muse unmounts older messages, so counting
video attachments never saw clip 4. Results are now taken from the reply after the message just sent, a timeout
leaves the task "pending_in_thread" with its thread, and /v1/threads/{id}/collect fetches it later.

The DOM part uses an isolated Chromium (set MUSE2API_CHROMIUM); no account/API calls."""
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app
import engine as engine_mod
from engine import MuseEngine, MuseGenerationError, MusePendingInThread

THREAD = "a13e3ea5-6c53-4f71-a3ef-1d856845c44a"
ACCOUNTS = [
    {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}},
    {"id": "acc-2", "label": "A2", "enabled": True, "cookies": {"c": "2"}},
]

USER = '<div class="hatch-chat-groupable-bubble chat-user-bubble">{t}</div>'
REPLY = ('<div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg">{t}'
         '<div data-testid="hatch-chat-attachment-presentation-video"><video src="{src}"></video></div></div>')


def dom_checks():
    chromium = os.environ.get("MUSE2API_CHROMIUM") or next(
        (shutil.which(n) for n in ("chromium", "chromium-browser", "google-chrome") if shutil.which(n)), None)
    if not chromium:
        print("SKIP DOM checks: Chromium required; set MUSE2API_CHROMIUM to its executable.")
        return
    with tempfile.TemporaryDirectory(prefix="muse-thread-test-", dir=Path.home(), ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = SimpleNamespace(chromium=chromium, cdp_port=port, home_dir=str(Path.home()), extra_path="",
                              profile_dir=tmp + "/profile", data_dir=tmp, download_dir=tmp + "/downloads")
        Path(cfg.download_dir).mkdir()
        eng = MuseEngine(cfg)
        try:
            eng.start()
            page = eng._open_page()
            eng.page = page
            eng._scroll_bottom = lambda: None
            # Clips 1-3 in history; clip 1 already unmounted by the chat's virtual list.
            history = "".join(USER.format(t=f"part {k}") + REPLY.format(t=f"clip {k}", src=f"blob:old-{k}")
                              for k in (2, 3))
            page.js("document.body.innerHTML=" + repr(history) + ";")
            eng._mark_sent_user_bubbles()
            # Right after sending, before Muse's reply bubble renders: the old clip 3 is not taken.
            page.js("document.body.insertAdjacentHTML('beforeend'," + repr(USER.format(t="part 4")) + ");")
            assert eng._wait_attachment("", 1, "video", after_last_user=True, require_fresh_user=True) is None
            # videoaiaff 2026-12-12: an earlier clip's cover-only block is never clicked open as this clip, and a
            # video after the sent message but before any Muse reply (no agent bubble yet) is not taken either.
            page.js("document.body.insertAdjacentHTML('afterbegin','<div data-testid=\"hatch-chat-attachment-presentation-video\"><img src=\"blob:cover-1\"></div>');")
            assert eng.mount_video() == "none"
            page.js("document.body.insertAdjacentHTML('beforeend','<div data-testid=\"hatch-chat-attachment-presentation-video\" id=\"stray\"><video src=\"blob:old-3-again\"></video></div>');")
            assert eng._wait_attachment("", 1, "video", after_last_user=True, require_fresh_user=True) is None
            page.js("document.getElementById('stray').remove();document.body.firstElementChild.remove();")
            # Muse answers with clip 4 and unmounts clip 2: the count of videos stays the same (2).
            page.js("document.body.firstElementChild.remove();document.body.firstElementChild.remove();")
            page.js("document.body.insertAdjacentHTML('beforeend',"
                    + repr(REPLY.format(t="Clip 4 of 6 done", src="blob:new-4")) + ");")
            atts = eng.attachments()
            assert sum(1 for a in atts if a.get("hasVideo")) == 2, atts
            got = eng._wait_attachment("", 3, "video", after_last_user=True, require_fresh_user=True)
            assert got and got["vSrc"] == "blob:new-4", got
            # Old counting logic (3 videos before, needs 4) would never have accepted it.
            assert eng._wait_attachment("", 1, "video", min_matching=4) is None
            # A user bubble that was there before sending never counts as the message just sent.
            page.js("document.body.innerHTML=" + repr(USER.format(t="part 3") + REPLY.format(t="c3", src="blob:c3"))
                    + ";")
            eng._mark_sent_user_bubbles()
            assert eng._wait_attachment("", 1, "video", after_last_user=True, require_fresh_user=True) is None
            # collect mode (no send): the reply after the last user message is taken.
            assert eng._wait_attachment("", 1, "video", after_last_user=True)["vSrc"] == "blob:c3"
            # Diagnostic snapshot while Muse still works after the clip (logged, never changes behaviour).
            page.js("document.body.innerHTML='<main>'+" + repr(USER.format(t="part 4") + REPLY.format(t="Clip 4 done", src="blob:v4")
                    + '<div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg"><span>Searching memory for outfit notes</span></div>'
                    + '<button data-testid="hatch-composer-stop-button" aria-label="Stop"></button>') + "+'</main>';")
            eng._log_chat_state("still-generating", "t-1")
            import json as _json
            snap = _json.loads(Path(tmp, "debug-still-generating.json").read_text(encoding="utf-8"))["state"]
            assert snap["stop"] and snap["videosAfter"] == 1 and snap["repliesAfter"] == 2, snap
            assert "Searching memory for outfit notes" in snap["busy"], snap
            assert snap["lastReplies"][-1] == "Searching memory for outfit notes", snap
            # Weekly limit (videoaiaff 2026-12-26): Muse's card counts even with a Stop button and an attached file,
            # and only in the reply to the message just sent.
            bubble = '<div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg">{t}</div>'
            card = "Muse: You\u2019ve reached your weekly video generation limit. Upgrade now to create more videos. Upgrade"
            md = ('<div class="hatch-agent-bubble-bg">Plan<div data-testid="hatch-chat-attachment-presentation-file">'
                  '<img src="blob:md"></div></div>')
            stop = '<button data-testid="hatch-composer-stop-button" aria-label="Stop"></button>'

            def show(html):
                page.js("document.body.innerHTML=" + _json.dumps(html) + ";")

            def outcome(**kw):
                try:
                    return eng._wait_attachment("", 12, "video", after_last_user=True, **kw)
                except engine_mod.MuseQuotaExhausted as exc:
                    return str(exc)
            show(USER.format(t="part 1") + bubble.format(t="Generating part 1 now") + bubble.format(t=card) + md + stop)
            assert "weekly video generation limit" in outcome(require_fresh_user=True)
            eng._mark_sent_user_bubbles()
            assert eng._quota_after_last_user(True) == "" and eng._quota_after_last_user() == card
            # Plain words count only once Muse has stopped; a clip in the same reply is still taken.
            prose = "The 7-day video limit has been reached"
            show(USER.format(t="part 1") + bubble.format(t=prose) + stop)
            assert eng._quota_after_last_user() == ""
            show(USER.format(t="part 1") + bubble.format(t=prose))
            assert eng._quota_after_last_user() == prose
            show(USER.format(t="part 1") + REPLY.format(t="Part 1", src="blob:p1") + bubble.format(t=card))
            assert outcome(require_fresh_user=True)["vSrc"] == "blob:p1"
            print("PASS DOM: reply after the sent message taken; unmounted history ignored; stale reply rejected; "
                  "chat snapshot logged")
        finally:
            eng.stop()


def _with_accounts(fn):
    orig = list(app.store.accounts)
    try:
        with patch("store._write", lambda *a, **k: None), \
             patch.object(app.store, "mark", lambda *a, **k: None), \
             patch.object(app.engine, "start", return_value=None), \
             patch.object(app.engine, "reset_thread", return_value=None), \
             patch.object(app.engine, "close_current_page", return_value=None), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None), \
             patch.object(app, "THREAD_WAIT", 1):
            app.store.accounts = ACCOUNTS
            return fn()
    finally:
        app.store.accounts = orig
        assert not app.ACCOUNT_POOL.busy_accounts


def test_pending_in_thread_is_not_retried_on_another_account():
    calls = []

    def fake_generate(cookies, prompt, expect, timeout, expires=None, account_id=None, on_progress=None,
                      reference_image=None, thread_id=None):
        calls.append((account_id, thread_id))
        raise MusePendingInThread("等待生成超时，结果可能仍在会话中", thread=THREAD)

    def run():
        with patch.object(app.engine, "generate", side_effect=fake_generate):
            try:
                app._run_generation("p", "video", timeout=5, continue_thread=(THREAD, "acc-2"))
            except MusePendingInThread as exc:
                return exc
        raise AssertionError("expected MusePendingInThread")
    exc = _with_accounts(run)
    assert calls == [("acc-2", THREAD)], calls
    assert exc.thread == THREAD and exc.account == "acc-2"
    assert app._pending_fields(exc) == {"error_code": "pending_in_thread", "thread": THREAD, "account": "acc-2"}
    assert app._pending_fields(MuseGenerationError("x")) == {}


def test_collect_uses_the_thread_account():
    seen = []

    def fake_collect(cookies, thread_id, expect="video", timeout=45, expires=None, account_id=None):
        seen.append((account_id, thread_id, expect))
        return {"filename": "c4.mp4", "size": 3, "kind": "video", "thread": thread_id}

    def run():
        with patch.object(app.engine, "collect", side_effect=fake_collect):
            return app._run_collect(THREAD, "acc-2", "video", 5)
    res, acc = _with_accounts(run)
    assert acc == "acc-2" and res["filename"] == "c4.mp4" and seen == [("acc-2", THREAD, "video")]


def test_collect_reports_pending_and_unavailable_accounts():
    def pending(*_a, **_k):
        raise MusePendingInThread("会话中暂无新的生成结果", thread=THREAD)

    def run_pending():
        with patch.object(app.engine, "collect", side_effect=pending):
            try:
                app._run_collect(THREAD, "acc-1", "video", 5)
            except MusePendingInThread as exc:
                return exc
    assert _with_accounts(run_pending).thread == THREAD

    def run_missing():
        try:
            app._run_collect(THREAD, "gone", "video", 5)
        except engine_mod.MuseAuthError as exc:
            return exc
    assert "不可用" in str(_with_accounts(run_missing))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    dom_checks()
    print("ALL THREAD TRACKING TESTS PASSED!")
