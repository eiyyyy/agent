import html
import http.client
import ipaddress
import json
import os
import re
import socket
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from core.tool_base import Tool

MAX_RESPONSE_BYTES = 512 * 1024
MAX_EXTRACTED_IMAGE_LINKS = 8


def _validate_public_url(url: str) -> list[str]:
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
    if any(not address.is_global for address in addresses):
        raise ValueError("出于安全考虑，不能读取本机或内网地址。")
    return [str(address) for address in addresses]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, address, **kwargs):
        super().__init__(host, **kwargs)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection(
            (self.address, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, context=None, check_hostname=None, **kwargs):
        super().__init__(
            host,
            context=context,
            check_hostname=check_hostname,
            **kwargs,
        )
        self.address = address

    def connect(self):
        sock = socket.create_connection(
            (self.address, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPHandler(HTTPHandler):
    def http_open(self, request):
        address = _validate_public_url(request.full_url)[0]
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPConnection(
                host, address=address, **kwargs
            ),
            request,
        )


class _PinnedHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        address = _validate_public_url(request.full_url)[0]
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPSConnection(
                host,
                address=address,
                context=self._context,
                check_hostname=self._check_hostname,
                **kwargs,
            ),
            request,
        )


class _PublicRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden_depth = 0
        self.title_parts: list[str] = []
        self.in_title = False
        self.image_links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "img":
            attributes = dict(attrs)
            src = (
                attributes.get("src")
                or attributes.get("data-src")
                or attributes.get("data-original")
            )
            if src:
                self.image_links.append(
                    (html.unescape(src), html.unescape(attributes.get("alt", "")))
                )
        if tag in {"script", "style", "svg", "noscript"}:
            self.hidden_depth += 1
        if tag == "title":
            self.in_title = True
        if tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "svg", "noscript"} and self.hidden_depth:
            self.hidden_depth -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.hidden_depth:
            return
        text = html.unescape(data)
        if text.strip():
            if self.in_title:
                self.title_parts.append(text)
            self.parts.append(text)


def _format_image_links(page_url: str, image_links: list[tuple[str, str]]) -> str:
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
        if len(rows) == MAX_EXTRACTED_IMAGE_LINKS:
            break
    if not rows:
        return ""
    return "图片链接：\n" + "\n".join(rows)


