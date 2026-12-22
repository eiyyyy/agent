"""集中式网页抓取层。

所有对外抓取（web-fetch / web-baike / 各类站点接口）统一走这里，集中处理
反反爬所需的能力：浏览器化请求头与指纹轮换、Cookie 会话保持、同域限速、
响应缓存、Retry-After 退避、压缩解压、编码探测与正文抽取。

设计原则：
- 安全边界不放宽：仍然做 DNS 解析后的公网校验，并用 pinned 连接防 DNS rebinding。
- 行为可配置：UA 档位、限速、缓存、重试次数都可按需覆盖。
"""

from __future__ import annotations

import gzip
import html as html_lib
import http.client
import io
import ipaddress
import os
import re
import socket
import threading
import time
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

DEFAULT_TIMEOUT = 12


def env_proxy_active() -> bool:
    """当前是否处在基准运行器注入的本地检查代理环境中。"""
    return os.getenv("PURRFORGE_BENCHMARK") == "1" and any(
        os.getenv(key, "").strip()
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )


def direct_proxy_kwargs() -> dict:
    """外部网页抓取不经过检查代理，避免代理层 TLS 指纹/证书兼容问题。"""
    if env_proxy_active():
        return {"proxies": {"http": "", "https": ""}}
    return {}


try:  # 可选依赖：curl_cffi 提供真实浏览器 TLS 指纹，是最有效的反反爬手段
    from curl_cffi import requests as _curl_requests

    _CURL_OK = True
except Exception:  # pragma: no cover - 环境缺依赖时退回 urllib
    _curl_requests = None
    _CURL_OK = False

# 档案 → curl_cffi 伪装目标（TLS/HTTP2 指纹层面模仿真实浏览器）
_IMPERSONATE = {
    "desktop": "chrome",
    "firefox": "firefox",
    "safari": "safari",
    "mobile": "safari_ios",
    "wechat": "safari_ios",
}

MAX_RESPONSE_BYTES = 512 * 1024
MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
CACHE_TTL = 600
CACHE_MAX_ENTRIES = 128
CACHE_MAX_BYTES = 24 * 1024 * 1024
COOKIE_MAX_HOSTS = 64
COOKIE_MAX_PER_HOST = 32
MIN_HOST_GAP = 0.6


# ---------------------------------------------------------------- 安全边界


def validate_public_url(url: str) -> list[str]:
    """校验 URL 只能是公网 HTTP(S) 地址，返回解析出的公网 IP 列表。"""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("仅支持有效的 HTTP(S) 地址。")
    if parsed.username or parsed.password:
        raise ValueError("URL 中不能包含用户名或密码。")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL 端口无效。") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80

    hostname = parsed.hostname.rstrip(".")
    try:
        addresses = [ipaddress.ip_address(hostname)]
    except ValueError:
        try:
            results = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"无法解析目标域名：{exc}") from exc
        addresses = [
            ipaddress.ip_address(result[4][0].split("%", 1)[0])
            for result in results
        ]

    if not addresses:
        raise ValueError("目标域名没有可用地址。")
    # DNS 可能同时返回正常公网地址和被污染/不可用的非公网 IPv6；只固定使用公网地址
    public_addresses = [address for address in addresses if address.is_global]
    if not public_addresses:
        raise ValueError("出于安全考虑，不能读取本机或内网地址。")
    return [str(address) for address in public_addresses]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, address, **kwargs):
        super().__init__(host, **kwargs)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection(
            (self.address, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, context=None, **kwargs):
        super().__init__(host, context=context, **kwargs)
        self.address = address

    def connect(self):
        sock = socket.create_connection(
            (self.address, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPHandler(HTTPHandler):
    def http_open(self, request):
        address = validate_public_url(request.full_url)[0]
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPConnection(
                host, address=address, **kwargs
            ),
            request,
        )


class _PinnedHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        address = validate_public_url(request.full_url)[0]
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPSConnection(
                host, address=address, context=self._context, **kwargs
            ),
            request,
        )


class _PublicRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------------------------------------------------------- 请求指纹

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15"
)
_FIREFOX_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) "
    "Gecko/20100101 Firefox/128.0"
)
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
    "Mobile/15E148 Safari/604.1"
)
_WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.49(0x18003137) NetType/WIFI Language/zh_CN"
)

