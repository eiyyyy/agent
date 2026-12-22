# -*- coding: utf-8 -*-
"""无头浏览器渲染回退（Firefox + geckodriver / WebDriver）。

仅用于普通 HTTP 抓取拿不到正文的 JS/反爬页面（如抖音个人主页、微博移动页）。
在可用时按需启动 geckodriver，页面渲染后返回 outerHTML 与可见文本；
不可用或无响应时快速失败，不影响主流程。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import time

import requests


def _find_geckodriver() -> str:
    for cand in (
        "geckodriver",
        "/snap/bin/geckodriver",
        "/usr/local/bin/geckodriver",
        "/usr/bin/geckodriver",
    ):
        path = shutil.which(cand) if "/" not in cand else (cand if os.path.exists(cand) else "")
        if path:
            return path
    return ""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def browser_available() -> bool:
    return bool(_find_geckodriver())


def _wait_ready(base: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    http = requests.Session()
    http.trust_env = False
    while time.time() < deadline:
        try:
            res = http.get(base + "/status", timeout=0.8)
            if res.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.15)
    return False


def render_page(
    url: str,
    *,
    timeout: float = 20.0,
    wait_seconds: float = 3.5,
    window: tuple[int, int] = (1200, 1600),
    block_media: bool = True,
    scroll_steps: int = 0,
    scroll_until: str = "",
    scroll_wait: float = 0.9,
    include_cookies: bool = False,
    wait_for_text: str = "",
) -> dict:
    """用无头 Firefox 打开页面，返回 {"html", "text", "url"}；失败返回空字典。"""
    driver = _find_geckodriver()
    if not driver or not url.startswith(("http://", "https://")):
        return {}
    hard_deadline = time.time() + max(5.0, float(timeout))
    # 浏览器必须走本机直连：跑分环境的 HTTP(S)_PROXY 只服务平台网关，
    # Firefox/本地 WebDriver 继承后会把站内搜索和页面请求发进代理导致超时。
    browser_env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() not in {
            "http_proxy", "https_proxy", "all_proxy", "ftp_proxy",
            "socks_proxy", "no_proxy",
        }
    }
    http = requests.Session()
    http.trust_env = False

    def _left(cap: float = 60.0) -> float:
        return max(1.0, min(float(cap), hard_deadline - time.time()))

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc = None
    sid = ""
    try:
        proc = subprocess.Popen(
            [driver, "--port", str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=browser_env,
        )
        if not _wait_ready(base, _left(4.0)):
            return {}
        if time.time() >= hard_deadline - 0.3:
            return {}
        prefs = {
            "dom.webdriver.enabled": False,
            "media.autoplay.default": 5,
            "media.autoplay.blocking_policy": 2,
            "browser.cache.disk.enable": False,
            "network.proxy.type": 0,
        }
        if block_media:
            prefs["permissions.default.image"] = 2
            prefs["media.video_stats.enabled"] = False
        caps = {
            "capabilities": {
                "alwaysMatch": {
                    "browserName": "firefox",
                    "patch_geckodriver": None,
                    "moz:firefoxOptions": {
                        "args": [
                            "-headless",
                            f"-width={window[0]}",
                            f"-height={window[1]}",
                        ],
                        "prefs": prefs,
                    },
                }
            }
        }
        caps["capabilities"]["alwaysMatch"].pop("patch_geckodriver", None)
        res = http.post(
            base + "/session",
            json=caps,
            timeout=_left(min(12.0, max(5.0, timeout * 0.5))),
        )
        if res.status_code not in (200, 201):
            return {}
        sid = ((res.json().get("value") or {}).get("sessionId")) or ""
        if not sid:
            return {}
        try:
            http.post(
                f"{base}/session/{sid}/timeouts",
                json={
                    "pageLoad": int(max(4.0, min(timeout * 0.6, 9.0)) * 1000),
                    "script": 8000,
                },
                timeout=_left(3),
            )
        except Exception:
            pass
        if time.time() < hard_deadline - 0.5:
            try:
                http.post(
                    f"{base}/session/{sid}/url",
                    json={"url": url},
                    timeout=_left(max(3.0, min(timeout, 12.0))),
                )
            except Exception:
                # 页面资源持续加载导致 pageLoad 超时，但 DOM 往往已可读，继续轮询取内容。
                pass
        script = (
            "return [document.documentElement ? document.documentElement.outerHTML : '', "
            "(document.body && document.body.innerText) || '', location.href];"
        )
        # 反爬/SPA 页面加载后还会异步请求资料；轮询 DOM，文本出现或出现关键内嵌数据后尽早返回
        poll_end = min(hard_deadline - 0.2, time.time() + max(1.0, float(wait_seconds)))
        last = {"html": "", "text": "", "url": url}
        polls = 0
        while time.time() < poll_end:
            polls += 1
            try:
                rr = http.post(
                    f"{base}/session/{sid}/execute/sync",
                    json={"script": script, "args": []},
                    timeout=_left(4),
                )
                values = (rr.json() or {}).get("value") or []
                if isinstance(values, list) and len(values) >= 3:
                    html_v = values[0] or ""
                    text_v = values[1] or ""
                    url_v = values[2] or url
                    if html_v:
                        last = {"html": html_v, "text": text_v, "url": url_v}
                    if html_v and (
                        (
                            wait_for_text
                            and (
                                wait_for_text in text_v
                                or wait_for_text in html_v
                            )
                        )
                        or (
                            not wait_for_text
                            and (
                                len(text_v.strip()) > 30
                                or "ipLocation" in html_v
                                or "unique_id" in html_v
                            )
                        )
                    ):
                        # 再等片刻确认异步资料已稳定后立即返回（不越过硬截止时间）
                        time.sleep(min(0.8, max(0.0, hard_deadline - time.time() - 0.6)))
                        break
            except Exception:
                pass
            if time.time() >= poll_end:
                break
            time.sleep(min(0.8, max(0.1, poll_end - time.time())))
        # 无限滚动列表（微博主页等）：滚到底触发懒加载，可指定目标文本提前停止
        if last.get("html") and scroll_steps > 0:
            steps = 0
            while steps < scroll_steps and time.time() < hard_deadline - 0.3:
                steps += 1
                try:
                    http.post(
                        f"{base}/session/{sid}/execute/sync",
                        json={
                            "script": "window.scrollTo(0, Math.max(document.body.scrollHeight, document.documentElement.scrollHeight));",
                            "args": [],
                        },
                        timeout=4,
                    )
                except Exception:
                    pass
                time.sleep(max(0.2, float(scroll_wait)))
                try:
                    rr = http.post(
                        f"{base}/session/{sid}/execute/sync",
                        json={"script": script, "args": []},
                        timeout=5,
                    )
                    values = (rr.json() or {}).get("value") or []
                    if isinstance(values, list) and len(values) >= 3:
                        html_v = values[0] or ""
                        text_v = values[1] or ""
                        url_v = values[2] or url
                        if html_v:
                            last = {"html": html_v, "text": text_v, "url": url_v}
                except Exception:
                    pass
                if scroll_until and scroll_until in (last.get("text") or ""):
                    break
        if last.get("html") and include_cookies:
            try:
                cr = http.get(f"{base}/session/{sid}/cookie", timeout=3)
                vals = (cr.json() or {}).get("value") or []
                last["cookies"] = {
                    str(c.get("name")): str(c.get("value"))
                    for c in vals
                    if isinstance(c, dict) and c.get("name")
                }
            except Exception:
                pass
        return last if last.get("html") else {}
    except Exception:
        return {}
    finally:
        if sid:
            try:
                http.delete(f"{base}/session/{sid}", timeout=2.0)
            except Exception:
                pass
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass