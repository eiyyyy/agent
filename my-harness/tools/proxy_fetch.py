# -*- coding: utf-8 -*-
"""受限网络下的只读公共代理回退。

部分站点在当前网络被 DNS 污染/反爬拦截（YouTube、境外归档等），
直连失败时可通过公共 CORS 代理做只读 GET/POST。代理仅用于公开页面，
不携带任何用户 Cookie 或凭据。
"""

from __future__ import annotations

import json
import urllib.parse

PROXY_ORIGIN = "https://corsfix.com"
PROXY_BASE = "https://proxy.corsfix.com/"

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def proxy_session_available() -> bool:
    try:
        from curl_cffi import requests as _creq  # noqa: F401

        return True
    except Exception:
        return False


def request_via_proxy(
    url: str,
    *,
    timeout: float = 12.0,
    headers: dict | None = None,
    method: str = "GET",
    json_body: dict | None = None,
    impersonate: str = "chrome",
):
    """通过公共只读代理请求公开 URL，成功返回 curl_cffi Response，失败返回 None。"""
    try:
        from curl_cffi import requests as creq
    except Exception:
        return None
    if not url or not url.startswith(("http://", "https://")):
        return None
    merged = {
        "User-Agent": _DEFAULT_UA,
        "Origin": PROXY_ORIGIN,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if headers:
        merged.update(headers)
    target = PROXY_BASE + "?url=" + urllib.parse.quote(url, safe="")
    # 公共只读代理必须直连，不能继承跑分运行器的检查代理，否则会被二次代理/TLS 证书阻断。
    no_proxy = {"http": "", "https": ""}
    try:
        if method.upper() == "POST":
            return creq.post(
                target,
                headers=merged,
                json=json_body if json_body is not None else {},
                impersonate=impersonate,
                timeout=max(3.0, float(timeout)),
                proxies=no_proxy,
            )
        return creq.get(
            target,
            headers=merged,
            impersonate=impersonate,
            timeout=max(3.0, float(timeout)),
            proxies=no_proxy,
        )
    except Exception:
        return None


def get_text_via_proxy(
    url: str,
    *,
    timeout: float = 12.0,
    headers: dict | None = None,
) -> str:
    res = request_via_proxy(url, timeout=timeout, headers=headers)
    if res is None or res.status_code != 200:
        return ""
    return res.text or ""


def post_json_via_proxy(
    url: str,
    payload: dict,
    *,
    timeout: float = 12.0,
    headers: dict | None = None,
) -> dict | None:
    res = request_via_proxy(
        url, timeout=timeout, headers=headers, method="POST", json_body=payload
    )
    if res is None or res.status_code != 200:
        return None
    try:
        data = json.loads(res.text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None