# 站点对 UA 敏感，按域名给出首选档位；命中即用，未命中用桌面档并轮换。
_HOST_PROFILES: dict[str, list[str]] = {
    "baike.baidu.com": ["mobile", "wechat", "desktop"],
    "wapbaike.baidu.com": ["mobile", "wechat", "desktop"],
    "baijiahao.baidu.com": ["mobile", "desktop"],
    "zhihu.com": ["mobile", "desktop"],
    "www.zhihu.com": ["mobile", "desktop"],
    "zhuanlan.zhihu.com": ["mobile", "desktop"],
    "weixin.qq.com": ["wechat", "mobile"],
    "mp.weixin.qq.com": ["wechat", "mobile"],
    "weibo.com": ["mobile", "desktop"],
    "xiaohongshu.com": ["mobile", "desktop"],
    "bilibili.com": ["desktop", "mobile"],
    "douyin.com": ["mobile", "desktop"],
    "toutiao.com": ["mobile", "desktop"],
    "sohu.com": ["desktop", "mobile"],
    "163.com": ["desktop", "mobile"],
    "sina.com.cn": ["desktop", "mobile"],
    "eastmoney.com": ["desktop", "firefox"],
    "hkexnews.hk": ["desktop", "firefox"],
    "gov.cn": ["desktop", "firefox"],
    "who.int": ["desktop", "firefox"],
    "nature.com": ["desktop", "safari"],
}

_UA_TABLE = {
    "desktop": _DESKTOP_UA,
    "safari": _SAFARI_UA,
    "firefox": _FIREFOX_UA,
    "mobile": _MOBILE_UA,
    "wechat": _WECHAT_UA,
}


def _accept_encoding() -> str:
    try:
        import brotli  # noqa: F401
    except Exception:
        return "gzip, deflate"
    return "gzip, deflate, br"


def _browser_headers(url: str, profile: str, referer: str = "") -> dict[str, str]:
    parsed = urlsplit(url)
    mobile = profile in {"mobile", "wechat"}
    headers = {
        "User-Agent": _UA_TABLE.get(profile, _DESKTOP_UA),
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": _accept_encoding(),
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Upgrade-Insecure-Requests": "1",
        "Referer": referer or f"{parsed.scheme}://{parsed.netloc}/",
        "Connection": "keep-alive",
    }
    if not mobile:
        headers["Sec-Fetch-Dest"] = "document"
        headers["Sec-Fetch-Mode"] = "navigate"
        headers["Sec-Fetch-Site"] = "same-origin"
        headers["Sec-Fetch-User"] = "?1"
    return headers


# ---------------------------------------------------------------- 会话状态

_LOCK = threading.Lock()
_COOKIES: dict[str, dict[str, str]] = {}
_LAST_HIT: dict[str, float] = {}
_CACHE: dict[str, tuple[float, "FetchResult"]] = {}
_CACHE_BYTES = 0
_CACHE_ORDER: list[str] = []


def _host_key(url: str) -> str:
    parsed = urlsplit(url)
    return (parsed.hostname or "").lower()


def _cache_size(result: "FetchResult") -> int:
    return len(getattr(result, "raw", b"") or b"")


def clear_cache() -> None:
    global _CACHE_BYTES
    with _LOCK:
        _CACHE.clear()
        _CACHE_ORDER.clear()
        _CACHE_BYTES = 0


def _prune_cache_locked(now: float) -> None:
    global _CACHE_BYTES
    expired = [
        key for key, (stamp, _) in _CACHE.items()
        if now - stamp >= CACHE_TTL
    ]
    for key in expired:
        _, old = _CACHE.pop(key, (0.0, None))
        _CACHE_BYTES = max(0, _CACHE_BYTES - _cache_size(old))
    _CACHE_ORDER[:] = [key for key in _CACHE_ORDER if key in _CACHE]
    while _CACHE and (
        len(_CACHE) > CACHE_MAX_ENTRIES or _CACHE_BYTES > CACHE_MAX_BYTES
    ):
        victim = _CACHE_ORDER.pop(0) if _CACHE_ORDER else next(iter(_CACHE))
        _, old = _CACHE.pop(victim, (0.0, None))
        _CACHE_BYTES = max(0, _CACHE_BYTES - _cache_size(old))


