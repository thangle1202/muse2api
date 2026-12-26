"""Muse 生成引擎：用真实网页会话驱动 muse.ai 完成生图/生视频。

已验证流程：
  注入 cookie -> 打开 https://muse.ai/ -> 定位 textarea(placeholder=消息)
  -> Input.insertText 填入 -> 点「发送」
  -> 等待新的附件容器 [data-testid^=hatch-chat-attachment-presentation-]
  -> 从该容器内的 img/video 取 blob 字节 -> 落盘
"""
from __future__ import annotations

import calendar
import base64
import hashlib
import mimetypes
import urllib.request
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

from cdp import CDP, http_json

log = logging.getLogger("muse2api")

# Muse 会话 ID（/thread/<uuid>）。调用方可把上一段视频所在的会话 ID 传回来，在同一会话里接着生成下一段。
_THREAD_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_VIDEO_EXTS = (".mp4", ".webm", ".mov")


def valid_thread_id(value) -> bool:
    return isinstance(value, str) and bool(_THREAD_ID.match(value))


def _is_video_att(a: dict) -> bool:
    return bool(a.get("hasVideo")) or bool(a.get("vSrc")) or (a.get("src") or "").endswith(_VIDEO_EXTS)

def _file_digest(path) -> str | None:
    """SHA-256 of a saved result, or None when it cannot be read."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except (OSError, TypeError):
        return None


def _is_video_slot(a: dict) -> bool:
    """Muse 的视频块（data-testid 含 video）：<video> 可能还没挂上，此时只有封面静帧。
    只用于「历史里有视频」的判断，绝不当作成品（成品仍须 _is_video_att）。"""
    return "video" in (a.get("tid") or "").lower()


ATT_SEL = '[data-testid^="hatch-chat-attachment-presentation-"]'

# 决定账号生死的核心 cookie（缺失或过期 = 会话失效）
ESSENTIAL_COOKIES = ("hatch_sess", "hatch_gw", "hatch_vml",
                     "hatch_native_auth_device")


class MuseAuthError(RuntimeError):
    pass


class MuseGenerationError(RuntimeError):
    pass


class MuseQuotaExhausted(MuseGenerationError):
    """The account's video limit is used up: Muse answered in chat (e.g. "your daily video limit for the last 24
    hours has been reached" / "đã hết lượt tạo video trong 24 giờ qua") instead of making the clip. Not a refusal of
    the prompt: the caller rests this account for video and uses another one (videoaiaff 2026-12-09)."""
    error_code = "quota_exhausted"


# Checked against Muse's own reply only (never the sidebar, which may hold earlier chats with these words).
QUOTA_REPLY = re.compile(
    r"daily (?:video )?limit|video (?:generation )?limit|(?:usage|generation) limit"
    r"|limit (?:for (?:the last 24 hours|today) )?(?:has been |was |is )?reached|reached (?:your|the) (?:daily |video )*limit"
    r"|hết lượt|giới hạn (?:tạo )?video[^.\n]{0,40}(?:đã hết|hết rồi)|(?:hết|đạt) giới hạn (?:tạo )?video"
    r"|giới hạn (?:tạo video )?(?:trong ngày|hằng ngày|hàng ngày|24 giờ)"
    r"|额度已用完|次数已用完|额度不足|今日.{0,6}上限|每日.{0,6}上限|已达.{0,4}上限",
    re.I)


def is_quota_reply(text: str | None) -> bool:
    return bool(text) and bool(QUOTA_REPLY.search(text))


# Muse's own card, not the assistant's prose (live 2026-12-26): "You’ve reached your weekly video generation limit.
# Upgrade now to create more videos." It is final whatever else the chat shows (Stop button, attached files).
QUOTA_CARD = re.compile(r"reached your (?:\w+[ -]){0,3}(?:video|generation|usage) (?:generation )?limit", re.I)
# A weekly (rolling 7-day) limit lasts far longer than the 24-hour one, so the account rests longer.
WEEKLY_REPLY = re.compile(r"weekly|7[- ]day|hằng tuần|hàng tuần|mỗi tuần|trong tuần|7 ngày|每周|本周|一周", re.I)


def is_quota_card(text: str | None) -> bool:
    return bool(text) and bool(QUOTA_CARD.search(text))


def is_weekly_quota(text: str | None) -> bool:
    return bool(text) and bool(WEEKLY_REPLY.search(text))


# Asked in a chat of the account (videoaiaff owner direction 2026-12-26). Live answer on muse9:
# "LIMIT_RESET=2026-12-30T11:55Z Your account status shows the free weekly limit resets Dec 30 at 11:55 AM UTC".
LIMIT_QUESTION = (
    "The time now is {now} UTC. When exactly can this account create videos again? Do not create, retry or schedule "
    "anything; only check this account's current video generation limit. First line: LIMIT_RESET=<UTC time as "
    "YYYY-MM-DDTHH:MMZ>, or LIMIT_RESET=now if a video can be made right now, or LIMIT_RESET=unknown if you cannot "
    "see it. Second line: how you know.")
LIMIT_ANSWER = re.compile(r"LIMIT_RESET\s*=\s*(now|unknown|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)", re.I)
# No video limit is longer than a rolling week; a later time is not believed.
MAX_LIMIT_SECONDS = 8 * 86400
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def parse_limit_answer(text: str | None, now: float | None = None) -> tuple[str, int | None]:
    """("now", None), ("later", epoch) or ("unknown", None) from Muse's answer to LIMIT_QUESTION."""
    now = time.time() if now is None else now
    m = LIMIT_ANSWER.search(text or "")
    value = m.group(1).lower() if m else "unknown"
    if value in ("now", "unknown"):
        return value, None
    try:
        at = calendar.timegm(time.strptime(value[:16], "%Y-%m-%dt%H:%M"))
    except ValueError:
        return "unknown", None
    if at <= now:
        return "now", None
    return ("later", at) if at <= now + MAX_LIMIT_SECONDS else ("unknown", None)


def settings_reset(quota: dict | None, now: float | None = None) -> int | None:
    """End (UTC) of the day Settings gives as "Weekly limit resets on Dec 30", or None when absent or not near."""
    now = time.time() if now is None else now
    m = re.match(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})$", str((quota or {}).get("weekly_reset") or "").strip().lower())
    if not m or m.group(1) not in _MONTHS:
        return None
    year = time.gmtime(now).tm_year
    for y in (year, year + 1):
        end = calendar.timegm((y, _MONTHS.index(m.group(1)) + 1, int(m.group(2)), 0, 0, 0)) + 86400
        if now < end <= now + MAX_LIMIT_SECONDS + 86400:
            return end
    return None


def quota_text(replies) -> str:
    """The reply (one bubble) that says the video limit is used up, the card first; '' when none does."""
    replies = [r for r in replies or [] if r]
    return next((r for r in replies if is_quota_card(r)), "") or next((r for r in replies if is_quota_reply(r)), "")


class MusePendingInThread(MuseGenerationError):
    """等待超时，但提示词已在某个会话里发出：Muse 可能仍在生成或已生成而未被识别。
    调用方不要在同一会话重发，而是稍后用 collect 到该会话里取结果（videoaiaff 实测 2026-12-07：
    第 4 段视频两次都已生成，但按附件数计数的判断没看到）。"""
    error_code = "pending_in_thread"

    def __init__(self, message: str, thread: str | None = None):
        super().__init__(message)
        self.thread = thread


class MuseEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self._local = threading.local()
        self._start_lock = threading.Lock()
        self._active_contexts: set[str] = set()
        self._contexts_lock = threading.Lock()
        self._last_http_renew: dict[str, float] = {}
        self._log = None
        os.makedirs(cfg.profile_dir, exist_ok=True)

    def _ensure_local(self):
        local = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        return local

    @property
    def page(self) -> CDP | None:
        return getattr(self._ensure_local(), "page", None)

    @page.setter
    def page(self, val: CDP | None):
        self._ensure_local().page = val

    @property
    def current_acc_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_acc_id", None)

    @current_acc_id.setter
    def current_acc_id(self, val: str | None):
        self._ensure_local().current_acc_id = val

    @property
    def current_context_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_context_id", None)

    @current_context_id.setter
    def current_context_id(self, val: str | None):
        self._ensure_local().current_context_id = val

    # ---------------- 浏览器生命周期 ----------------
    def _debug_url(self):
        return f"http://127.0.0.1:{self.cfg.cdp_port}/json/version"

    def start(self):
        with self._start_lock:
            if self.proc and self.proc.poll() is None and self.browser:
                return
        env = dict(os.environ)
        env.setdefault("HOME", self.cfg.home_dir)
        env["PATH"] = (self.cfg.extra_path + os.pathsep + env.get("PATH", "")) if self.cfg.extra_path else env.get("PATH", "")
        args = [
            self.cfg.chromium,
            "--headless=new", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", "--disable-background-networking",
            "--no-first-run", "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required",
            "--window-size=1440,2400",
            f"--remote-debugging-port={self.cfg.cdp_port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.cfg.profile_dir}",
            "about:blank",
        ]
        # 尝试复用已有健康 CDP
        if not self.proc:
            try:
                v = http_json(self._debug_url(), timeout=1)
                if v and "webSocketDebuggerUrl" in v:
                    self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                    return
            except Exception:
                pass

        # 清理残留锁
        for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            lp = os.path.join(self.cfg.profile_dir, lock_name)
            if os.path.exists(lp) or os.path.islink(lp):
                try:
                    os.unlink(lp)
                except Exception:
                    pass

        os.makedirs(self.cfg.data_dir, exist_ok=True)
        self._log = open(os.path.join(self.cfg.data_dir, "chromium.log"), "ab", buffering=0)
        cwd_dir = self.cfg.home_dir if (self.cfg.home_dir and os.path.isdir(self.cfg.home_dir)) else None
        self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                     env=env, cwd=cwd_dir)
        last = None
        for _ in range(90):
            try:
                v = http_json(self._debug_url(), timeout=2)
                self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(1)
        raise MuseGenerationError(f"Chromium 启动失败: {last}")

    def stop(self):
        with self._start_lock:
            self._close_page()
            if self.browser:
                with self._contexts_lock:
                    for ctx_id in list(self._active_contexts):
                        try:
                            self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
                        except Exception:
                            pass
                    self._active_contexts.clear()
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    self.proc.kill()
            self.proc = None

    # ---------------- 页面 ----------------
    def _close_page(self):
        """关闭当前线程专属的页面并销毁隔离的 BrowserContext，彻底释放内存与 Session。"""
        p = self.page
        ctx_id = self.current_context_id
        if p:
            try:
                p.close()
            except Exception:
                pass
            self.page = None
        if ctx_id and self.browser:
            try:
                self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
            except Exception:
                pass
            with self._contexts_lock:
                self._active_contexts.discard(ctx_id)
            self.current_context_id = None
        self.current_acc_id = None

    def _open_page(self):
        """为当前工作线程创建独立的页面。
        若浏览器主连接存在，则创建独立的 Incognito BrowserContext，实现多账号 Cookies 与会话 100% 隔离。"""
        if self.browser:
            try:
                res = self.browser.send("Target.createBrowserContext")
                ctx_id = res.get("result", {}).get("browserContextId")
                if ctx_id:
                    self.current_context_id = ctx_id
                    with self._contexts_lock:
                        self._active_contexts.add(ctx_id)
                    t_res = self.browser.send("Target.createTarget", {
                        "url": "about:blank",
                        "browserContextId": ctx_id
                    })
                    target_id = t_res.get("result", {}).get("targetId")
                    if target_id:
                        ws_url = f"ws://127.0.0.1:{self.cfg.cdp_port}/devtools/page/{target_id}"
                        page = CDP(ws_url, timeout=180)
                        page.send("Network.enable")
                        page.send("Page.enable")
                        page.send("Runtime.enable")
                        page.send("Browser.setDownloadBehavior",
                                  {"behavior": "allow", "downloadPath": self.cfg.download_dir})
                        return page
            except Exception as exc:
                log.warning("Target.createBrowserContext 创建隔离上下文失败，回退到普通标签页: %s", exc)

        import requests
        tgt = requests.put(
            f"http://127.0.0.1:{self.cfg.cdp_port}/json/new?about:blank",
            timeout=10).json()
        page = CDP(tgt["webSocketDebuggerUrl"], timeout=180)
        page.send("Network.enable")
        page.send("Page.enable")
        page.send("Runtime.enable")
        page.send("Browser.setDownloadBehavior",
                  {"behavior": "allow", "downloadPath": self.cfg.download_dir})
        return page

    @staticmethod
    def renew_session_http(cookies: dict, expires: dict | None = None,
                           wake_vm: bool = True) -> dict:
        """直接调用 muse.ai/api/session 续签 hatch_vml (+48h) / hatch_sess (+30d) / hatch_gw (+1y)，
        并按需调用 /api/hatch/vm/wake 唤醒云端工作区 VM。"""
        import requests
        cur_cookies = dict(cookies or {})
        cur_exp = dict(expires or {})
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/thread/new",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v),
        }
        try:
            r = requests.get("https://muse.ai/api/session", headers=headers,
                             timeout=12, allow_redirects=False)
        except requests.RequestException as exc:
            # 不回显请求内容：异常可能包含带凭据的代理 URL。
            raise MuseGenerationError(
                f"/api/session 网络请求失败 ({type(exc).__name__})；请检查服务器网络/代理后重试") from None
        if r.status_code == 401:
            raise MuseAuthError("会话认证失败 (/api/session HTTP 401)，请在官网确认登录后重新导入 cookie")
        if r.status_code != 200:
            hint = ("访问被拒绝，请检查服务器出口/地区/访问限制；不能据此判定 Cookie 失效"
                    if r.status_code == 403 else "上游请求未成功，请稍后重试并检查服务器网络")
            raise MuseGenerationError(f"/api/session HTTP {r.status_code}：{hint}")
        try:
            sj = r.json()
        except ValueError:
            raise MuseGenerationError("/api/session HTTP 200 返回非 JSON；会话状态未确认") from None
        if not isinstance(sj, dict) or sj.get("status") != "assigned":
            raise MuseGenerationError("/api/session HTTP 200 未返回 assigned 会话；请在官网检查账号/工作区状态")
        for c in r.cookies:
            if c.value:
                cur_cookies[c.name] = c.value
            if c.expires:
                cur_exp[c.name] = int(float(c.expires))
        vm_id = sj.get("vm_id")
        vm_state = sj.get("vm_state")
        wake_ok = False
        if wake_vm and vm_id and vm_state != "DISABLED":
            try:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                    "vm_id": vm_id,
                    "retry_count": 0,
                    "connect_attempt_id": str(uuid.uuid4()),
                }, timeout=8)
                wake_ok = rw.status_code == 200
            except Exception:
                pass
        return {
            "ok": sj.get("status") == "assigned",
            "status": sj.get("status"),
            "vm_id": vm_id,
            "vm_state": vm_state,
            "wake_ok": wake_ok,
            "cookies": cur_cookies,
            "cookies_exp": cur_exp,
        }

    def _apply_cookies(self, page: CDP, cookies: dict, expires: dict | None = None):
        """注入 cookie。彻底清空旧账号 cookie 保证隔离，且绝不传入过去时间的 expires 防止 Chromium 丢弃 hatch_vml。"""
        try:
            page.send("Network.clearBrowserCookies")
        except Exception:
            pass
        now = time.time()
        for name, value in cookies.items():
            if not value:
                continue
            exp = (expires or {}).get(name)
            try:
                exp_val = float(exp) if exp and float(exp) > now + 3600 else (now + 7 * 86400)
            except (TypeError, ValueError):
                exp_val = now + 7 * 86400
            for dom in (".muse.ai", "muse.ai"):
                params = {
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": "/",
                    "secure": True,
                    "expires": exp_val,
                }
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass

    def read_cookies(self) -> dict[str, dict]:
        """从当前页面读回 cookie（**包含 httpOnly**，这是网页 JS 做不到的）。

        返回 {name: {"value":..., "expires": unix秒 或 -1}}。
        用途：muse.ai 在访问时会续期部分 cookie，生成完读回来写进账号池，
        账号就不容易过期。
        """
        if not self.page:
            return {}
        try:
            msg = self.page.send("Network.getCookies",
                                 {"urls": [self.cfg.site_url]}, timeout=20)
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict] = {}
        for c in (msg.get("result", {}).get("cookies") or []):
            name = c.get("name")
            if not name:
                continue
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            out[name] = {"value": c.get("value", ""), "expires": exp}
        return out

    def _wait_ws_ready(self, page: CDP, timeout: float = 15.0) -> bool:
        """等待 muse.ai 页面完成 React hydration 且不再处于 Connecting... 状态。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = page.js("""(function(){
                    if (document.readyState !== 'complete') return 'loading';
                    if (!document.querySelector('textarea')) return 'no-ta';
                    var h = document.querySelector('[data-hatch-shell-hydration-state]');
                    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
                    var b = document.body ? (document.body.innerText || '') : '';
                    if (b.indexOf('Connecting...') !== -1) return 'connecting';
                    return 'ready';
                })()""")
                if st == "ready":
                    return True
            except Exception:
                pass
            time.sleep(0.08)
        return False

    def reset_thread(self, for_chat: bool = False):
        """关闭残留弹窗并确保处于干净会话且 WebSocket 已就绪。
        对于纯文本对话（for_chat=True），若当前热页面无附件、无卡死且气泡数较少，直接复用现有热连接以实现 2s 级秒回。"""
        if not self.page:
            return
        try:
            needs_nav = self.page.js("""(function(forChat){
                var d = document.querySelector('[role="dialog"]');
                if (d) {
                    var b = d.querySelector('button[aria-label*="close" i], button');
                    if (b) b.click();
                }
                var scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
                var bubbleCount = scope ? scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length : 0;
                var hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
                var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                    || document.querySelector('button[aria-label*="Stop" i]')
                    || document.querySelector('button[aria-label*="停止"]'));
                var bodyTxt = document.body ? (document.body.innerText || '') : '';
                var hasStuck = bodyTxt.indexOf('Still sending') !== -1 || bodyTxt.indexOf('Connecting...') !== -1;
                if (hasStop || hasStuck || hasAtts) return true;
                if (forChat) {
                    return bubbleCount >= 24;
                }
                return (window.location.pathname !== '/thread/new') || bubbleCount > 0;
            })(%s)""" % ("true" if for_chat else "false"))
            if needs_nav:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                t_end = time.time() + 10.0
                while time.time() < t_end:
                    time.sleep(0.08)
                    ready = self.page.js("""(function(){
                        return document.readyState === 'complete'
                            && !!document.querySelector('textarea')
                            && document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length === 0;
                    })()""")
                    if ready:
                        break
                self._wait_ws_ready(self.page, timeout=12.0)
        except Exception:
            pass

    def current_thread_id(self) -> str | None:
        """当前页面所在的 Muse 会话 ID；仍在 /thread/new 时返回 None。"""
        try:
            path = self.page.js("window.location.pathname") or ""
        except Exception:  # noqa: BLE001
            return None
        m = re.match(r"^/thread/([0-9a-f-]{36})/?$", str(path))
        return m.group(1) if m and valid_thread_id(m.group(1)) else None

    # 打开会话的总等待时间（秒）。上一段视频刚完成时 Muse 仍可能显示 Stop 或在懒加载历史视频；
    # 25 秒常常不够（videoaiaff 实测 2026-12-07：4 次接续里 2 次超时退回新会话）；60 秒时几乎每次接续都因
    # still-generating 退回新会话，等 3 分钟实测也没用（Stop 一直不消失），现在不再等 Stop，默认 60 秒只用于页面与历史加载。
    THREAD_OPEN_TIMEOUT = float(os.environ.get("MUSE2API_THREAD_OPEN_TIMEOUT", "60") or 60)

    def open_thread(self, thread_id: str, timeout: float | None = None, need_video: bool = True) -> bool:
        """打开已有会话以便接着生成。等到历史消息与其中的视频附件都加载稳定后才返回 True，
        这样旧视频不会被误认为新成品；打不开（会话不存在/属于别的账号/仍在生成）时返回 False。
        第一次等待超时后会重新导航一次再等；失败时在日志里写明卡在哪个条件上。
        need_video=False（补取用）：会话里还没有任何视频也算打开（第一段就因额度用完没做出来时，会话只有文字，
        以前永远打不开，也就看不到 Muse 的额度提示；videoaiaff 2026-12-26）。"""
        if not self.page or not valid_thread_id(thread_id):
            return False
        target = "/thread/" + thread_id
        total = float(timeout if timeout is not None else self.THREAD_OPEN_TIMEOUT)
        t_end = time.time() + total
        reason = "not-started"
        for attempt in (1, 2):
            # 第一次用 60% 的时间；第二次重新导航（强制刷新页面），用剩下的时间。
            attempt_end = time.time() + total * 0.6 if attempt == 1 else t_end
            try:
                self.page.js("""(function(){
                    var d = document.querySelector('[role="dialog"]');
                    if (d) { var b = d.querySelector('button[aria-label*="close" i], button'); if (b) b.click(); }
                })()""")
                if attempt == 2 or (self.page.js("window.location.pathname") or "").rstrip("/") != target:
                    self.page.send("Page.navigate", {"url": "https://muse.ai" + target})
                last, stable = None, 0
                while time.time() < attempt_end:
                    time.sleep(0.5)
                    state = self.page.js("""(function(){
                        var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                            || document.querySelector('button[aria-label*="Stop" i]'));
                        var bubbles = document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length;
                        return JSON.stringify({path: window.location.pathname.replace(/\\/$/, ''),
                            ready: document.readyState === 'complete' && !!document.querySelector('textarea'),
                            stop: hasStop, bubbles: bubbles});
                    })()""")
                    st = json.loads(state) if state else {}
                    if st.get("path") != target:
                        reason = "path=" + str(st.get("path"))[:60]
                    elif not st.get("ready"):
                        reason = "page-not-ready"
                    elif not st.get("bubbles"):
                        reason = "no-messages"
                    else:
                        reason = ""
                    if reason:
                        last, stable = None, 0
                        continue
                    # 业主决定（2026-12-07）：只看视频是否已出，不看 Stop 按钮——Muse 在视频交付后
                    # 3 分钟以上仍显示 Stop，等它没有意义。记下 Stop 是否还在，发送失败时好退回新会话。
                    self._thread_stop_shown = bool(st.get("stop"))
                    self._scroll_bottom()
                    snap = (st.get("bubbles"), sum(1 for a in self.attachments() if _is_video_att(a) or _is_video_slot(a)))
                    reason = "no-video-in-history" if not snap[1] else "settling"
                    stable = stable + 1 if snap == last else 0
                    last = snap
                    if (stable >= 3 and snap[1] > 0) or (stable >= 8 and not need_video):
                        self._wait_ws_ready(self.page, timeout=12.0)
                        if attempt == 2:
                            log.info("会话 %s 第二次打开成功", thread_id)
                        return True
            except Exception as exc:  # noqa: BLE001
                reason = "error: " + str(exc)[:120]
            if time.time() >= t_end:
                break
            if reason == "still-generating":
                self._log_chat_state("still-generating", thread_id)
            log.info("会话 %s 第一次打开未就绪（%s），重新加载再试", thread_id, reason)
        if reason == "still-generating":
            self._log_chat_state("still-generating", thread_id)
        log.warning("打开会话 %s 失败（%.0f 秒）：%s", thread_id, total, reason)
        return False

    _STOP_JS = ("(function(){var b=document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
                "||document.querySelector('button[aria-label*=\"Stop\" i]')||document.querySelector('button[aria-label*=\"停止\"]');"
                "if(!b)return 'none';if(arguments[0]){b.click();return 'clicked';}return 'present';})")

    def stop_if_shown(self, wait: float = 6.0) -> str:
        """视频已在会话里时 Muse 仍可能显示 Stop task（实测 3 分钟以上不消失，业主 2026-12-07）：
        直接点 Stop，再等它消失，这样下一段才能发出去。返回 none / stopped / still-shown。"""
        try:
            if self.page.js(self._STOP_JS + "(false)") == "none":
                return "none"
            self.page.js(self._STOP_JS + "(true)")
            t_end = time.time() + wait
            while time.time() < t_end:
                time.sleep(0.4)
                if self.page.js(self._STOP_JS + "(false)") == "none":
                    log.info("已点 Stop 并确认消失，继续发送下一段")
                    return "stopped"
            log.warning("已点 Stop，但 %.0f 秒后按钮仍在", wait)
            return "still-shown"
        except Exception as exc:  # noqa: BLE001
            log.warning("点 Stop 失败：%s", str(exc)[:120])
            return "error"

    def ensure_page(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        if self.page is not None and (account_id is None or getattr(self, "current_acc_id", None) == account_id):
            try:
                if self.page.js("!!document.querySelector('textarea')"):
                    return self.page
            except Exception:
                pass
        self._close_page()
        # 仅当距离上次 HTTP 续签超过 10 分钟时才在主链路调用 /api/session，避免每次切号重复阻塞
        last_map = getattr(self, "_last_http_renew", None)
        if last_map is None:
            last_map = {}
            self._last_http_renew = last_map
        now_ts = time.time()
        if not account_id or (now_ts - last_map.get(account_id, 0) > 600):
            try:
                renewed = self.renew_session_http(cookies, expires, wake_vm=True)
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if account_id:
                    last_map[account_id] = now_ts
            except MuseAuthError:
                raise
            except Exception as e:
                log.warning("预续签 /api/session 失败（继续尝试浏览器加载）: %s", e)

        page = self._open_page()
        self._apply_cookies(page, cookies, expires)
        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        for _ in range(self.cfg.login_wait * 2):
            time.sleep(0.15)
            try:
                if page.js("!!document.querySelector('textarea')"):
                    self.page = page
                    self.current_acc_id = account_id
                    self._wait_ws_ready(page, timeout=15.0)
                    return page
            except Exception:
                pass
        try:
            if page.js("!!document.querySelector('textarea')"):
                self.page = page
                self.current_acc_id = account_id
                self._wait_ws_ready(page, timeout=15.0)
                return page
        except Exception:  # noqa: BLE001
            pass
        # 区分「会话失效（被踢回登录页）」和「页面加载卡住」，错误提示才能对症
        try:
            body = (page.js("document.body.innerText.slice(0,1200)") or "").lower()
        except Exception:  # noqa: BLE001
            body = ""
        self._close_page()
        if re.search(r"log in|sign in|create an account|登录|use another account", body):
            raise MuseAuthError("会话已被 muse.ai 登出（可能被其它登录挤掉或触发风控），"
                                "请用浏览器扩展重新导入 cookie")
        raise MuseGenerationError("muse.ai 页面加载超时（未出现聊天输入框），请检查服务器网络后重试；未确认会话失效")

    def close_current_page(self):
        """显式释放当前线程所持有的页面和隔离上下文。"""
        self._close_page()

    def refresh(self, cookies: dict, expires: dict | None = None):
        self._close_page()
        return self.ensure_page(cookies, expires)

    # ---------------- 额度查询（Settings 面板） ----------------
    # muse.ai 的额度在底部 Settings 菜单 → Settings 项 → 设置面板的
    # General → Usage 区块里，形如：
    #   Free plan
    #   Weekly limit resets on Sep 30
    #   1% used
    #   Additional tokens / Never expires / 0% used (2B tokens left)
    def _click_point(self, x: int, y: int):
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": x, "y": y,
                            "button": "left", "clickCount": 1})

    _CLICK_JS = (
        "(function(){var sel=%s;"
        "var b=[...document.querySelectorAll(sel)]"
        ".filter(function(x){return x.offsetParent!==null;})[0];"
        "if(!b)return null;var r=b.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    def quota(self, cookies: dict, expires: dict | None = None) -> dict:
        """打开 Settings 面板读额度。返回结构化 dict；读不到时 raise。"""
        self.ensure_page(cookies, expires)
        p = self.page
        time.sleep(1)

        # 1) 点左下角 Settings 按钮（aria-label=Settings）
        raw = p.js(self._CLICK_JS % json.dumps('button[aria-label="Settings"]'))
        if not raw:
            raise MuseGenerationError("找不到 Settings 按钮")
        pt = json.loads(raw)
        self._click_point(pt["x"], pt["y"])
        time.sleep(1.6)

        # 2) 点弹出的菜单里文本为 Settings 的项
        raw = p.js(
            "(function(){"
            "var els=[...document.querySelectorAll('div,span,li,[role=menuitem],button')]"
            ".filter(function(e){return e.offsetParent!==null"
            "&&(e.textContent||'').trim()==='Settings'"
            "&&e.getAttribute('aria-label')!=='Settings'"
            "&&e.children.length<=3;});"
            "if(!els.length)return null;"
            "var el=els[els.length-1];var r=el.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.x+r.width/2),"
            "y:Math.round(r.y+r.height/2)});})()")
        if not raw:
            raise MuseGenerationError("Settings 菜单未弹出")
        pt = json.loads(raw)
        self._click_point(pt["x"], pt["y"])
        time.sleep(3.0)

        # 3) 读设置面板文本
        txt = ""
        for _ in range(6):
            txt = p.js(
                "(function(){var d=document.querySelector('[role=dialog],[aria-modal=true]');"
                "return d?(d.innerText||''):'';})()") or ""
            if "Usage" in txt or "used" in txt:
                break
            time.sleep(1.2)

        # 4) 关闭面板（Escape）
        for t in ("keyDown", "keyUp"):
            p.send("Input.dispatchKeyEvent",
                   {"type": t, "key": "Escape", "code": "Escape",
                    "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27})
        time.sleep(0.5)

        return self._parse_quota(txt)

    @staticmethod
    def _parse_quota(txt: str) -> dict:
        """从设置面板文本解析额度字段。"""
        lines = [ln.strip() for ln in (txt or "").split("\n") if ln.strip()]
        out: dict = {"raw": "\n".join(lines[:40])}
        # 计划名：Free plan / xxx plan
        for ln in lines:
            m = re.match(r"^(.+?)\s*plan$", ln, re.I)
            if m:
                out["plan"] = ln
                break
        # Weekly limit resets on Sep 30
        m = re.search(r"Weekly limit resets? on (.+)", txt or "")
        if m:
            out["weekly_reset"] = m.group(1).strip()
        # 周用量：第一个 "N% used"（出现在 plan 行之后）
        m = re.search(r"(\d+)%\s*used", txt or "")
        if m:
            out["weekly_used_pct"] = int(m.group(1))
        # 额外代币："0% used (2B tokens left)"
        m = re.search(r"(\d+)%\s*used\s*\(([^)]+)\)", txt or "")
        if m:
            out["extra_used_pct"] = int(m.group(1))
            out["extra_left"] = m.group(2).strip()
        if "Never expires" in (txt or ""):
            out["extra_expires"] = "never"
        out["found"] = bool(out.get("plan") or "weekly_used_pct" in out)
        return out

    # ---------------- 附件（生成结果） ----------------
    _ATT_JS = (
        "(function(){"
        "var list = []; var seen = new Set();"
        "var users = document.querySelectorAll('[class*=chat-user-bubble]');"
        "var lastUser = users.length ? users[users.length-1] : null;"
        "var lastUserFresh = !!(lastUser && !lastUser.closest('[data-m2a-sent]') && !lastUser.hasAttribute('data-m2a-sent'));"
        # agentAfter：最后一条用户消息之后的 Muse 回复气泡数。0 表示 Muse 还没回复本次消息，此时页面上的任何视频都不是本次成品。
        "var agentAfter = [].slice.call(document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"]'))"
        "  .filter(function(b){ return !lastUser || (lastUser.compareDocumentPosition(b) & 4); }).length;"
        "function addEl(el, tid){"
        "  if(!el || seen.has(el)) return;"
        "  seen.add(el);"
        "  if(el.closest('form, [class*=chat-user-bubble], [class*=\"group/msg\"]')) return;"
        "  var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);"
        "  var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);"
        "  var isVid = (tid || '').includes('video') || !!v;"
        "  var primary = isVid ? (v || img) : (img || v);"
        "  var src = primary ? (primary.currentSrc || primary.src || '') : '';"
        "  if(src && !seen.has(src)){"
        "    seen.add(src);"
        "    list.push({"
        "      tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),"
        "      hasVideo: !!v,"
        "      hasImg: !!img,"
        "      src: src,"
        "      vSrc: v ? (v.currentSrc || v.src || '') : '',"
        "      iSrc: img ? (img.currentSrc || img.src || '') : '',"
        "      w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,"
        "      h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0,"
        "      afterUser: lastUser ? !!(lastUser.compareDocumentPosition(el) & 4) : true,"
        "      userFresh: lastUserFresh,"
        "      agentAfter: agentAfter"
        "    });"
        "  }"
        "}"
        "document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]').forEach(function(a){ addEl(a, a.getAttribute('data-testid')); });"
        "document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img, div[class*=\"hatch-agent-bubble-bg\"] video').forEach(function(m){"
        "  var s = m.currentSrc || m.src || '';"
        "  if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');"
        "});"
        "document.querySelectorAll('[role=\"dialog\"] video').forEach(function(v){"
        "  var s = v.currentSrc || v.src || '';"
        "  if(!s || seen.has(s)) return;"
        "  seen.add(s);"
        "  list.push({tid:'dialog-video', hasVideo:true, hasImg:false, src:s, vSrc:s, iSrc:'',"
        "    w:v.videoWidth||0, h:v.videoHeight||0, afterUser:true, userFresh:lastUserFresh, agentAfter:agentAfter});"
        "});"
        "return JSON.stringify(list);"
        "})()"
    )

    # 视频块只有封面、<video> 迟迟不挂上时（实测 2026-12-11：封面是 blob 图，点开才出现播放器），
    # 点开最新一条视频块，让 Muse 把真正的视频放进弹窗；弹窗里的 <video> 由 _ATT_JS 当作成品。
    _MOUNT_JS = (
        "(async function(){"
        "if(document.querySelector('[role=\"dialog\"] video')) return 'open';"
        "var slots=document.querySelectorAll('[data-testid=\"hatch-chat-attachment-presentation-video\"]');"
        "var a=slots.length?slots[slots.length-1]:null; if(!a) return 'none';"
        # 只点开最后一条用户消息之后（Muse 对本次消息的回复里）的视频块：接续会话里，上一段的视频块绝不能被当成本次成品点开。
        "var us=document.querySelectorAll('[class*=chat-user-bubble]'); var lu=us.length?us[us.length-1]:null;"
        "if(lu && !(lu.compareDocumentPosition(a) & 4)) return 'none';"
        "if(a.querySelector('video')) return 'mounted';"
        "a.scrollIntoView({block:'center'});"
        "await new Promise(function(r){setTimeout(r,600);});"
        "var m=a.querySelector('[data-hatch-thread-media]')||a; m.click();"
        "for(var i=0;i<16;i++){await new Promise(function(r){setTimeout(r,250);});"
        "var v=document.querySelector('[role=\"dialog\"] video'); if(v&&(v.currentSrc||v.src)) return 'opened';}"
        "return 'timeout';})()"
    )

    def close_dialogs(self) -> None:
        try:
            self.page.js("(function(){var d=document.querySelector('[role=\"dialog\"]');"
                         "if(d){var b=d.querySelector('button[aria-label*=\"close\" i], button'); if(b) b.click();}})()")
        except Exception:  # noqa: BLE001
            pass

    def mount_video(self) -> str:
        """none / mounted / open / opened / timeout / error。只点开，不发送、不删除任何内容。"""
        try:
            r = self.page.js(self._MOUNT_JS)
            return str(r or "none")
        except Exception as exc:  # noqa: BLE001
            log.warning("点开视频块失败：%s", str(exc)[:120])
            return "error"

    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 发送 ----------------
    # 检查「文字真的进了输入框 + Send 按钮真的被渲染出来」。
    # 两个条件缺一不可：Send 按钮只有 React state 里有文字才会渲染 ——
    # 它在，就说明 React 真的收到了输入（不是 DOM value 被改了而已）。
    _SEND_STATE_JS = (
        "(function(){var ta=document.querySelector('textarea');"
        "var b=[...document.querySelectorAll('button,[role=button]')]"
        ".find(function(x){return /send/i.test(x.getAttribute('aria-label')||'');});"
        "return JSON.stringify({v:ta?ta.value:'',btn:b?(b.disabled?2:1):0});})()"
    )

    def _send(self, prompt: str):
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("找不到聊天输入框")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        # （对于 DeepSeek/Codex 等 100KB+ 超长上下文，直接走原型 setter 仅需 <1s，避免 Input.insertText 逐字注入卡死）
        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self.page.js(
                "(function(){var b=[...document.querySelectorAll('button,[role=button]')]"
                ".filter(function(x){return x.offsetParent!==null;})"
                ".find(function(x){return /发送|send/i.test(x.getAttribute('aria-label')||'')"
                "||/发送|send/i.test(x.getAttribute('data-testid')||'')"
                "||/send/i.test(x.innerText||'');});"
                "if(!b)return 'no-button';"
                "if(b.disabled)return 'disabled';"
                "b.click();return 'clicked';})()")
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    # ---------------- 等待生成 ----------------
    def _last_attachment(self) -> dict | None:
        atts = self.attachments()
        return atts[-1] if atts else None

    def _scroll_bottom(self):
        """滚到聊天底部。muse.ai 的聊天滚动容器是内层 div（不是 document），
        虚拟列表按滚动位置渲染节点 —— 不滚到底，新消息根本不在 DOM 里。"""
        try:
            self.page.js(
                "(function(){"
                "var els=[...document.querySelectorAll('*')].filter(function(e){"
                "var s=getComputedStyle(e);"
                "return (s.overflowY==='auto'||s.overflowY==='scroll')"
                "&&e.scrollHeight>e.clientHeight+100;});"
                "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
                "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
                "var s=document.scrollingElement||document.body;"
                "s.scrollTop=s.scrollHeight;"
                "var el=document.querySelector('textarea');"
                "if(el)el.scrollIntoView({block:'end'});return 1;})()")
        except Exception:  # noqa: BLE001
            pass

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None,
                         min_matching: int = 0, after_last_user: bool = False,
                         require_fresh_user: bool = False) -> dict | None:
        # after_last_user：只认最后一条用户消息之后（即 Muse 对它的回复里）的附件，不靠附件计数。
        # Muse 会把长会话里较早的消息卸载出 DOM，计数因此可能永远不增加（实测第 4 段卡死）。
        # require_fresh_user：最后一条用户消息必须是本次发出的（发送前已有的用户气泡都打了 data-m2a-sent）。
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_mount = 0.0
        last_txt, txt_stable = "", 0
        quota_seen, quota_n, last_quota_check = "", 0, 0.0
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("客户端已断开连接，终止生成任务")
            time.sleep(0.6)
            self._scroll_bottom()
            atts = self.attachments()
            if (expect == "video" and time.time() - last_mount >= 6.0
                    and not any(_is_video_att(a) for a in atts) and any(_is_video_slot(a) for a in atts)):
                last_mount = time.time()
                mounted = self.mount_video()
                log.info("视频块未挂上 <video>，已尝试点开：%s", mounted)
                if mounted in ("opened", "open"):
                    atts = self.attachments()
            # 严格按期望类型挑选附件，绝不接受跨模态兜底（如将视频请求降级为图片封面）
            matching_atts = []
            for a in atts:
                tid = (a.get("tid") or "").lower()
                has_video = bool(a.get("hasVideo"))
                src = a.get("src") or ""
                v_src = a.get("vSrc") or ""
                if expect == "video":
                    # tid 含 "video" 不足以命中：muse 会先把 data-testid 标成
                    # ...-presentation-video，此时 <video> 可能尚未挂上，_ATT_JS 的
                    # primary = v || img 会退回封面 img，src/w/h 全是静帧。
                    # 只认真正的视频源（vSrc / hasVideo / 视频扩展名）。
                    is_match = (
                        has_video
                        or bool(v_src)
                        or src.endswith((".mp4", ".webm", ".mov"))
                    )
                else:
                    is_match = ("image" in tid) or (not has_video and not src.endswith((".mp4", ".webm", ".mov")))
                if is_match:
                    matching_atts.append(a)

            if after_last_user:
                # 发送后（require_fresh_user）还须 Muse 已回复本次消息（agentAfter>0），且不是发送前页面上已有的媒体
                # （videoaiaff 2026-12-12：接续会话里第 2 段在 Muse 尚未回复时就取走了第 1 段的视频，两段一模一样）。
                fresh = [a for a in matching_atts if a.get("afterUser")
                         and (not require_fresh_user or (a.get("userFresh") and (a.get("agentAfter") is None or a.get("agentAfter") > 0)))
                         and not ({a.get("src"), a.get("vSrc")} & (baseline_sources - {""}))]
                # 同一回复里若出现多个（Muse 重做了一次），取最早的那个。
                att = fresh[0] if fresh else None
                if att:
                    check_src = (att.get("vSrc") or "") if expect == "video" else (att.get("src") or "")
                    if expect == "video" and not check_src and (att.get("src") or "").endswith((".mp4", ".webm", ".mov")):
                        check_src = att.get("src")
                    if check_src:
                        if (att.get("w") or 0) > 0 and (att.get("h") or 0) > 0:
                            return att
                        if check_src == stable_src:
                            stable_n += 1
                        else:
                            stable_src, stable_n = check_src, 0
                        if stable_n >= 1:
                            return att
                att = None
            # 接续会话时页面里已有旧视频：只有附件数真正增加才算出了新成品（旧视频换签名 URL 不算）。
            elif len(matching_atts) >= max(1, min_matching):
                att = matching_atts[-1]
            else:
                att = None
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                # 视频任务禁止用封面 src 冒充成品；无 vSrc 时仅接受显式视频后缀的 src
                if expect == "video":
                    check_src = v_src if v_src else (
                        src if src.endswith((".mp4", ".webm", ".mov")) else ""
                    )
                else:
                    check_src = src
                if check_src and check_src not in baseline_sources:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
            elapsed = time.time() - t_start
            # 额度用完：Muse 用卡片或文字说明，不再出视频。与附件数、Stop 按钮无关（实测会话里另有一个 markdown 文件，
            # 旧判断因此失效，白等 8 分钟再补取 20 分钟）。同一条提示连续看到约 6 秒才算，给可能同时到达的视频留时间。
            if expect == "video" and after_last_user and time.time() - last_quota_check >= 2.0:
                last_quota_check = time.time()
                said = self._quota_after_last_user(require_fresh_user)
                quota_n = quota_n + 1 if said and said == quota_seen else 0
                quota_seen = said
                if said and quota_n >= 3:
                    raise MuseQuotaExhausted(f"账号视频额度已用完: {said[:160]}")
            if on_progress:
                prog = min(92, int(25 + elapsed * 1.0))
                try:
                    on_progress(prog)
                except Exception:
                    pass
            try:
                st_raw = self.page.js("""(function(){
                    var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
                        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
                    var lastTxt = bs.length ? (bs[bs.length-1].innerText||'').trim() : '';
                    var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                        || document.querySelector('button[aria-label*="Stop" i]')
                        || document.querySelector('button[aria-label*="停止"]'));
                    var tail = document.body ? (document.body.innerText||'').slice(-700) : '';
                    return JSON.stringify({cnt: bs.length, txt: lastTxt, stop: hasStop, tail: tail});
                })()""")
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            tail = st.get("tail") or ""
            if re.search(r"额度不足|积分不足|out of credits|达到上限|token limit", tail):
                raise MuseGenerationError("账号额度不足")
            # Sidebar/stale connection text does not prove this generation failed.
            # The caller's generation deadline remains the bounded timeout.
            # 快速失败：如果助手已经完成了纯文字回复（无 Stop 按钮且无新附件），且并非正在生成媒体的报告
            cur_cnt = st.get("cnt") or 0
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and len(atts) <= base_att_cnt:
                # 检查是否包含媒体文件生成关键词（如 .webp, .png, .mp4, imagine_media 等），若是则说明正在产出媒体，绝不能误判为纯文本拒答
                is_media_report = bool(re.search(r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|generated\s+.*image|verified\s+generated|artifact", cur_txt, re.I))
                if not is_media_report:
                    if cur_txt == last_txt:
                        txt_stable += 1
                    else:
                        last_txt, txt_stable = cur_txt, 0
                    if txt_stable >= 15 and elapsed > 8.0:
                        if is_quota_reply(cur_txt):
                            raise MuseQuotaExhausted(f"账号视频额度已用完: {cur_txt[:120]}")
                        raise MuseGenerationError(f"模型未生成媒体，仅返回文本: {cur_txt[:120]}")
                else:
                    txt_stable = 0
            else:
                txt_stable = 0
        return None

    # ---------------- 取字节 ----------------
    _EXTRACT_JS = r"""
    (async function(src, expect){
      try{
        var u = src;
        if(!u) return JSON.stringify({ok:false,err:'no-media-src'});
        var r = await fetch(u);
        if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
        var b = await r.blob();
        var ab = await b.arrayBuffer();
        var bytes = new Uint8Array(ab);
        var s = '';
        for(var i=0; i<bytes.length; i+=65536){
          s += String.fromCharCode.apply(null, bytes.subarray(i, i+65536));
        }
        return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:u, b64:btoa(s)});
      }catch(e){
        return JSON.stringify({ok:false, err:String(e)});
      }
    })(%s, %s)
    """

    # ---------------- 文本 / 代码对话 ----------------
    _AGENT_TEXT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "for(var i=bs.length-1;i>=0;i--){"
        "var cs=bs[i].className||'';"
        "if(/hatch-agent-bubble-bg/.test(cs))return bs[i].innerText||'';}"
        "return '';})()"
    )
    _USER_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/chat-user-bubble/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _AGENT_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/hatch-agent-bubble-bg/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _POLL_CHAT_JS = (
        "(function(){"
        "var els=[...document.querySelectorAll('*')].filter(function(e){"
        "var s=getComputedStyle(e);"
        "return (s.overflowY==='auto'||s.overflowY==='scroll')&&e.scrollHeight>e.clientHeight+100;});"
        "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
        "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
        "var scope=document.querySelector('main,[class*=\"chat-scroll\"],[class*=\"hatch-chat-scroll\"]')||document.body;"
        "var bs=[].slice.call(scope.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var nonEmpty=bs.filter(function(b){return ((b.innerText||'').trim().length)>0;});"
        "var txt=nonEmpty.length?(nonEmpty[nonEmpty.length-1].innerText||'').trim():'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:nonEmpty.length,total:bs.length,txt:txt,stop:stop});})()"
    )

    def _agent_text(self) -> str:
        """最后一个助手气泡的文本（取不到就返回空串）。"""
        try:
            return (self.page.js(self._AGENT_TEXT_JS) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self._AGENT_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _user_count(self) -> int:
        try:
            return int(self.page.js(self._USER_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _poll_chat(self) -> tuple[int, str, bool]:
        try:
            raw = self.page.js(self._POLL_CHAT_JS)
            if raw:
                d = json.loads(raw)
                return int(d.get("cnt") or 0), (d.get("txt") or "").strip(), bool(d.get("stop"))
        except Exception:
            pass
        return 0, "", False

    def chat_stream(self, cookies: dict, prompt: str, expires: dict | None = None,
                    timeout: int | None = None, account_id: str | None = None,
                    stop_event=None):
        """发一条消息，流式 yield 增量文本。"""
        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=True)
        base_agent, base_text, _ = self._poll_chat()
        self._send(prompt)

        t_sent = time.time()
        deadline = t_sent + timeout
        first_token_deadline = min(deadline, t_sent + 40.0)
        sent, last, stable = "", None, 0
        got_first = False

        # 1. 等待助手生成并开始吐字（高频 60ms 采样，捕获到首批增量文字瞬间 yield 出去）
        while time.time() < first_token_deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur or (cnt <= base_agent and cur == base_text):
                if time.time() - t_sent > 14.0:
                    try:
                        tail = self.page.js("document.body.innerText.slice(-500)") or ""
                    except Exception:
                        tail = ""
                    if "Still sending" in tail or "Connecting..." in tail:
                        raise MuseGenerationError("云端 VM 连接超时 (Still sending)")
                continue

            delta = cur[len(sent):] if cur.startswith(sent) else cur
            if delta:
                sent = cur
                yield delta
                last = cur
                got_first = True
                break

        if not got_first:
            raise MuseGenerationError("等待助手首字响应超时")

        # 2. 持续捕获增量文本
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur:
                continue

            if cur != last:
                delta = cur[len(sent):] if cur.startswith(sent) else cur
                if delta:
                    sent = cur
                    yield delta
                last, stable = cur, 0
            else:
                stable += 1
                # Stop 按钮消失说明前端生成彻底结束，连续 3 次（约 0.18s）无新文本即正常退出
                if not has_stop and stable >= 3:
                    return
                # Stop 按钮仍在时绝不过早截断（模型思考、代码块或网络抖动），允许等待至 stable >= 80（约 5s）防卡死
                if has_stop and stable >= 80:
                    return

        raise MuseGenerationError("等待助手回复超时")

    def chat(self, cookies: dict, prompt: str, expires: dict | None = None,
             timeout: int | None = None, account_id: str | None = None) -> str:
        """发一条消息，返回完整回复文本（非流式）。"""
        out = ""
        for chunk in self.chat_stream(cookies, prompt, expires, timeout, account_id=account_id):
            out += chunk
        return out

    def ask_video_limit(self, cookies: dict, expires: dict | None = None, account_id: str | None = None,
                        timeout: int = 90) -> tuple[str, int | None, str]:
        """在新会话里问 Muse 何时能再做视频（只发文字，不生成）。返回 (now/later/unknown, 时间, 原话)。"""
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=False)
        self._clear_attachments()
        base = self._agent_count()
        question = LIMIT_QUESTION.format(now=time.strftime("%Y-%m-%dT%H:%M", time.gmtime()))
        if self._send(question) not in ("clicked", "enter-sent"):
            raise MuseGenerationError("额度询问发送未确认")
        deadline, text = time.time() + timeout, ""
        while time.time() < deadline:
            time.sleep(1.0)
            cnt, text, _stop = self._poll_chat()
            if cnt > base and LIMIT_ANSWER.search(text):
                time.sleep(1.5)  # 等第二行说明写完
                text = self._poll_chat()[1] or text
                break
        kind, at = parse_limit_answer(text)
        return kind, at, re.sub(r"\s+", " ", text)[:200]

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        last = "未知"
        for _ in range(retries):
            raw = self.page.js(self._EXTRACT_JS % (json.dumps(src), json.dumps(expect)),
                               await_promise=True, timeout=600)
            try:
                info = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                info = {"ok": False, "err": f"解析失败 {str(raw)[:150]}"}
            if info.get("ok"):
                return base64.b64decode(info["b64"]), info.get("mime", ""), info.get("url", "")
            last = info.get("err", "未知")
            time.sleep(2)
        raise MuseGenerationError(f"未能取回生成结果: {last}")

    # ---------------- 下载兜底 ----------------
    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        before = set(os.listdir(self.cfg.download_dir))
        # ponytail: fail closed when the selected result has no local download;
        # never click an unrelated/global button that can return the upload.
        clicked = self.page.js("""(function(src){
            var media=[...document.querySelectorAll('img,video')]
                .find(m=>(m.currentSrc||m.src||'')===src);
            var node=media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if(!node) return 'none';
            node=node.closest('[class*="group/widget-presentation"]')||node;
            var b=[...node.querySelectorAll('button,[role=button]')]
                .find(x=>/下载|保存|download/i.test(x.getAttribute('aria-label')||''));
            if(!b) return 'none';
            b.click();return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked == "none":
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            new = [f for f in (set(os.listdir(self.cfg.download_dir)) - before)
                   if not f.endswith(".crdownload")]
            if new:
                p = os.path.join(self.cfg.download_dir, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(self.cfg.download_dir, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    @staticmethod
    def _normalize_image(img: str) -> tuple[str, str]:
        """将各种形态的图片输入归一为 (base64_str, mime_type)。"""
        if not img:
            return "", "image/png"
        img = str(img).strip()
        if img.startswith("data:"):
            parts = img.split(",", 1)
            mime = "image/png"
            if ";" in parts[0]:
                mime = parts[0].split(";")[0].replace("data:", "").strip()
            return (parts[1].strip() if len(parts) > 1 else ""), mime
        if img.startswith("http://") or img.startswith("https://"):
            try:
                req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                    mime = resp.headers.get_content_type() or "image/png"
                    return base64.b64encode(data).decode("ascii"), mime
            except Exception as e:
                log.warning("下载远程参考图失败: %s", e)
                return "", "image/png"
        if os.path.isfile(img):
            try:
                with open(img, "rb") as f:
                    data = f.read()
                    mime = mimetypes.guess_type(img)[0] or "image/png"
                    return base64.b64encode(data).decode("ascii"), mime
            except Exception as e:
                log.warning("读取本地参考图失败: %s", e)
                return "", "image/png"
        return img, "image/png"

    def _clear_attachments(self):
        """清除聊天输入框里遗留的附件缩略图（兼容中/英文 UI）。"""
        try:
            self.page.js(
                "(function(){"
                "var btns=Array.from(document.querySelectorAll('button[aria-label]')).filter(function(b){"
                "var al=b.getAttribute('aria-label')||'';"
                "return /remove\\s*attachment|移除附件|删除附件|移除|删除/i.test(al);"
                "});"
                "btns.forEach(function(b){b.click();});"
                "Array.from(document.querySelectorAll('input[type=\"file\"]')).forEach(function(inp){inp.value='';});"
                "return btns.length;"
                "})()")
            time.sleep(0.3)
        except Exception:
            pass

    def _attach_image(self, image_data: str):
        """将参考图通过 DataTransfer 附加到输入框，杜绝使用旧历史图片。"""
        if not image_data:
            return
        b64, mime = self._normalize_image(image_data)
        if not b64:
            raise MuseGenerationError("参考图读取失败，已停止生成")

        self._clear_attachments()

        _INJECT_JS = """
        (function(b64, mime) {
            try {
                var byteChars = atob(b64);
                var byteNumbers = new Array(byteChars.length);
                for (var i = 0; i < byteChars.length; i++) {
                    byteNumbers[i] = byteChars.charCodeAt(i);
                }
                var byteArray = new Uint8Array(byteNumbers);
                var blob = new Blob([byteArray], {type: mime});
                var ext = mime.split('/')[1] || 'png';
                if (ext === 'jpeg') ext = 'jpg';
                var file = new File([blob], 'reference_image.' + ext, {type: mime});
                // 现网 composer 里可能有多个 file input；优先取位于 composer 内的那个
                var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                if (!inputs.length) return JSON.stringify({ok: false, err: 'no-file-input'});
                var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                var composer = ov ? ov.closest('form') : null;
                var input = null;
                if (composer) {
                    input = inputs.find(function(x){ return composer.contains(x); }) || null;
                }
                if (!input) {
                    // 退而求其次：取不在对话气泡里的那个 input
                    input = inputs.find(function(x){
                        return !x.closest('[class*=chat-user-bubble], [class*="group/msg"]');
                    }) || inputs[0];
                }
                // 有些版本 accept 为空，补上 image/* 让页面接受本次 File
                if (!input.getAttribute('accept')) input.setAttribute('accept', 'image/*');
                var dt = new DataTransfer();
                dt.items.add(file);
                input.files = dt.files;
                input.dispatchEvent(new Event('change', {bubbles: true}));
                input.dispatchEvent(new Event('input', {bubbles: true}));
                return JSON.stringify({ok: true});
            } catch(e) {
                return JSON.stringify({ok: false, err: String(e)});
            }
        })(%s, %s)
        """
        try:
            raw_res = self.page.js(_INJECT_JS % (json.dumps(b64), json.dumps(mime)))
            res_obj = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
            if not res_obj.get("ok"):
                raise MuseGenerationError("附加参考图失败，已停止生成")
        except Exception as e:
            raise MuseGenerationError("附加参考图失败，已停止生成") from e

        # 等待输入框附件确认；历史图片不能证明本次上传成功。
        # 现网 UI 已切中文：确认按钮 aria-label = "附加文件"/"移除附件"；
        # 同时兼容英文（Remove attachment / Attach file），并以 composer 内缩略图兜底。
        deadline = time.time() + 15.0
        while time.time() < deadline:
            has_attached = self.page.js(
                """(function(){
                var btns = Array.from(document.querySelectorAll('button[aria-label]'));
                var hasRemove = btns.some(function(b){
                    return /remove\\s*attachment|移除附件|删除附件/i.test(b.getAttribute('aria-label') || '');
                });
                if (hasRemove) return 'remove';
                // 兜底：composer 内出现附件缩略图（img/video）
                var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                var composer = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
                if (composer) {
                    var media = composer.querySelectorAll('img, video');
                    if (media.length > 0) return 'thumb';
                }
                return '';
                })()"""
            )
            if has_attached:
                break
            time.sleep(0.3)
        else:
            raise MuseGenerationError("参考图上传未确认，已停止生成")
        time.sleep(0.5)
    # ---------------- 主流程 ----------------
    def generate(self, cookies: dict, prompt: str, expect: str = "image",
                 timeout: int = 240, expires: dict | None = None, account_id: str | None = None,
                 on_progress=None, reference_image: str | None = None,
                 stop_event=None, thread_id: str | None = None) -> dict:
        self.ensure_page(cookies, expires, account_id=account_id)
        # thread_id：在该会话里接着生成（同一账号）；打不开就退回新会话，与以前一样。
        continued = bool(thread_id) and self.open_thread(thread_id)
        if continued and getattr(self, "_thread_stop_shown", False):
            self.stop_if_shown()
        if thread_id and not continued:
            log.info("会话 %s 无法接续，改用新会话", thread_id)
        if not continued:
            self.reset_thread(for_chat=False)
        self._scroll_bottom()
        for sending in (1, 2):
            if reference_image:
                self._attach_image(reference_image)
            else:
                self._clear_attachments()
            atts_before = self.attachments()
            baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)}
            base = atts_before[-1] if atts_before else {}
            baseline_src = base.get("src") or ""
            base_agent_cnt = self._agent_count()
            min_matching = 0
            if continued:
                pick = _is_video_att if expect == "video" else (lambda a: not _is_video_att(a))
                min_matching = sum(1 for a in atts_before if pick(a)) + 1
            positional = expect == "video"
            if positional:
                self._mark_sent_user_bubbles()
            sent = self._send(prompt) in ("clicked", "enter-sent")
            if sent:
                break
            if sending == 1 and continued:
                # 接续的会话里 Stop 仍在时可能发不出去：退回新会话再发一次（只发生在确认未发出之后）。
                log.warning("会话接续发送未确认（Stop=%s），改用新会话重发", getattr(self, "_thread_stop_shown", None))
                continued = False
                self.reset_thread(for_chat=False)
                self._scroll_bottom()
                continue
            raise MuseGenerationError("提示词发送未确认，已停止生成")
        # 接续会话：本会话里先前交付过的成品（按内容哈希）绝不再当作本次成品；取到重复的就丢弃，继续等到超时。
        delivered = self._thread_results(thread_id) if continued else set()
        deadline = time.time() + timeout
        while True:
            att = self._wait_attachment(
                baseline_src, max(1, int(deadline - time.time())), expect, on_progress=on_progress,
                base_agent_cnt=base_agent_cnt, base_att_cnt=len(atts_before),
                stop_event=stop_event, baseline_sources=baseline_sources,
                min_matching=min_matching, after_last_user=positional, require_fresh_user=positional
            )
            thread_info = {"thread": self.current_thread_id(), "continued": continued}
            if not att:
                self._debug_dump("no-attachment")
                if positional and thread_info["thread"]:
                    # 提示词已发出：结果可能仍会出现在该会话里，交给调用方用 collect 去取，不在此会话重发。
                    raise MusePendingInThread("等待生成超时，结果可能仍在会话中", thread=thread_info["thread"])
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")
            saved = self._save_attachment(att, expect, thread_info)
            digest = _file_digest(saved.get("path"))
            if not (digest and digest in delivered):
                break
            log.warning("会话 %s 取到的是先前已交付的成品（%s），丢弃并继续等待", thread_info["thread"], att.get("tid"))
            self._discard_duplicate(saved, att, baseline_sources)
            if time.time() >= deadline:
                if positional and thread_info["thread"]:
                    raise MusePendingInThread("会话中只有先前的成品，新成品尚未出现", thread=thread_info["thread"])
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")
        self._remember_result(thread_info["thread"], digest)
        if att.get("tid") == "dialog-video":
            self.close_dialogs()  # 弹窗留着会让下一段（同一会话）又看到这一段的视频
        if positional:
            self._log_chat_state("after-result", thread_info["thread"])
            # 成品已取到，但 Muse 同时说额度已用完：这一段照常交付，之后不再用这个账号做视频。
            said = self._quota_after_last_user(True)
            if is_quota_card(said):
                saved["quota_reached"] = said[:160]
        return saved

    _MARK_SENT_JS = ("(function(){var n=0;document.querySelectorAll('[class*=chat-user-bubble]')"
                     ".forEach(function(b){b.setAttribute('data-m2a-sent','1');n++;});return n;})()")

    def _mark_sent_user_bubbles(self):
        """发送前给已有的用户气泡打标记，之后最后一个未标记的用户气泡就是本次发出的消息。"""
        try:
            self.page.js(self._MARK_SENT_JS)
        except Exception:  # noqa: BLE001
            pass

    _REPLY_STATE_JS = """(function(){
        var users = document.querySelectorAll('[class*=chat-user-bubble]');
        var lastUser = users.length ? users[users.length-1] : null;
        var agents = [].slice.call(document.querySelectorAll('div[class*="hatch-agent-bubble-bg"]'))
            .filter(function(b){ return !lastUser || (lastUser.compareDocumentPosition(b) & 4); });
        var txt = agents.map(function(b){ return (b.innerText||'').trim(); }).filter(Boolean).join('\n');
        var stop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
            || document.querySelector('button[aria-label*="Stop" i]')
            || document.querySelector('button[aria-label*="停止"]'));
        return JSON.stringify({user: !!lastUser, replies: agents.length, txt: txt.slice(-300), stop: stop});
    })()"""

    # 最后一条用户消息之后的每条 Muse 回复（逐条，供额度判断）。fresh：这条用户消息是否本次发出。
    _REPLIES_JS = """(function(){
        var users = document.querySelectorAll('[class*=chat-user-bubble]');
        var lastUser = users.length ? users[users.length-1] : null;
        var agents = [].slice.call(document.querySelectorAll('div[class*="hatch-agent-bubble-bg"]'))
            .filter(function(b){ return lastUser && (lastUser.compareDocumentPosition(b) & 4); });
        var stop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
            || document.querySelector('button[aria-label*="Stop" i]')
            || document.querySelector('button[aria-label*="停止"]'));
        return JSON.stringify({replyList: agents.map(function(b){ return (b.innerText||'').trim().replace(/\\s+/g, ' ').slice(0, 600); }),
            fresh: !!lastUser && !lastUser.hasAttribute('data-m2a-sent'), stop: stop});
    })()"""

    def _quota_after_last_user(self, require_fresh_user: bool = False) -> str:
        """Muse 对最后一条用户消息的回复若说明视频额度已用完，返回那条回复，否则 ''。
        仍显示 Stop 时只认 Muse 自己的卡片（普通文字可能只是台词或还没写完）。"""
        try:
            st = json.loads(self.page.js(self._REPLIES_JS) or "{}")
        except Exception:  # noqa: BLE001
            return ""
        if require_fresh_user and not st.get("fresh"):
            return ""
        said = quota_text(st.get("replyList"))
        return "" if st.get("stop") and not is_quota_card(said) else said

    # 补取只短暂占用浏览器：打开会话最多 25 秒、等成品最多 timeout 秒；没有就交给调用方稍后再来。
    COLLECT_OPEN_TIMEOUT = 25.0

    # 诊断（videoaiaff 2026-12-07）：视频出来后 Muse 常继续显示 Stop 超过 60 秒，接续会话因此改用新会话。
    # 记录此时会话里 Muse 在做什么：最后几条回复、视频数、Stop、页面上的进行中文字、侧栏最新条目。只写日志与调试文件。
    _CHAT_SNAPSHOT_JS = """(function(){
        var users = document.querySelectorAll('[class*=chat-user-bubble]');
        var lastUser = users.length ? users[users.length-1] : null;
        var agents = [].slice.call(document.querySelectorAll('div[class*="hatch-agent-bubble-bg"]'));
        var after = agents.filter(function(b){ return !lastUser || (lastUser.compareDocumentPosition(b) & 4); });
        var vids = [].slice.call(document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"] video'));
        var vidsAfter = vids.filter(function(v){ return !lastUser || (lastUser.compareDocumentPosition(v) & 4); });
        var stopEl = document.querySelector('[data-testid="hatch-composer-stop-button"]')
            || document.querySelector('button[aria-label*="Stop" i]') || document.querySelector('button[aria-label*="停止"]');
        var busy = [].slice.call(document.querySelectorAll('main *')).filter(function(e){
            return e.children.length === 0 && /\\b(Searching|Saving|Recording|Rendering|Generating|Thinking|Working|Creating|Updating|memory)\\b/i.test(e.textContent || '');
        }).map(function(e){ return (e.textContent || '').trim().slice(0, 80); }).slice(-6);
        var side = [].slice.call(document.querySelectorAll('nav a, aside a')).map(function(a){ return (a.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60); })
            .filter(Boolean).slice(0, 4);
        return JSON.stringify({path: location.pathname, stop: !!stopEl, stopLabel: stopEl ? (stopEl.getAttribute('aria-label') || stopEl.getAttribute('data-testid') || '') : '',
            users: users.length, replies: agents.length, repliesAfter: after.length, videos: vids.length, videosAfter: vidsAfter.length,
            lastReplies: after.slice(-3).map(function(b){ return (b.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 200); }),
            busy: busy, sidebar: side});
    })()"""

    def _log_chat_state(self, tag: str, thread_id: str | None = None):
        """把会话当前状态写进日志（单行 JSON）和 debug-<tag>.json；失败不影响主流程。"""
        try:
            info = self.page.js(self._CHAT_SNAPSHOT_JS) or "{}"
            log.info("【会话诊断】%s %s %s", tag, thread_id or "", info[:1500])
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"at": int(time.time()), "thread": thread_id, "state": json.loads(info)},
                                   ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass

    def collect(self, cookies: dict, thread_id: str, expect: str = "video", timeout: int = 15,
                expires: dict | None = None, account_id: str | None = None) -> dict:
        """到已有会话里取最后一条用户消息之后的成品（generate 超时后补取）。
        取到返回与 generate 相同的结果；Muse 仍在生成或尚无结果时抛 MusePendingInThread；
        Muse 已用纯文字答完而无成品时抛 MuseGenerationError（仅返回文本）。"""
        if not valid_thread_id(thread_id):
            raise MuseGenerationError("会话 ID 无效")
        self.ensure_page(cookies, expires, account_id=account_id)
        if not self.open_thread(thread_id, timeout=self.COLLECT_OPEN_TIMEOUT, need_video=False):
            # 打不开多为仍在生成（Stop 按钮）或历史尚未加载；留给下一次 collect。
            raise MusePendingInThread("会话暂不可读取（可能仍在生成）", thread=thread_id)
        att = self._wait_attachment("", max(5, int(timeout)), expect, after_last_user=True)
        thread_info = {"thread": thread_id, "continued": True}
        if att:
            try:
                saved = self._save_attachment(att, expect, thread_info)
            finally:
                if att.get("tid") == "dialog-video":
                    self.close_dialogs()
            digest = _file_digest(saved.get("path"))
            if digest and digest in self._thread_results(thread_id):
                log.warning("会话 %s 补取到的是先前已交付的成品，丢弃", thread_id)
                self._discard_duplicate(saved, att, set())
                raise MusePendingInThread("会话中只有先前的成品，新成品尚未出现", thread=thread_id)
            self._remember_result(thread_id, digest)
            return saved
        self._log_chat_state("collect-empty", thread_id)
        try:
            st = json.loads(self.page.js(self._REPLY_STATE_JS) or "{}")
        except Exception:  # noqa: BLE001
            st = {}
        if not any(_is_video_att(a) or _is_video_slot(a) for a in self.attachments()):
            # 会话里还没有视频：只有文字时可能仍在准备第一段，不当作拒绝；额度提示已在上面判断过。
            raise MusePendingInThread("会话中暂无新的生成结果", thread=thread_id)
        if st.get("replies") and st.get("txt") and not st.get("stop"):
            if is_quota_reply(st.get("txt")):
                raise MuseQuotaExhausted(f"账号视频额度已用完: {st.get('txt', '')[:120]}")
            raise MuseGenerationError(f"模型未生成媒体，仅返回文本: {st.get('txt', '')[:120]}")
        raise MusePendingInThread("会话中暂无新的生成结果", thread=thread_id)

    # ---------------- 会话内已交付成品（videoaiaff 2026-12-12） ----------------
    # 接续会话时页面里已有前几段的视频；即使选择逻辑出错，内容相同的文件也绝不能作为新的一段交付。
    # 每个会话记下已交付成品的 SHA-256（data/thread-results.json，只保留最近的会话）。
    _RESULTS_LOCK = threading.Lock()
    _RESULTS_KEEP = 2000

    def _results_path(self) -> str:
        return os.path.join(self.cfg.data_dir, "thread-results.json")

    def _load_results(self) -> dict:
        try:
            with open(self._results_path(), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _thread_results(self, thread_id: str | None) -> set:
        if not valid_thread_id(thread_id):
            return set()
        with self._RESULTS_LOCK:
            return set(self._load_results().get(thread_id, {}).get("digests", []))

    def _remember_result(self, thread_id: str | None, digest: str | None) -> None:
        if not digest or not valid_thread_id(thread_id):
            return
        with self._RESULTS_LOCK:
            data = self._load_results()
            row = data.pop(thread_id, {})
            digests = [d for d in row.get("digests", []) if d != digest][-49:] + [digest]
            data[thread_id] = {"at": int(time.time()), "digests": digests}
            if len(data) > self._RESULTS_KEEP:
                data = dict(sorted(data.items(), key=lambda kv: kv[1].get("at", 0))[-self._RESULTS_KEEP:])
            tmp = self._results_path() + ".tmp"
            try:
                os.makedirs(self.cfg.data_dir, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(tmp, self._results_path())
            except OSError as exc:
                log.warning("记录会话成品失败：%s", exc)

    def _discard_duplicate(self, saved: dict, att: dict, baseline_sources: set) -> None:
        baseline_sources.update(v for v in (att.get("src"), att.get("vSrc")) if v)
        try:
            os.remove(saved.get("path") or "")
        except OSError:
            pass
        if att.get("tid") == "dialog-video":
            self.close_dialogs()

    def _save_attachment(self, att: dict, expect: str, thread_info: dict) -> dict:
        os.makedirs(self.cfg.media_dir, exist_ok=True)
        data = mime = url = None
        selected_src = (att.get("vSrc") if expect == "video" else None) or att.get("src") or ""
        try:
            data, mime, url = self.extract_bytes(selected_src, expect=expect)
        except Exception:  # noqa: BLE001
            self._debug_dump("extract-fail")

        if data:
            ext = self._pick_ext(mime, url, expect)
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(self.cfg.media_dir, name)
            with open(dst, "wb") as f:
                f.write(data)
            kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
            if expect == "video" and kind != "video":
                raise MuseGenerationError(f"期望生成视频，但提取成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
            return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                    "kind": kind,
                    "via": "blob", "attachment": att.get("tid"),
                    "w": att.get("w"), "h": att.get("h"), **thread_info}

        path = self._download_fallback(selected_src)
        if not path:
            raise MuseGenerationError("已生成但未能取回文件")
        ext = os.path.splitext(path)[1].lower() or ".bin"
        name = f"{uuid.uuid4().hex}{ext}"
        dst = os.path.join(self.cfg.media_dir, name)
        shutil.move(path, dst)
        kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
        if expect == "video" and kind != "video":
            raise MuseGenerationError(f"期望生成视频，但下载成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
        return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                "kind": kind,
                "via": "download", "attachment": att.get("tid"),
                "w": att.get("w"), "h": att.get("h"), **thread_info}

    @staticmethod
    def _pick_ext(mime: str, url: str, expect: str) -> str:
        m = (mime or "").lower()
        for key, ext in (("mp4", ".mp4"), ("webm", ".webm"), ("png", ".png"),
                         ("jpeg", ".jpg"), ("jpg", ".jpg"), ("webp", ".webp"),
                         ("gif", ".gif")):
            if key in m:
                return ext
        for e in (".mp4", ".webm", ".png", ".jpg", ".webp"):
            if e in (url or "").lower():
                return e
        return ".mp4" if expect == "video" else ".png"

    def _debug_dump(self, tag: str):
        try:
            info = self.page.js(
                "JSON.stringify({atts:[...document.querySelectorAll('" + ATT_SEL + "')]"
                ".map(function(a){var m=a.querySelector('img,video');return {"
                "tid:a.getAttribute('data-testid'),"
                "src:m?(m.currentSrc||m.src||'').slice(0,60):''};}),"
                "buttons:[...document.querySelectorAll('button,[role=button]')]"
                ".filter(b=>b.offsetParent!==null)"
                ".map(b=>b.getAttribute('aria-label')||b.innerText.trim().slice(0,20))"
                ".filter(Boolean).slice(-40),"
                "tail:document.body.innerText.slice(-500)})")
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w",
                      encoding="utf-8") as f:
                f.write(str(info))
        except Exception:  # noqa: BLE001
            pass
