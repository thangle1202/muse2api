"""A used-up video limit (Muse answers in chat) rests that account for video and moves the clip to another account
(videoaiaff 2026-12-09: "đã hết lượt tạo video trong 24 giờ qua" was reported as a content refusal)."""
import sys
import time
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import app
from engine import MuseGenerationError, MuseQuotaExhausted, is_quota_reply


def test_quota_reply_wordings():
    for text in [
        "I couldn't generate a fresh Clip 1 just now — the video service says your daily video limit for the last 24 hours has been reached",
        "Phần 1 chưa làm được vì đã hết lượt tạo video trong 24 giờ qua, nên clip chưa được tạo.",
        "Chưa tạo được clip 1/2 cho dép lúc này — hệ thống báo đã hết lượt tạo video trong 24 giờ qua",
        "You've reached your daily limit for videos.",
        "今日视频生成已达上限",
    ]:
        assert is_quota_reply(text), text
    for text in ["I can't help with that request.", "Mình không thể tạo video có người thật nổi tiếng.", "", None]:
        assert not is_quota_reply(text), text


def _accounts(rest_first=False):
    acc = [
        {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}},
        {"id": "acc-2", "label": "A2", "enabled": True, "cookies": {"c": "2"}},
    ]
    if rest_first:
        acc[0]["video_rest_until"] = int(time.time()) + 3600
    return acc


def _run(accounts, outcomes, kind="video"):
    used = []

    def fake_generate(cookies, prompt, expect, timeout, expires=None, account_id=None,
                      on_progress=None, reference_image=None, **_):
        used.append(account_id)
        result = outcomes[len(used) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    orig = list(app.store.accounts)
    try:
        with patch("store._write", lambda *a, **k: None), \
             patch.object(app.store, "mark", lambda *a, **k: None), \
             patch.object(app.engine, "start", return_value=None), \
             patch.object(app.engine, "generate", side_effect=fake_generate), \
             patch.object(app.engine, "reset_thread", return_value=None), \
             patch.object(app.engine, "close_current_page", return_value=None), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None):
            app.store.accounts = accounts
            try:
                return used, app._run_generation("prompt", kind, timeout=5), None
            except MuseGenerationError as exc:
                return used, None, exc
    finally:
        app.store.accounts = orig
        assert len(app.ACCOUNT_POOL.busy_accounts) == 0


def test_quota_rests_account_and_moves_to_another():
    accounts = _accounts()
    used, result, exc = _run(accounts, [MuseQuotaExhausted("账号视频额度已用完: hết lượt"), {"filename": "x.mp4"}])
    assert exc is None and result[1] == used[1] and len(set(used)) == 2, used
    rested = [a for a in accounts if (a.get("video_rest_until") or 0) > time.time()]
    assert [a["id"] for a in rested] == [used[0]], accounts


def test_resting_account_is_skipped_for_video():
    used, result, exc = _run(_accounts(rest_first=True), [{"filename": "x.mp4"}])
    assert exc is None and used == ["acc-2"], used


def test_resting_account_still_makes_images():
    used, result, exc = _run(_accounts(rest_first=True), [{"filename": "x.png"}] * 2, kind="image")
    assert exc is None and len(used) == 1


def test_all_accounts_resting_fails_at_once_with_quota_code():
    accounts = _accounts(rest_first=True)
    accounts[1]["video_rest_until"] = int(time.time()) + 3600
    used, result, exc = _run(accounts, [])
    assert used == [] and isinstance(exc, MuseQuotaExhausted)
    assert app._pending_fields(exc) == {"error_code": "quota_exhausted"}


def test_text_refusal_is_still_not_a_quota():
    used, result, exc = _run(_accounts(), [MuseGenerationError("模型未生成媒体，仅返回文本: I can't create that video.")])
    assert len(used) == 1 and not isinstance(exc, MuseQuotaExhausted)