def _bilibili_profile_uid(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.hostname and parsed.hostname.lower() == "space.bilibili.com":
        match = re.fullmatch(r"/(\d+)/?", parsed.path)
        if match:
            return match.group(1)
    return None


def _fetch_bilibili_stats(uid: str, timeout: int) -> str:
    api_url = "https://api.bilibili.com/x/relation/stat?" + urlencode(
        {"vmid": uid}
    )
    try:
        _validate_public_url(api_url)
        request = Request(
            api_url,
            headers={
                "Accept": "application/json",
                "Referer": "https://www.bilibili.com/",
                "User-Agent": "Mozilla/5.0 my-harness-web-fetch",
            },
        )
        opener = build_opener(
            ProxyHandler({}),
            _PublicRedirectHandler(),
            _PinnedHTTPHandler(),
            _PinnedHTTPSHandler(),
        )
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(64 * 1024 + 1)
    except Exception as exc:
        return f"网页读取失败：B站官方统计接口 {type(exc).__name__}: {exc}"

    if len(raw) > 64 * 1024:
        return "网页读取失败：B站官方统计接口响应超过读取上限。"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"网页读取失败：B站官方统计接口返回了无效 JSON：{exc}"
    if not isinstance(data, dict):
        return "网页读取失败：B站官方统计接口返回的 JSON 不是对象。"
    if data.get("code") != 0 or not isinstance(data.get("data"), dict):
        return (
            "网页读取失败：B站官方统计接口返回错误，"
            f"code={data.get('code')}，message={data.get('message', '未知错误')}。"
        )
    account = data["data"]
    followers = account.get("follower")
    if (
        str(account.get("mid")) != uid
        or not isinstance(followers, int)
        or isinstance(followers, bool)
    ):
        return "网页读取失败：B站官方统计接口缺少匹配的 UID 或粉丝数。"

    profile_url = f"https://space.bilibili.com/{uid}"
    return (
        f"B站账号 UID {uid} 当前粉丝数：{followers:,}（{followers / 10000:.2f} 万）。\n"
        "数据来源：Bilibili 官方关系统计接口。\n"
        f"查询时间：{datetime.now(timezone.utc).isoformat()}。\n"
        f"主页链接：{profile_url}\n"
        "请根据主页名称确认 UID 与目标账号一致。"
    )


class WebFetchTool(Tool):
    """读取公开网页、检查图片链接，或读取 Bilibili 公开账号统计。"""

    name = "web-fetch"
    description = (
        "读取公开 HTTP(S) 网页，提取标题、正文和图片链接；"
        "也可检查图片直链是否可访问并读取其媒体类型和大小。"
        "读取 Bilibili 用户主页时优先返回官方接口的当前粉丝数。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要读取的公开网页 URL"},
            "max_chars": {
                "type": "integer",
                "description": "正文最大字符数，默认 12000",
            },
            "check_only": {
                "type": "boolean",
                "description": "仅检查链接是否可访问及媒体类型，不读取完整图片内容",
            },
        },
        "required": ["url"],
    }

    def is_error_result(self, result: str) -> bool:
        return result.startswith(
            (
                "无效 URL：",
                "无法读取该 URL：",
                "参数错误：",
                "配置错误：",
                "不支持的内容类型：",
                "图片链接不可用：",
                "网页读取失败：",
            )
        )

    def execute(self, args: dict) -> str:
        url_value = args.get("url")
        if not isinstance(url_value, str) or not url_value.strip():
            return "无效 URL：请提供公开网页的 HTTP(S) 地址。"
        url = url_value.strip()
        try:
            _validate_public_url(url)
        except ValueError as exc:
            return f"无法读取该 URL：{exc}"

        try:
            max_chars = int(args.get("max_chars") or 12000)
        except (TypeError, ValueError):
            return "参数错误：max_chars 必须是整数。"
        max_chars = min(max(1000, max_chars), 50000)
        check_only = args.get("check_only", False)
        if not isinstance(check_only, bool):
            return "参数错误：check_only 必须是布尔值。"
        try:
            timeout = int(os.getenv("WEB_FETCH_TIMEOUT", "12"))
        except ValueError:
            return "配置错误：WEB_FETCH_TIMEOUT 必须是整数秒数。"
        if not 1 <= timeout <= 60:
            return "配置错误：WEB_FETCH_TIMEOUT 必须在 1 到 60 秒之间。"

        bilibili_uid = _bilibili_profile_uid(url)
        if bilibili_uid:
            return _fetch_bilibili_stats(bilibili_uid, timeout)

        headers = {"User-Agent": "Mozilla/5.0 my-harness-web-fetch"}
        if check_only:
            headers["Range"] = "bytes=0-0"
        request = Request(url, headers=headers)
        try:
            opener = build_opener(
                ProxyHandler({}),
                _PublicRedirectHandler(),
                _PinnedHTTPHandler(),
                _PinnedHTTPSHandler(),
            )
            with opener.open(request, timeout=timeout) as response:
                content_type = response.headers.get_content_type()
                if content_type.startswith("image/"):
                    if check_only:
                        if not response.read(1):
                            return "图片链接不可用：服务器返回空图片内容。"
                        return (
                            f"图片链接可访问。\nURL：{url}\n"
                            f"媒体类型：{content_type}"
                        )
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    size_note = (
                        f"至少 {MAX_RESPONSE_BYTES} 字节（达到读取上限）"
                        if len(raw) > MAX_RESPONSE_BYTES
                        else f"{len(raw)} 字节"
                    )
                    return (
                        f"图片资源可访问。\nURL：{url}\n"
                        f"媒体类型：{content_type}\n读取数据：{size_note}\n"
                        "说明：当前工具仅验证链接并读取媒体信息，不进行视觉内容识别。"
                    )
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    return f"不支持的内容类型：{content_type}"
                charset = response.headers.get_content_charset() or "utf-8"
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except Exception as exc:
            return f"网页读取失败：{type(exc).__name__}: {exc}"
        try:
            source = raw.decode(charset, errors="replace")
        except LookupError:
            source = raw.decode("utf-8", errors="replace")

        parser = _TextExtractor()
        parser.feed(source)
        text = " ".join("".join(parser.parts).split())
        title = " ".join("".join(parser.title_parts).split()) or "(无标题)"
        if len(raw) > MAX_RESPONSE_BYTES:
            text = text[:max_chars].rstrip()
            output = (
                f"标题：{title}\nURL：{url}\n正文：\n{text}\n"
                "（网页体积超过读取上限，仅处理前 512 KiB）"
            )
            image_links = _format_image_links(url, parser.image_links)
            return output + (f"\n{image_links}" if image_links else "")
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + "..."
        image_links = _format_image_links(url, parser.image_links)
        if text:
            output = f"标题：{title}\nURL：{url}\n正文：\n{text}"
        else:
            output = f"标题：{title}\nURL：{url}\n正文：（无可读文本）"
        return output + (f"\n{image_links}" if image_links else "")
