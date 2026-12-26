"""A used-up video limit (Muse answers in chat) rests that account for video and moves the clip to another account
(videoaiaff 2026-12-09: "đã hết lượt tạo video trong 24 giờ qua" was reported as a content refusal)."""
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import app
from engine import MuseGenerationError, MuseQuotaExhausted, is_quota_reply


CHECKS = MagicMock()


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
             patch.object(app, "_start_video_check", CHECKS), \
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


CARD = "Muse: You\u2019ve reached your weekly video generation limit. Upgrade now to create more videos. Upgrade"
PROSE = "Part 3 couldn't be generated just now \u2014 the video tool says the 7-day video limit has been reached, so scene 4"


def _three():
    return _accounts() + [{"id": "acc-3", "label": "A3", "enabled": True, "cookies": {"c": "3"}}]


def test_weekly_wordings():
    from engine import is_quota_card, is_weekly_quota, quota_text
    assert is_quota_card(CARD) and is_weekly_quota(CARD) and is_quota_reply(CARD)
    assert is_quota_reply(PROSE) and is_weekly_quota(PROSE) and not is_quota_card(PROSE)
    assert not is_weekly_quota("your daily video limit for the last 24 hours has been reached")
    assert quota_text(["Generating part 3 now", PROSE, CARD]) == CARD
    assert quota_text(["Generating part 1 now", "Part 1 is ready"]) == "" and quota_text(None) == ""


def test_every_account_is_tried_while_the_limit_is_the_reason():
    accounts = _three()
    used, result, exc = _run(accounts, [MuseQuotaExhausted(CARD), MuseQuotaExhausted(CARD), {"filename": "x.mp4"}])
    assert exc is None and sorted(used) == ["acc-1", "acc-2", "acc-3"], used
    left = [a["video_rest_until"] - time.time() for a in accounts if a.get("video_rest_until")]
    assert len(left) == 2 and all(80000 < s <= 86400 for s in left), left
    # All used up: fails with the quota code after one try each. An ordinary failure still gets one other account.
    used, result, exc = _run(_accounts(), [MuseQuotaExhausted(CARD)] * 2)
    assert len(used) == 2 and app._pending_fields(exc) == {"error_code": "quota_exhausted"}
    used, result, exc = _run(_three(), [MuseGenerationError("x")] * 3)
    assert len(used) == 2 and exc is not None


def test_daily_limit_rests_three_hours_and_a_delivered_clip_can_end_the_account_turn():
    accounts = _accounts()
    used, result, exc = _run(accounts, [MuseQuotaExhausted("daily video limit reached"), {"filename": "x.mp4"}])
    left = [a["video_rest_until"] - time.time() for a in accounts if a.get("video_rest_until")]
    assert len(left) == 1 and 10000 < left[0] <= 10800, left
    accounts = _accounts()
    used, result, exc = _run(accounts, [{"filename": "x.mp4", "quota_reached": CARD}])
    assert exc is None and len(used) == 1 and [a["id"] for a in accounts if a.get("video_rest_until")] == used


def _with_store(accounts, fn):
    orig = app.store.accounts
    try:
        app.store.accounts = accounts
        with patch("store._write", lambda *a, **k: None):
            return fn()
    finally:
        app.store.accounts = orig


def test_avoided_account_is_used_when_all_others_rest():
    accounts = _accounts()
    accounts[1]["video_rest_until"] = int(time.time()) + 3600

    def run():
        got = app.ACCOUNT_POOL.acquire(timeout=2, avoid_ids=["acc-1"], kind="video")
        app.ACCOUNT_POOL.release(got["id"])
        assert got["id"] == "acc-1"
    _with_store(accounts, run)


MUSE9 = "LIMIT_RESET=2026-12-30T11:55Z Your account status shows the free weekly limit resets Dec 30 at 11:55 AM UTC"
NOW = 1798258000  # 2026-12-26 04:06 UTC


def test_reading_the_answer_and_the_settings_date():
    from engine import parse_limit_answer, settings_reset
    assert parse_limit_answer(MUSE9, NOW) == ("later", 1798631700)
    assert parse_limit_answer("LIMIT_RESET=now", NOW) == ("now", None)
    assert parse_limit_answer("LIMIT_RESET=2026-12-26T04:00Z", NOW) == ("now", None)
    for text in ["LIMIT_RESET=unknown no preflight", "LIMIT_RESET=2027-02-30T00:00Z", "LIMIT_RESET=2027-03-01T00:00Z", "Sure!", "", None]:
        assert parse_limit_answer(text, NOW) == ("unknown", None), text
    assert settings_reset({"weekly_reset": "Dec 30"}, NOW) == 1798675200
    assert settings_reset({"weekly_reset": "Jan 2"}, NOW) == 1798934400, "into the next year"
    for quota in [None, {}, {"weekly_reset": "Dec 20"}, {"weekly_reset": "soon"}, {"weekly_reset": "Feb 30"}]:
        assert settings_reset(quota, NOW) is None, quota
    assert is_quota_reply("Phần 2/3 chưa tạo được vì giới hạn tạo video trong 7 ngày gần nhất đã hết")