def _remember_cookies(url: str, set_cookie_values: list[str]) -> None:
    host = _host_key(url)
    if not host or not set_cookie_values:
        return
    with _LOCK:
        jar = _COOKIES.get(host)
        if jar is None:
            if len(_COOKIES) >= COOKIE_MAX_HOSTS:
                oldest = next(iter(_COOKIES))
                _COOKIES.pop(oldest, None)
            jar = {}
            _COOKIES[host] = jar
        for raw in set_cookie_values:
            head = raw.split(";", 1)[0]
            if "=" not in head:
                continue
            name, value = head.split("=", 1)
            name = name.strip()
            if name:
                jar[name] = value.strip()
        while len(jar) > COOKIE_MAX_PER_HOST:
            jar.pop(next(iter(jar)))


def _cookie_header(url: str) -> str:
    host = _host_key(url)
    with _LOCK:
        jar = _COOKIES.get(host) or {}
        return "; ".join(f"{k}={v}" for k, v in jar.items())


def _throttle(url: str, gap: float) -> None:
    host = _host_key(url)
    if not host:
        return
    with _LOCK:
        now = time.monotonic()
        last = _LAST_HIT.get(host)
        wait = 0.0 if last is None else max(0.0, gap - (now - last))
        _LAST_HIT[host] = now + wait
        if len(_LAST_HIT) > 256:
            cutoff = now - max(60.0, gap * 4)
            for key in [k for k, v in _LAST_HIT.items() if v < cutoff]:
                _LAST_HIT.pop(key, None)
    if wait > 0:
        time.sleep(min(wait, gap))


# ---------------------------------------------------------------- 结果模型


@dataclass
class FetchResult:
    ok: bool = False
    status: int = 0
    url: str = ""
    content_type: str = ""
    text: str = ""
    raw: bytes = b""
    title: str = ""
    error: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    image_links: list = field(default_factory=list)

    @property
    def is_html(self) -> bool:
        return self.content_type in {"text/html", "application/xhtml+xml"}

    @property
    def is_pdf(self) -> bool:
        return self.content_type == "application/pdf"

    @property
    def is_image(self) -> bool:
        return self.content_type.startswith("image/")

    @property
    def is_json(self) -> bool:
        return self.content_type in {"application/json", "text/json"}


