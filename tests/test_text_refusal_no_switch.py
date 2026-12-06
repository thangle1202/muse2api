"""Muse 仅返回文本（拒绝生成）时不应切换备用账号重试。"""
import sys
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

import app
from engine import MuseGenerationError


def test_marker_matches_both_wordings():
    assert app._is_text_only_refusal(MuseGenerationError("模型未生成媒体，仅返回文本: I can't help with that"))
    assert app._is_text_only_refusal(MuseGenerationError("未产出媒体附件，仅返回了文本回复"))
    assert not app._is_text_only_refusal(MuseGenerationError("生成失败: timeout"))
    assert not app._is_text_only_refusal(None)


def _run_with(error_text):
    accounts = [
        {"id": "acc-1", "label": "A1", "enabled": True, "cookies": {"c": "1"}},
        {"id": "acc-2", "label": "A2", "enabled": True, "cookies": {"c": "2"}},
    ]
    used = []

    def fake_generate(cookies, prompt, expect, timeout, expires=None, account_id=None,
                      on_progress=None, reference_image=None):
        used.append(account_id)
        raise MuseGenerationError(error_text)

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
                app._run_generation("prompt", "video", timeout=5)
                raise AssertionError("generation should fail")
            except MuseGenerationError as exc:
                assert str(exc) == error_text
    finally:
        app.store.accounts = orig
    assert len(app.ACCOUNT_POOL.busy_accounts) == 0
    return used


def test_text_only_refusal_does_not_switch_account():
    used = _run_with("模型未生成媒体，仅返回文本: I can't create that video.")
    assert len(used) == 1, used


def test_other_generation_error_still_switches_account():
    used = _run_with("生成失败: page crashed")
    assert len(used) == 2 and used[0] != used[1], used


if __name__ == "__main__":
    test_marker_matches_both_wordings()
    test_text_only_refusal_does_not_switch_account()
    test_other_generation_error_still_switches_account()
    print("ALL TEXT REFUSAL TESTS PASSED!")