def _check(account, answer, quota=None, **kw):
    """Runs one check with Muse's answer (an Exception is raised) and returns (result, account)."""
    asked = MagicMock(side_effect=answer if isinstance(answer, Exception) else None, return_value=answer)

    def run():
        with patch.object(app, "_renew_and_persist", return_value=None), patch.object(app, "_sync_cookies", return_value=None), \
             patch.object(app.engine, "start"), patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "ask_video_limit", asked), patch.object(app.engine, "quota", return_value=quota or {}):
            return app._check_video_limit("acc-1", **kw)
    result = _with_store([account], run)
    assert not app.ACCOUNT_POOL.busy_accounts
    return result, account


def _limited(**limit):
    now = int(time.time())
    return {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}, "video_rest_until": now + 86400,
            "video_limit": {"kind": "weekly", "since": now, "reset_at": now + 86400, "source": "default", "checking_until": now + 900, **limit}}


def test_the_time_muse_gives_is_stored_and_used():
    at = int(time.time()) + 4 * 86400
    result, acc = _check(_limited(), ("later", at, MUSE9), {"weekly_used_pct": 61}, after_card=True)
    assert result == "later" and acc["video_rest_until"] == at + app.LIMIT_MARGIN
    assert acc["video_limit"]["reset_at"] == at and acc["video_limit"]["source"] == "muse" and "checking_until" not in acc["video_limit"]
    assert acc["quota"]["weekly_used_pct"] == 61, "the stored percentage is refreshed too"


def test_right_after_the_card_no_answer_ends_the_rest():
    day = time.gmtime(time.time() + 3 * 86400)
    quota = {"weekly_reset": time.strftime("%b ", day) + str(day.tm_mday)}
    for answer in [("now", None, "x"), ("unknown", None, "x")]:
        result, acc = _check(_limited(), answer, quota, after_card=True)
        assert result == "later" and acc["video_limit"]["source"] == "settings" and acc["video_rest_until"] > time.time() + 2 * 86400
    before = _limited()
    until = before["video_rest_until"]
    result, acc = _check(before, RuntimeError("page"), after_card=True)
    assert result == "unknown" and acc["video_rest_until"] == until and "checking_until" not in acc["video_limit"]


def test_switching_on_asks_first_and_holds_the_account_until_answered():
    account = {"id": "acc-1", "label": "A1", "enabled": False, "cookies": {"c": "1"}}

    def run():
        with patch.object(app, "_start_video_check") as start:
            app.patch_account("acc-1", app.AccountPatch(label="new"))
            assert not start.called
            app.patch_account("acc-1", app.AccountPatch(enabled=True))
            start.assert_called_once_with("acc-1")
            assert app.store.video_resting_ids() == {"acc-1"}, "no clip before the answer"
            start.reset_mock()
    _with_store([account], run)
    # Still limited: stays marked with its time. Works now: usable. Not known: the next clip is the trial.
    at = int(time.time()) + 86400
    assert _check(dict(account), ("later", at, MUSE9))[1]["video_limit"]["reset_at"] == at
    _, acc = _check(_limited(), ("now", None, "ok"))
    assert acc["video_rest_until"] == 0 and acc["video_limit"] is None
    _, acc = _check(_limited(), ("unknown", None, "no preflight"))
    assert acc["video_rest_until"] == 0 and acc["video_limit"]["trial"] is True


def test_the_trial_clip_clears_or_renews_the_mark():
    accounts = _accounts()
    accounts[1]["enabled"] = False
    accounts[0]["video_limit"] = {"trial": True}
    _run(accounts, [{"filename": "x.mp4"}])
    assert accounts[0]["video_limit"] is None
    accounts = _accounts()
    for a in accounts:
        a["video_limit"] = {"trial": True}
    CHECKS.reset_mock()
    used, result, exc = _run(accounts, [MuseQuotaExhausted(CARD), {"filename": "x.mp4"}])
    first = next(a for a in accounts if a["id"] == used[0])
    assert exc is None and first["video_limit"]["kind"] == "weekly" and first["video_rest_until"] > time.time()
    CHECKS.assert_called_once_with(used[0], after_card=True)