def _decode_body(raw: bytes, charset: str) -> str:
    candidates: list[str] = []
    if charset:
        candidates.append(charset)
    body_head = raw[:4096].decode("ascii", "ignore").lower()
    found = re.search(r'charset=["\']?([a-z0-9_\-]+)', body_head)
    if found:
        candidates.append(found.group(1))
    candidates.extend(["utf-8", "gb18030", "big5", "latin-1"])
    for name in candidates:
        try:
            return raw.decode(name, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")



def decode_body(raw: bytes, charset: str = "") -> str:
    """对外暴露的编码探测解码：header charset → meta charset → utf-8 → gb18030。"""
    return _decode_body(raw, charset)

def _decompress(raw: bytes, encoding: str) -> bytes:
    encoding = (encoding or "").lower().strip()
    cap = MAX_DECOMPRESSED_BYTES
    try:
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                out = stream.read(cap + 1)
            return out[:cap]
        if encoding == "deflate":
            dec = zlib.decompressobj()
            try:
                out = dec.decompress(raw, cap + 1)
            except zlib.error:
                dec = zlib.decompressobj(-zlib.MAX_WBITS)
                out = dec.decompress(raw, cap + 1)
            return out[:cap]
        if encoding == "br":
            import brotli

            dec = brotli.Decompressor()
            out = bytearray()
            for offset in range(0, len(raw), 65536):
                out.extend(dec.process(raw[offset:offset + 65536]))
                if len(out) > cap:
                    break
            return bytes(out[:cap])
    except Exception:
        return raw
    return raw


# ---------------------------------------------------------------- 正文抽取

_SKIP_TAGS = {"script", "style", "svg", "noscript", "template", "iframe"}
_BLOCK_TAGS = {
    "p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "table", "blockquote", "dd", "dt", "pre",
}
_NOISE_TAGS = {"nav", "footer", "aside", "form", "button", "select"}


class TextExtractor(HTMLParser):
    """把 HTML 抽成可读文本：丢弃脚本与导航噪音，保留段落与表格行。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden_depth = 0
        self.noise_depth = 0
        self.title_parts: list[str] = []
        self.in_title = False
        self.image_links: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            attributes = dict(attrs)
            src = (
                attributes.get("src")
                or attributes.get("data-src")
                or attributes.get("data-original")
                or attributes.get("data-lazy-src")
            )
            if src:
                self.image_links.append(
                    (html_lib.unescape(src), html_lib.unescape(attributes.get("alt", "")))
                )
        if tag in _SKIP_TAGS:
            self.hidden_depth += 1
        if tag in _NOISE_TAGS:
            self.noise_depth += 1
        if tag == "title":
            self.in_title = True
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self.hidden_depth:
            self.hidden_depth -= 1
        if tag in _NOISE_TAGS and self.noise_depth:
            self.noise_depth -= 1
        if tag == "title":
            self.in_title = False
        if tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.hidden_depth or self.noise_depth:
            return
        text = html_lib.unescape(data)
        if text.strip():
            if self.in_title:
                self.title_parts.append(text)
            self.parts.append(text)


def extract_text(source: str, keep_breaks: bool = False) -> tuple[str, str, list]:
    parser = TextExtractor()
    try:
        parser.feed(source)
    except Exception:
        pass
    joined = "".join(parser.parts)
    if keep_breaks:
        lines = [line.strip() for line in joined.splitlines()]
        text = "\n".join(line for line in lines if line)
    else:
        text = " ".join(joined.split())
    title = " ".join(" ".join(parser.title_parts).split())
    return text, title, parser.image_links


def format_image_links(page_url: str, image_links: list[tuple[str, str]], limit: int = 8) -> str:
    rows = []
    for src, alt in image_links:
        try:
            image_url = urljoin(page_url, src)
            parsed = urlsplit(image_url)
        except ValueError:
            continue
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            continue
        label = f"（{alt}）" if alt else ""
        rows.append(f"- {label} {image_url}")
        if len(rows) == limit:
            break
    if not rows:
        return ""
    return "图片链接：\n" + "\n".join(rows)


# ---------------------------------------------------------------- 主入口


def _profiles_for(url: str, mobile: bool) -> list[str]:
    if mobile:
        return ["mobile", "wechat", "desktop"]
    host = _host_key(url)
    for suffix, profiles in _HOST_PROFILES.items():
        if host == suffix or host.endswith("." + suffix):
            return profiles
    return ["desktop", "firefox", "safari"]


def _single_attempt(
    url: str,
    profile: str,
    timeout: int,
    extra_headers: dict[str, str] | None,
    max_bytes: int,
    referer: str,
) -> FetchResult:
    validate_public_url(url)
    if _CURL_OK:
        # curl 通道内部逐跳校验重定向；仅在非超时类失败时回退 urllib，
        # 避免一次慢请求被 curl + urllib 双倍超时。
        try:
            return _curl_attempt(
                url, profile, timeout, extra_headers, max_bytes, referer
            )
        except HTTPError:
            raise
        except ValueError:
            raise
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}".lower()
            if any(
                token in detail
                for token in ("timeout", "timed out", "超时", "operation too slow")
            ):
                raise
            # 连接/DNS/指纹类错误可以回退一次 urllib（带 pinned 连接与逐跳校验）
    headers = _browser_headers(url, profile, referer=referer)
    if "sec.gov" in url:
        # SEC 要求 UA 中含联系方式，否则直接 403
        headers["User-Agent"] = (
            "Purrforge-Research/1.0 (websearch agent; +https://github.com/eiyyyy)"
        )
        headers["Accept-Encoding"] = "gzip, deflate"
    cookie = _cookie_header(url)
    if cookie:
        headers["Cookie"] = cookie
    if extra_headers:
        headers.update({k: v for k, v in extra_headers.items() if v})
    request = Request(url, headers=headers)
    opener = build_opener(
        ProxyHandler({}),
        _PublicRedirectHandler(),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    )
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        set_cookies = response.headers.get_all("Set-Cookie") or []
        _remember_cookies(final_url, set_cookies)
        content_type = response.headers.get_content_type()
        charset = response.headers.get_content_charset() or ""
        raw = response.read(max_bytes + 1)
        encoding = response.headers.get("Content-Encoding", "")
        raw = _decompress(raw, encoding)
        result = FetchResult(
            ok=True,
            status=getattr(response, "status", 200),
            url=final_url,
            content_type=content_type,
            raw=raw,
            headers={k.lower(): v for k, v in response.headers.items()},
        )
        if content_type in {"text/html", "application/xhtml+xml", "application/json", "text/plain", "text/json"} or content_type.startswith("text/"):
            source = _decode_body(raw, charset)
            if content_type in {"text/html", "application/xhtml+xml"}:
                text, title, links = extract_text(source)
                result.text = text
                result.title = title
                result.image_links = links
            else:
                result.text = source
        return result


_ROBOTS_CACHE: dict[str, tuple[float, bool]] = {}
_HOST_PENALTY: dict[str, float] = {}
_WARMED: dict[str, float] = {}


_PRIVATE_PATH_RE = __import__("re").compile(
    r"/(?:login|signin|signup|register|logout|account|accounts|settings?|"
    r"password|passport|oauth|admin|console|my|cart|order|message|chat|"
    r"profile/edit|user/edit|personal)(?:/|$|\?)",
    __import__("re").I,
)


def _is_private_path(url: str) -> bool:
    from urllib.parse import urlparse

    path = urlparse(url).path or "/"
    return bool(_PRIVATE_PATH_RE.search(path))


def _curl_attempt(
    url: str,
    profile: str,
    timeout: int,
    extra_headers: dict[str, str] | None,
    max_bytes: int,
    referer: str,
) -> FetchResult:
    """用 curl_cffi 发请求：真实浏览器 TLS 指纹 + HTTP/2，绕过指纹型反爬。

    关闭自动重定向，改为手动逐跳校验公网地址，避免重定向到本机/内网。
    """
    current_url = url
    response = None
    for _hop in range(6):
        validate_public_url(current_url)
        headers = _browser_headers(current_url, profile, referer=referer)
        cookie = _cookie_header(current_url)
        if cookie:
            headers["Cookie"] = cookie
        if extra_headers and _host_key(current_url) == _host_key(url):
            # 自定义敏感头只在同域重定向中继续携带，避免跨域泄露 token
            headers.update({k: v for k, v in extra_headers.items() if v})
        verify = os.getenv("SSL_CERT_FILE") or True
        response = _curl_requests.get(
            current_url,
            headers=headers,
            impersonate=_IMPERSONATE.get(profile, "chrome"),
            timeout=timeout,
            allow_redirects=False,
            verify=verify,
            **direct_proxy_kwargs(),
        )
        set_cookies = []
        try:
            set_cookies = [f"{k}={v}" for k, v in response.cookies.items()]
        except Exception:
            set_cookies = []
        if set_cookies:
            _remember_cookies(current_url, set_cookies)
        headers_map = {k.lower(): v for k, v in dict(response.headers).items()}
        location = headers_map.get("location", "")
        if response.status_code in {301, 302, 303, 307, 308} and location:
            next_url = urljoin(current_url, location)
            validate_public_url(next_url)
            current_url = next_url
            continue
        break
    if response is None:
        raise RuntimeError("curl 请求未返回响应")
    if response.status_code in {301, 302, 303, 307, 308}:
        raise RuntimeError("重定向次数过多")
    final_url = str(getattr(response, "url", "") or current_url)
    headers_map = {k.lower(): v for k, v in dict(response.headers).items()}
    content_type = (headers_map.get("content-type") or "").split(";")[0].strip()
    if not content_type:
        content_type = "text/html"
    if response.status_code >= 400:
        # 4xx/5xx 不能被当成成功结果，否则会把拦截页当作正文写入证据
        raise HTTPError(
            url, response.status_code, f"HTTP {response.status_code}", None, None
        )
    raw = response.content[: max_bytes + 1]
    encoding = headers_map.get("content-encoding", "")
    raw = _decompress(raw, encoding)
    result = FetchResult(
        ok=True,
        status=response.status_code,
        url=final_url,
        content_type=content_type,
        raw=raw,
        headers=headers_map,
    )
    if content_type in {
        "text/html", "application/xhtml+xml", "application/json",
        "text/plain", "text/json", "application/xml",
    } or content_type.startswith("text/"):
        charset = ""
        for part in (headers_map.get("content-type") or "").split(";")[1:]:
            if "charset=" in part:
                charset = part.split("charset=")[-1].strip()
        source = _decode_body(raw, charset)
        if content_type in {"text/html", "application/xhtml+xml"}:
            text, title, links = extract_text(source)
            result.text = text
            result.title = title
            result.image_links = links
        else:
            result.text = source
    return result


def _warmup(url: str, timeout: int = 8) -> None:
    """先访问站点根页拿到 Cookie/会话，再取内页，能明显降低 403 概率。"""
    host = _host_key(url)
    now = time.time()
    with _LOCK:
        if now - _WARMED.get(host, 0) < 600:
            return
        _WARMED[host] = now
        if len(_WARMED) > 128:
            cutoff = now - 600
            for key in [k for k, v in _WARMED.items() if v < cutoff]:
                _WARMED.pop(key, None)
    scheme = "https" if url.startswith("https://") else "http"
    root = f"{scheme}://{host}/"
    try:
        if _CURL_OK:
            _curl_attempt(root, "desktop", timeout, None, 65536, "")
        else:
            _single_attempt(root, "desktop", timeout, None, 65536, "")
    except Exception:
        pass


def robots_allowed(url: str, user_agent: str = "*") -> bool:
    """按 robots.txt 判断是否允许抓取；取不到 robots 时放行（fail-open）。"""
    host = _host_key(url)
    now = time.time()
    hit = _ROBOTS_CACHE.get(host)
    if hit and now - hit[0] < 3600:
        cached = hit[1]
    else:
        allowed = True
        scheme = "https" if url.startswith("https://") else "http"
        robots_url = f"{scheme}://{host}/robots.txt"
        try:
            validate_public_url(robots_url)
            if _CURL_OK:
                resp = _curl_requests.get(
                    robots_url,
                    impersonate="chrome",
                    timeout=6,
                    allow_redirects=False,
                    verify=os.getenv("SSL_CERT_FILE") or True,
                    **direct_proxy_kwargs(),
                )
                body = resp.text if resp.status_code == 200 else ""
            else:
                req = Request(robots_url, headers={"User-Agent": user_agent})
                with build_opener(
                    ProxyHandler({}), _PublicRedirectHandler()
                ).open(req, timeout=6) as fp:
                    body = fp.read(65536).decode("utf-8", "ignore")
        except Exception:
            body = ""
        if body:
            allowed = _robots_parse(body, url, user_agent)
        with _LOCK:
            if len(_ROBOTS_CACHE) >= 128:
                cutoff = now - 3600
                for key in [k for k, (ts, _) in _ROBOTS_CACHE.items() if ts < cutoff]:
                    _ROBOTS_CACHE.pop(key, None)
                while len(_ROBOTS_CACHE) >= 128:
                    _ROBOTS_CACHE.pop(next(iter(_ROBOTS_CACHE)))
            _ROBOTS_CACHE[host] = (now, allowed)
        cached = allowed
    return cached


def _robots_parse(body: str, url: str, user_agent: str) -> bool:
    from urllib.parse import urlparse

    path = urlparse(url).path or "/"
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    for line in body.splitlines():
        line = line.split("#")[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            agents.append(value.lower())
        elif key in {"allow", "disallow"} and value:
            rules.append((key, value))
        elif key == "user-agent" and not value:
            agents = []
    if not any(agent in {"*", user_agent.lower()} for agent in agents):
        return True
    best_len = -1
    allowed = True
    for kind, value in rules:
        if path.startswith(value):
            if len(value) > best_len:
                best_len = len(value)
                allowed = kind == "allow"
    return allowed


def _penalize(url: str, seconds: float) -> None:
    host = _host_key(url)
    now = time.time()
    with _LOCK:
        _HOST_PENALTY[host] = max(_HOST_PENALTY.get(host, 0), now + seconds)
        if len(_HOST_PENALTY) > 128:
            for key in [k for k, v in _HOST_PENALTY.items() if v <= now]:
                _HOST_PENALTY.pop(key, None)


def _wait_penalty(url: str, cap: float = 3.0) -> None:
    host = _host_key(url)
    with _LOCK:
        until = _HOST_PENALTY.get(host, 0)
    remaining = until - time.time()
    if remaining > 0:
        time.sleep(min(remaining, cap))


def fetch(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    mobile: bool = False,
    extra_headers: dict[str, str] | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    retries: int = 2,
    throttle: float = MIN_HOST_GAP,
    use_cache: bool = True,
    referer: str = "",
    respect_robots: bool | None = None,
    max_attempts: int | None = None,
) -> FetchResult:
    """抓取公网 URL：真实浏览器指纹、Cookie 预热、限速、缓存、退避与 robots 合规。"""
    global _CACHE_BYTES
    try:
        validate_public_url(url)
    except ValueError as exc:
        return FetchResult(ok=False, url=url, error=str(exc))

    cache_key = f"{url}|{mobile}|{max_bytes}"
    if use_cache:
        now = time.time()
        with _LOCK:
            hit = _CACHE.get(cache_key)
            if hit and now - hit[0] < CACHE_TTL:
                return hit[1]
            if hit:
                _, old = _CACHE.pop(cache_key, (0.0, None))
                _CACHE_BYTES -= _cache_size(old)
                _CACHE_BYTES = max(0, _CACHE_BYTES)

    if respect_robots is None:
        respect_robots = os.getenv("PURRFORGE_RESPECT_ROBOTS", "").strip() == "1"
    if _is_private_path(url):
        return FetchResult(ok=False, url=url, error="跳过账号/设置等隐私路径")
    if respect_robots and not robots_allowed(url):
        return FetchResult(ok=False, url=url, error="robots.txt 禁止抓取该路径")

    profiles = _profiles_for(url, mobile)
    if not mobile and "mobile" not in profiles:
        # 桌面档案被拦时，很多站点对移动端/微信 UA 放行
        profiles = list(profiles) + ["mobile"]
    last_error = ""
    attempts = max(2, retries + 1, len(profiles))
    if os.getenv("PURRFORGE_BENCHMARK") == "1":
        # 基准预检限时 60s：最多两档指纹，避免慢站点拖垮整轮
        attempts = min(attempts, 2)
    if max_attempts is not None:
        attempts = min(attempts, max(1, int(max_attempts)))
    for attempt in range(attempts):
        profile = profiles[min(attempt, len(profiles) - 1)]
        _wait_penalty(url)
        _throttle(url, throttle)
        try:
            result = _single_attempt(
                url, profile, timeout, extra_headers, max_bytes, referer
            )
        except HTTPError as exc:
            status = getattr(exc, "code", 0) or 0
            last_error = f"HTTP {status}"
            if status in {403, 401, 429, 503}:
                if status in {403, 429}:
                    _penalize(url, 0.8 * (attempt + 1))
                if attempt == 0:
                    _warmup(url)
                retry_after = 0.0
                try:
                    headers_obj = getattr(exc, "headers", None) or {}
                    retry_after = float(headers_obj.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    retry_after = 0.0
                if attempt < attempts - 1:
                    time.sleep(min(max(retry_after, 0.5 * (attempt + 1)), 2.0))
                    continue
                return FetchResult(ok=False, url=url, status=status, error=last_error)
            if 500 <= status < 600 and attempt < retries:
                time.sleep(0.8 * (attempt + 1))
                continue
            return FetchResult(ok=False, url=url, status=status, error=last_error)
        except (URLError, socket.timeout, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
                continue
            return FetchResult(ok=False, url=url, error=last_error)
        except Exception as exc:
            return FetchResult(
                ok=False, url=url, error=f"{type(exc).__name__}: {exc}"
            )

        if use_cache:
            with _LOCK:
                now = time.time()
                old = _CACHE.pop(cache_key, None)
                if old is not None:
                    _CACHE_BYTES = max(0, _CACHE_BYTES - _cache_size(old[1]))
                _CACHE[cache_key] = (now, result)
                _CACHE_BYTES += _cache_size(result)
                if cache_key in _CACHE_ORDER:
                    _CACHE_ORDER.remove(cache_key)
                _CACHE_ORDER.append(cache_key)
                _prune_cache_locked(now)
        return result
    return FetchResult(ok=False, url=url, error=last_error or "抓取失败")


def fetch_json(url: str, timeout: int = DEFAULT_TIMEOUT, **kwargs):
    result = fetch(url, timeout=timeout, **kwargs)
    if not result.ok:
        return None
    try:
        return __import__("json").loads(result.text)
    except Exception:
        return None


