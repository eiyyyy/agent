import html
import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from core.tool_base import Tool
from tools import fetcher
from tools.site_adapters import html_struct, source_hints

MAX_RESPONSE_BYTES = 512 * 1024
MAX_PDF_BYTES = 5 * 1024 * 1024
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
    # 某些域名（尤其 YouTube）的 DNS 会同时返回公网 IPv4 与污染/非公网 IPv6；
    # 只要存在公网地址就只固定使用公网地址，避免被单条非公网记录误拦截。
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
        # check_hostname 由 HTTPSHandler 配置到 context 上；HTTPSConnection
        # 本身不接受该参数。
        super().__init__(host, context=context, **kwargs)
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
    extra_lines: list[str] = []
    try:
        card_url = "https://api.bilibili.com/x/web-interface/card?" + urlencode({"mid": uid})
        card_raw = _raw_get(card_url, min(timeout, 5), max_bytes=128 * 1024)
        if card_raw:
            card_data = json.loads(card_raw)
            card = ((card_data or {}).get("data") or {}).get("card") or {}
            name = str(card.get("name") or "").strip()
            sign = str(card.get("sign") or "").strip()
            if name:
                extra_lines.append(f"账号昵称：{name}")
            if sign:
                extra_lines.append(f"个人简介：{sign}")
    except Exception:
        pass
    if not any(line.startswith("个人简介：") for line in extra_lines):
        try:
            page = _raw_get(f"https://m.bilibili.com/space/{uid}", min(timeout, 5))
            desc = _meta_desc(page)
            if desc:
                m = re.search(r"哔哩哔哩(.+?)的个人空间", desc)
                if m and not any(line.startswith("账号昵称：") for line in extra_lines):
                    extra_lines.append(f"账号昵称：{m.group(1).strip()}")
                bio = re.split(r"UP主动态。", desc, maxsplit=1)[-1].strip()
                if bio and bio != desc:
                    extra_lines.append(f"个人简介：{bio[:200]}")
        except Exception:
            pass
    extra_text = ("\n".join(extra_lines) + "\n") if extra_lines else ""
    return (
        f"B站账号 UID {uid} 当前粉丝数：{followers:,}（{followers / 10000:.2f} 万）。\n"
        + extra_text
        + "数据来源：Bilibili 官方关系统计接口。\n"
        f"查询时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}。\n"
        f"主页链接：{profile_url}\n"
        "请根据主页名称确认 UID 与目标账号一致。"
    )


def _zhihu_profile_token(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.hostname and parsed.hostname.lower() in {
        "www.zhihu.com",
        "zhihu.com",
    }:
        match = re.match(r"/people/([^/]+)", parsed.path)
        if match:
            return unquote(match.group(1))
    return None


def _zhihu_answer_highlights(token: str, timeout: int, limit: int = 5) -> list[str]:
    """尝试公开成员回答列表接口，按赞同数排序给出最高赞回答所属问题。"""
    urls = [
        "https://www.zhihu.com/api/v4/members/"
        + quote(token)
        + "/answers?limit=20&offset=0&sort_by=voteups&include=voteup_count,comment_count",
        "https://api.zhihu.com/members/"
        + quote(token)
        + "/answers?limit=20&offset=0&sort_by=voteups",
    ]
    headers = {
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 Mobile/15E148"
        ),
    }
    opener = build_opener(
        ProxyHandler({}),
        _PublicRedirectHandler(),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    )
    for api_url in urls:
        try:
            _validate_public_url(api_url)
            request = Request(api_url, headers=headers)
            with opener.open(request, timeout=max(2, min(timeout, 5))) as response:
                raw = response.read(256 * 1024 + 1)
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("error"):
            continue
        rows = data.get("data")
        if not isinstance(rows, list):
            continue
        parsed: list[tuple[int, str, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            vote = item.get("voteup_count")
            try:
                vote_i = int(vote)
            except (TypeError, ValueError):
                vote_i = 0
            question = item.get("question") if isinstance(item.get("question"), dict) else {}
            title = str(question.get("title") or item.get("title") or "").strip()
            excerpt = re.sub(r"<[^>]+>", "", str(item.get("excerpt") or "")).strip()
            if title:
                parsed.append((vote_i, title, excerpt[:240]))
        if not parsed:
            continue
        parsed.sort(key=lambda x: (-x[0], x[1]))
        lines = [f"知乎回答列表（按赞同数排序，前 {min(limit, len(parsed))} 条）："]
        for idx, (vote_i, title, excerpt) in enumerate(parsed[:limit], 1):
            lines.append(f"{idx}. 问题：{title}；赞同数：{vote_i}")
            if idx == 1 and excerpt:
                lines.append(f"   最高赞回答摘要：{excerpt}")
        lines.append("说明：以上来自公开回答列表接口，按赞同数降序，第一条即最高赞回答。")
        return lines
    return []


def _fetch_zhihu_stats(token: str, timeout: int) -> str:
    api_url = (
        "https://www.zhihu.com/api/v4/members/"
        + quote(token)
        + "?include=answer_count,question_count,articles_count,follower_count"
    )
    try:
        _validate_public_url(api_url)
        request = Request(
            api_url,
            headers={
                "Accept": "application/json",
                # 知乎对桌面 UA 返回 403，移动端 UA 可读公开成员接口。
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                    "AppleWebKit/605.1.15 Mobile/15E148"
                ),
            },
        )
        opener = build_opener(
            ProxyHandler({}),
            _PublicRedirectHandler(),
            _PinnedHTTPHandler(),
            _PinnedHTTPSHandler(),
        )
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(256 * 1024 + 1)
    except Exception as exc:
        return f"网页读取失败：知乎公开成员接口 {type(exc).__name__}: {exc}"
    if len(raw) > 256 * 1024:
        return "网页读取失败：知乎公开成员接口响应超过读取上限。"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"网页读取失败：知乎公开成员接口返回了无效 JSON：{exc}"
    if not isinstance(data, dict) or data.get("error"):
        return "网页读取失败：知乎公开成员接口返回错误或需要登录。"
    name = data.get("name") or token
    answer_count = data.get("answer_count")
    follower_count = data.get("follower_count")
    lines = [
        f"知乎用户：{name}（url_token={token}）",
        f"主页链接：https://www.zhihu.com/people/{quote(token)}",
    ]
    if isinstance(answer_count, int):
        lines.append(f"回答数：{answer_count}")
    if isinstance(follower_count, int):
        lines.append(f"关注者数：{follower_count}")
    headline = data.get("headline") or data.get("description")
    if isinstance(headline, str) and headline.strip():
        lines.append(f"个人简介：{headline.strip()[:300]}")
    remaining = max(2, timeout - 2)
    try:
        answer_lines = _zhihu_answer_highlights(token, remaining)
    except Exception:
        answer_lines = []
    if answer_lines:
        lines.append("")
        lines.extend(answer_lines)
    lines.append(
        f"查询时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}。"
        "数据来源：知乎公开成员接口。"
    )
    return "\n".join(lines)


def _raw_get(url: str, timeout: int, *, max_bytes: int = 400 * 1024) -> str:
    try:
        _validate_public_url(url)
        result = fetcher.fetch(
            url,
            timeout=timeout,
            extra_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            max_bytes=max_bytes,
            retries=1,
            throttle=0.2,
            use_cache=False,
        )
        if not result.ok or not result.raw:
            return ""
        return fetcher.decode_body(result.raw, "")
    except Exception:
        return ""


def _json_field(value: str) -> str:
    value = (value or "").strip()
    try:
        return str(json.loads('"' + value + '"'))
    except Exception:
        return (
            value.replace("\\n", "\n")
            .replace("\\/", "/")
            .replace('\\"', '"')
            .replace("\\u002F", "/")
        )


def _meta_desc(text: str) -> str:
    for pattern in (
        r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]*?'
        r'content=["\']([^"\']{4,300})["\']',
        r'<meta[^>]+content=["\']([^"\']{4,300})["\'][^>]*?(?:name|property)='
        r'["\'](?:description|og:description)["\']',
    ):
        m = re.search(pattern, text or "", re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def _ocr_remote_image(url: str, timeout: int = 8) -> str:
    """下载公网图片并做离线 OCR（微博榜单/海报类图片常承载关键名单）。"""
    try:
        res = fetcher.fetch(
            url, timeout=min(timeout, 8), retries=0, use_cache=True,
            max_bytes=900 * 1024, mobile=True,
        )
        if not res.ok or not res.raw or len(res.raw) < 1024:
            return ""
        import tempfile
        from tools.image_understand import understand

        suffix = ".png" if url.lower().split("?")[0].endswith(".png") else ".jpg"
        handle = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        handle.write(res.raw)
        handle.close()
        try:
            return understand(handle.name).strip()
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
    except Exception:
        return ""


def _yt_text(value) -> str:
    """从 YouTube JSON 的 title/runs/simpleText/content 结构中取纯文本。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("simpleText", "content", "text"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
        runs = value.get("runs")
        if isinstance(runs, list):
            parts = [
                str(run.get("text") or "")
                for run in runs
                if isinstance(run, dict)
            ]
            if any(parts):
                return "".join(parts).strip()
        if isinstance(value.get("title"), (str, dict)):
            return _yt_text(value.get("title"))
    return ""


def _parse_view_count_text(text: str) -> int:
    """把 148.3K views / 1,234 views / 1.2万次观看 换算成可比较的整数。"""
    raw = " ".join((text or "").split())
    if not raw:
        return 0
    multipliers = {
        "": 1,
        "K": 1_000,
        "M": 1_000_000,
        "B": 1_000_000_000,
        "万": 10_000,
        "萬": 10_000,
        "亿": 100_000_000,
        "億": 100_000_000,
    }
    m = re.search(
        r"(?:觀看次數|观看次数|观看|播放量|views?)\s*[:：]?\s*"
        r"([\d][\d,\.]*)\s*([KMB万亿萬億]?)",
        raw,
        re.I,
    )
    if not m:
        m = re.search(
            r"([\d][\d,\.]*)\s*([KMB万亿萬億]?)\s*"
            r"(?:views?|次?观看|次?觀看|播放|次观看|次觀看)",
            raw,
            re.I,
        )
    if not m:
        return 0
    num_s = m.group(1).replace(",", "")
    suffix = m.group(2).upper() if m.group(2).isascii() else m.group(2)
    try:
        value = float(num_s) * multipliers.get(suffix, 1)
        return int(round(value))
    except Exception:
        return 0


def _yt_video_title(node: dict) -> str:
    for key in ("title", "headline"):
        if key in node:
            title = _yt_text(node.get(key))
            if title:
                return title
    # 新版 YouTube lockupViewModel：metadata.lockupMetadataViewModel.title.content
    meta = node.get("metadata")
    if isinstance(meta, (dict, list)):
        def _walk_title(cur, depth: int) -> str:
            if depth > 6:
                return ""
            if isinstance(cur, dict):
                if "title" in cur:
                    title = _yt_text(cur.get("title"))
                    if title:
                        return title
                for val in cur.values():
                    if isinstance(val, (dict, list)):
                        found = _walk_title(val, depth + 1)
                        if found:
                            return found
            elif isinstance(cur, list):
                for val in cur:
                    if isinstance(val, (dict, list)):
                        found = _walk_title(val, depth + 1)
                        if found:
                            return found
            return ""

        found = _walk_title(meta, 0)
        if found:
            return found
    return ""


def _yt_view_text(node: dict) -> str:
    """在视频节点的有限层级内寻找播放量文本。"""
    stack: list[tuple[object, int]] = [(node, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > 12:
            continue
        if isinstance(cur, str):
            if _parse_view_count_text(cur):
                return cur
        elif isinstance(cur, dict):
            for key in (
                "viewCountText",
                "shortViewCountText",
                "viewCount",
                "videoInfo",
                "contentMetadataViewModel",
                "metadata",
            ):
                val = cur.get(key)
                if isinstance(val, str) and _parse_view_count_text(val):
                    return val
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))
            for k, v in cur.items():
                if k in {"title", "headline"}:
                    continue
                if isinstance(v, (dict, list, str)):
                    stack.append((v, depth + 1))
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list, str)):
                    stack.append((item, depth + 1))
    return ""


def _youtube_entries_from_data(data) -> list[tuple[int, str, str]]:
    """从 ytInitialData / InnerTube JSON 中提取 [(播放量, 标题, videoId)]。"""
    if not isinstance(data, dict):
        return []
    seen: set[str] = set()
    found: list[tuple[int, str, str]] = []
    stack: list[object] = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            vid = ""
            for key in ("videoId", "contentId"):
                val = cur.get(key)
                if isinstance(val, str) and re.fullmatch(r"[\w\-]{6,20}", val):
                    vid = val
                    break
            if vid and vid not in seen:
                title = _yt_video_title(cur)
                views_text = _yt_view_text(cur)
                views = _parse_view_count_text(views_text)
                if title:
                    seen.add(vid)
                    found.append((views, title, vid))
            stack.extend(
                v for k, v in cur.items()
                if isinstance(v, (dict, list))
                and k not in {"title", "headline"}
            )
        elif isinstance(cur, list):
            stack.extend(v for v in cur if isinstance(v, (dict, list)))
    found.sort(key=lambda item: (-item[0], item[1]))
    return found


def _youtube_channel_videos(raw: str) -> list[tuple[int, str, str]]:
    """解析频道页 ytInitialData，返回 [(播放量, 标题, videoId)]，按播放量降序。"""
    data = None
    for marker in ('var ytInitialData =', 'window["ytInitialData"] =', "ytInitialData ="):
        idx = raw.find(marker)
        if idx < 0:
            continue
        start = raw.find("{", idx + len(marker))
        if start < 0:
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(raw[start:])
            break
        except Exception:
            continue
    return _youtube_entries_from_data(data)


def _youtube_popular_entries(raw: str, timeout: float) -> list[tuple[int, str, str]]:
    """点击频道页的“热门/Popular”排序按钮（InnerTube continuation），返回按播放量排序的视频。"""
    data = None
    for marker in ('var ytInitialData =', 'window["ytInitialData"] =', "ytInitialData ="):
        idx = raw.find(marker)
        if idx < 0:
            continue
        start = raw.find("{", idx + len(marker))
        if start < 0:
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(raw[start:])
            break
        except Exception:
            continue
    if not isinstance(data, dict):
        return []
    token = ""
    chips: list[dict] = []
    stack: list[object] = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if isinstance(cur.get("chipViewModel"), dict):
                chips.append(cur["chipViewModel"])
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(v for v in cur if isinstance(v, (dict, list)))

    def _first_token(node) -> str:
        walk: list[object] = [node]
        while walk:
            cur = walk.pop(0)
            if isinstance(cur, dict):
                cmd = cur.get("continuationCommand")
                if isinstance(cmd, dict) and isinstance(cmd.get("token"), str) and cmd["token"]:
                    return cmd["token"]
                walk.extend(v for v in cur.values() if isinstance(v, (dict, list)))
            elif isinstance(cur, list):
                walk.extend(v for v in cur if isinstance(v, (dict, list)))
        return ""

    for chip in chips:
        blob = json.dumps(chip, ensure_ascii=False)
        if re.search(r"Popular|熱門|热门|最多播放|最受歡迎|最受欢迎", blob, re.I):
            token = _first_token(chip)
            if token:
                break
    if not token:
        return []
    ver_m = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', raw)
    key_m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', raw)
    client_version = ver_m.group(1) if ver_m else "2.20261217.11.00"
    api_url = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
    if key_m:
        api_url += "&key=" + key_m.group(1)
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": client_version,
                "hl": "zh-TW",
                "gl": "TW",
            }
        },
        "continuation": token,
    }
    from tools.proxy_fetch import post_json_via_proxy

    result = None
    for _attempt in range(3):
        try:
            result = post_json_via_proxy(
                api_url,
                payload,
                timeout=min(5.0, max(3.0, float(timeout) / 2.0)),
                headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
            )
        except Exception:
            result = None
        if result:
            break
    return _youtube_entries_from_data(result) if result else []


def _youtube_channel_lookup(url: str, limit: float, started: float) -> str:
    import time as _time

    parsed = urlsplit(url)
    path = (parsed.path or "").strip("/")
    if not re.match(r"^(?:@[^/]+|channel/[^/]+|user/[^/]+|c/[^/]+)", path):
        return ""
    base_path = "/" + path.split("/videos")[0].split("/shorts")[0].split("/streams")[0].strip("/")
    page_url = f"https://www.youtube.com{base_path}/videos"
    cache_dir = os.path.expanduser("~/.cache/purrforge")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except Exception:
        cache_dir = "/tmp"
    cache_path = os.path.join(
        cache_dir,
        "yt-" + re.sub(r"[^A-Za-z0-9_.-]+", "_", base_path.strip("/")) + ".txt",
    )
    try:
        if os.path.exists(cache_path) and _time.time() - os.path.getmtime(cache_path) < 43200:
            cached = open(cache_path, encoding="utf-8").read().strip()
            if len(cached) > 120 and ("结论线索" in cached or "播放量" in cached):
                return cached[:4000]
    except Exception:
        pass
    remaining = limit - (_time.time() - started)
    if remaining < 1.0:
        return ""
    raw = ""
    # 公共只读代理偶发超时/502，短超时重试 4 次，避免一次抖动就整题失败。
    for _attempt in range(4):
        remaining = limit - (_time.time() - started)
        if remaining < 3.0:
            break
        try:
            from tools.proxy_fetch import get_text_via_proxy

            raw = get_text_via_proxy(
                page_url,
                timeout=min(5.0, max(3.0, remaining - 2.0)),
                headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
            )
            if raw and "ytInitialData" in raw:
                break
            raw = ""
        except Exception:
            raw = ""
        _time.sleep(1.0)
    if not raw:
        remaining = limit - (_time.time() - started)
        for proxy_tpl in (
            "https://api.allorigins.win/raw?url={}",
            "https://api.codetabs.com/v1/proxy?quest={}",
        ):
            if remaining < 2.0:
                break
            try:
                import requests as _rq

                res = _rq.get(
                    proxy_tpl.format(quote(page_url, safe="")),
                    timeout=max(2.0, min(6.0, remaining * 0.6)),
                    headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
                    proxies={"http": "", "https": ""},
                )
                if res is not None and res.status_code == 200 and "ytInitialData" in (res.text or ""):
                    raw = res.text
                    break
            except Exception:
                continue
    if not raw:
        remaining = limit - (_time.time() - started)
        try:
            import requests as _rq

            proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or ""
            if proxy:
                verify = (
                    os.getenv("REQUESTS_CA_BUNDLE")
                    or os.getenv("SSL_CERT_FILE")
                    or True
                )
                res = _rq.get(
                    page_url,
                    timeout=max(2.0, min(6.0, remaining * 0.5)),
                    headers={
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                    },
                    verify=verify,
                )
                if res is not None and res.status_code == 200 and "ytInitialData" in (res.text or ""):
                    raw = res.text
        except Exception:
            raw = ""
    if not raw:
        try:
            res = fetcher.fetch(
                page_url,
                timeout=max(1.0, min(3.0, limit - (_time.time() - started))),
                retries=0,
                max_attempts=1,
                use_cache=True,
            )
            if res.ok and res.raw:
                direct_raw = fetcher.decode_body(res.raw, "")
                if "ytInitialData" in direct_raw:
                    raw = direct_raw
        except Exception:
            raw = ""
    if not raw:
        return ""
    # 先尝试“热门/Popular”排序（频道默认按最新排序，不能直接当最高播放量）
    popular: list[tuple[int, str, str]] = []
    remaining = limit - (_time.time() - started)
    if remaining >= 3.0:
        try:
            popular = _youtube_popular_entries(raw, min(12.0, remaining - 1.0))
        except Exception:
            popular = []
    entries = popular or _youtube_channel_videos(raw)
    if not entries:
        return ""
    if popular and popular[0][0] > 0:
        best = popular
    else:
        best = entries
    if not best:
        return ""
    if best[0][0] <= 0:
        lines = ["YouTube 频道视频列表（页面未显示可比较的播放量，无法判断最高播放量）："]
        for idx, (_views, title, vid) in enumerate(best[:10], 1):
            lines.append(f"{idx}. {title}（{vid}）")
        return "\n".join(lines)[:3000]
    if not popular:
        # 未拿到“热门”排序时只给出来源列表，不能把最新视频误当成最高播放量。
        lines = ["YouTube 频道视频列表（未取得热门排序，不能据此判定最高播放量）："]
        for idx, (views, title, vid) in enumerate(best[:10], 1):
            lines.append(f"{idx}. {title} — 约 {views:,} 次播放（{vid}）")
        return "\n".join(lines)[:3000]
    lines = ["YouTube 频道视频页（按“热门/Popular”排序后的播放量降序）："]
    for idx, (views, title, vid) in enumerate(best[:10], 1):
        lines.append(f"{idx}. {title} — 约 {views:,} 次播放（{vid}）")
    lines.append(
        f"结论线索：频道视频页中播放量最高的是《{best[0][1]}》（约 {best[0][0]:,} 次播放，videoId={best[0][2]}）。"
    )
    text = "\n".join(lines)[:4000]
    try:
        with open(cache_path, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        pass
    return text


def _youtube_video_id(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host in {"youtu.be", "www.youtu.be"}:
        match = re.match(r"^/([\w-]{6,20})", path)
        return match.group(1) if match else ""
    if "youtube" in host:
        match = re.search(r"(?:[?&]v=|/(?:shorts|embed|live)/)([\w-]{6,20})", url)
        return match.group(1) if match else ""
    return ""


def _youtube_lookup(url: str, timeout: int) -> str:
    """YouTube 无法直连时至少尝试公开 oEmbed/页面摘要，读不到再返回失败。"""
    import time as _time

    # 频道页经代理抓取 + 热门排序 InnerTube POST 通常共需 4–6 秒，但公共代理偶发抖动，
    # 需要留出多次短超时重试的预算；普通视频页仍保持 14 秒上限。
    video_id = _youtube_video_id(url)
    limit = 40.0 if not video_id else min(14.0, max(8.0, float(timeout)))
    started = _time.time()
    if not video_id:
        channel_text = _youtube_channel_lookup(url, limit, started)
        if channel_text:
            return channel_text
    if video_id:
        watch = f"https://www.youtube.com/watch?v={video_id}"
        oembed = (
            "https://www.youtube.com/oembed?url="
            + quote(watch, safe="")
            + "&format=json"
        )
        try:
            res = fetcher.fetch(
                oembed,
                timeout=min(3.0, limit),
                retries=0,
                max_attempts=1,
                use_cache=True,
            )
            if res.ok and res.text:
                data = json.loads(res.text)
                title = str(data.get("title") or "").strip()
                author = str(data.get("author_name") or "").strip()
                if title or author:
                    return (
                        "YouTube 公开视频元数据："
                        f"标题：{title or '未知'}；频道：{author or '未知'}。"
                        "（当前环境无法读取完整播放页/播放量，请结合搜索结果核对）"
                    )
        except Exception:
            pass
    remaining = limit - (_time.time() - started)
    if remaining >= 1.0:
        try:
            res = fetcher.fetch(
                url,
                timeout=max(1.0, remaining),
                mobile=True,
                retries=0,
                max_attempts=1,
                use_cache=True,
            )
            if res.ok and res.text:
                raw = res.text
                title_m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
                desc_m = re.search(
                    r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)',
                    raw,
                    re.I,
                ) or re.search(
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:name|property)=["\'](?:description|og:description)["\']',
                    raw,
                    re.I,
                )
                title = html.unescape(title_m.group(1)).strip() if title_m else ""
                desc = html.unescape(desc_m.group(1)).strip() if desc_m else ""
                if title or desc:
                    return (
                        f"YouTube 页面摘要：\n标题：{title[:300]}\n简介：{desc[:1200]}"
                    )
        except Exception:
            pass
    return "网页读取失败：当前网络环境无法直连 YouTube，请改用公开索引/站外资料。"


def _weibo_detail_mid(url: str) -> str:
    """从微博详情/单条链接中取数字 mid。"""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if "weibo.com" not in host and "weibo.cn" not in host:
        return ""
    m = re.search(r"/detail/(\d{15,20})", path) or re.search(r"/detail/(\d{15,20})", url)
    if m:
        return m.group(1)
    if host.endswith("weibo.com"):
        # 新版微博单条链接：weibo.com/<uid>/<mid>
        m = re.search(r"^/\d{4,20}/(\d{15,20})(?:[/?#]|$)", path)
        if m:
            return m.group(1)
    if host.endswith("m.weibo.cn") or host.endswith("weibo.cn"):
        m = re.search(r"/(?:status|detail)/(\d{15,20})", path)
        if m:
            return m.group(1)
        m = re.match(r"^/(\d{15,20})(?:[/?#]|$)", path)
        if m:
            return m.group(1)
    return ""


def sina_weibo_post(mid: str, timeout: int = 8) -> str:
    """微博正文在新浪新闻的公开镜像页；支持榜单截图 OCR。"""
    mid = re.sub(r"\D", "", mid or "")
    if len(mid) < 15:
        return ""
    mirror_urls = [
        f"https://sina.cn/news/detail/{mid}.html",
        f"https://www.sina.cn/news/detail/{mid}.html",
    ]
    res = None
    raw = ""
    mirror = mirror_urls[0]
    for attempt, candidate in enumerate(mirror_urls):
        res = fetcher.fetch(
            candidate,
            timeout=min(timeout, 8),
            retries=0,
            use_cache=(attempt == 0),
            mobile=True,
        )
        if not res.ok or not res.raw:
            continue
        raw = fetcher.decode_body(res.raw, "")
        if "Sina Visitor System" in raw:
            continue
        cand_title = (res.title or "").strip()
        # 详情页偶发被新浪改写为通用资讯流（标题“手机新浪网”且无微博发布信息），换域名重试
        if "手机新浪网" in cand_title and "微博" not in cand_title:
            continue
        if not any(k in raw for k in ("来自 微博", "发布于", "微博正文")):
            continue
        mirror = candidate
        break
    else:
        return ""
    text = (res.text or "").strip()
    title = (res.title or "").strip()
    # 只保留正文核心片段，避免整页导航噪声
    content = ""
    m = re.search(r"<article[^>]*>(.*?)</article>", raw, re.S | re.I)
    if m:
        block = re.sub(r"<br\s*/?>", "\n", m.group(1), flags=re.I)
        block = re.sub(r"<[^>]+>", " ", block)
        content = re.sub(r"[ \t]+", " ", html.unescape(block)).strip()
    if not content:
        content = text[:3000]
    lines = [f"新浪新闻·微博镜像：{mirror}"]
    if title:
        lines.append(f"标题：{title}")
    if content:
        lines.append(f"微博正文：{content[:2600]}")
    # 若正文含榜单/名单/排名等图片线索，优先 OCR 正文配图（前 2 张）
    image_urls: list[str] = []
    for im in re.finditer(r"<img[^>]+src=[\"']([^\"']+)[\"']", raw, re.I):
        src = html.unescape(im.group(1)).strip()
        if src.startswith("//"):
            src = "https:" + src
        if "sinaimg" not in src:
            continue
        # 头像/站点图标跳过；正文配图常为 wx*.sinaimg.cn/(middle|thumbnail|large)/<pid>.jpg
        if not re.search(r"/(?:middle|thumbnail|large|mw\d+|orj\d+|small)/", src):
            continue
        if "tva" in src or "crop." in src:
            continue
        src = re.sub(r"/(?:large|thumbnail|small|orj\d+|middle)/", "/mw690/", src)
        src = re.sub(r"^http://", "https://", src)
        if src not in image_urls:
            image_urls.append(src)
    ocr_parts: list[str] = []
    for img in image_urls[:2]:
        ocr_text = _ocr_remote_image(img, timeout)
        if ocr_text and len(ocr_text) >= 8:
            ocr_parts.append(ocr_text[:1800])
    if ocr_parts:
        lines.append("配图OCR：" + " || ".join(ocr_parts))
    return "\n".join(lines)


def _format_profile(platform: str, url: str, fields: dict) -> str:
    labels = (
        ("nickname", "账号昵称"),
        ("id", "账号ID"),
        ("signature", "个人简介"),
        ("verify", "认证信息"),
        ("school", "学校/资料"),
        ("location", "主页公开所在地"),
        ("age", "主页公开年龄"),
        ("ip_location", "IP属地（主页公开所在地）"),
        ("heat", "账号热度（公开获赞/粉丝数据）"),
        ("extra", "其他资料"),
    )
    lines = [f"来源平台：{platform}主页"]
    for key, label in labels:
        val = " ".join(str(fields.get(key) or "").split())
        if val:
            lines.append(f"{label}：{val}")
    if len(lines) == 1:
        return ""
    lines.append(f"主页链接：{url}")
    lines.append(
        f"查询时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}。"
    )
    return "\n".join(lines)


def _social_profile_target(url: str):
    """识别抖音/小红书/B站/微博等公开主页链接 -> (平台, 标识)。"""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or ""
    if (
        host in {"douyin.com", "v.douyin.com", "iesdouyin.com"}
        or host.endswith(".douyin.com")
        or host.endswith(".iesdouyin.com")
    ):
        qm = re.search(r"(?:^|&)sec_uid=([^&]+)", parsed.query or "")
        if qm:
            return ("douyin", unquote(qm.group(1)))
        m = re.search(r"/user/([A-Za-z0-9_\-]{8,})", path)
        if m:
            return ("douyin", m.group(1))
        m = re.search(r"/share/user/([A-Za-z0-9_\-]{8,})", path)
        if m:
            return ("douyin", m.group(1))
    if host in {"xiaohongshu.com", "xhslink.com"} or host.endswith(".xiaohongshu.com"):
        m = re.search(r"/user/profile/([0-9a-fA-F]{16,32})", path)
        if m:
            return ("xiaohongshu", m.group(1))
    if host == "space.bilibili.com":
        m = re.fullmatch(r"/(\d+)/?", path)
        if m:
            return ("bilibili", m.group(1))
    if host in {"weibo.com", "m.weibo.cn"} or host.endswith(".weibo.com") or host.endswith(".weibo.cn"):
        m = re.search(r"/(?:u|profile)/(\d{6,})", path) or re.search(r"[?&]value=(\d{6,})", url)
        if m:
            return ("weibo", m.group(1))
    return None


def _douyin_api_meta(sec_uid: str, timeout: int = 5) -> dict:
    """读取抖音旧公开接口的基础资料（昵称、获赞数），用于同名账号排序消歧。"""
    api = "https://www.iesdouyin.com/web/api/v2/user/info/?" + urlencode(
        {"sec_uid": sec_uid}
    )
    try:
        res = fetcher.fetch(api, timeout=min(max(2, timeout), 6), retries=0, use_cache=True)
        raw = fetcher.decode_body(res.raw, "") if res.ok and res.raw else ""
    except Exception:
        raw = ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    user = data.get("user_info") or data.get("user") or data.get("data") or data
    if isinstance(user, dict) and isinstance(user.get("user_info"), dict):
        user = user["user_info"]
    if not isinstance(user, dict):
        return {}
    heat_raw = (
        user.get("total_favorited")
        or user.get("follower_count")
        or user.get("mplatform_followers_count")
        or 0
    )
    try:
        heat = int(heat_raw)
    except Exception:
        heat = 0
    return {
        "nickname": user.get("nickname") or "",
        "short_id": user.get("short_id") or user.get("unique_id") or "",
        "signature": user.get("signature") or "",
        "heat": heat,
    }


def _douyin_browser_profile(sec_uid: str, timeout: int) -> dict:
    """旧公开接口不含年龄/所在地时，用无头浏览器渲染主页并解析内嵌资料。"""
    try:
        from tools.browser_render import render_page

        rendered = render_page(
            f"https://www.douyin.com/user/{sec_uid}",
            timeout=min(max(14.0, float(timeout)), 20.0),
            wait_seconds=min(max(8.0, float(timeout) * 0.6), 12.0),
            block_media=False,
        )
    except Exception:
        return {}
    html = rendered.get("html") or ""
    text = rendered.get("text") or ""
    if not html and not text:
        return {}
    hay = html + "\n" + text
    # 抖音页面内嵌 JSON 常被转义为 \"nickname\":\"...\"；统一还原后再提取。
    norm_html = html.replace('\\"', '"')
    norm_text = text.replace('\\"', '"')

    def first(pat: str, source: str = norm_html) -> str:
        m = re.search(pat, source)
        return _json_field(m.group(1)) if m else ""

    out: dict = {}
    out["nickname"] = first(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"')
    out["signature"] = first(r'"(?:desc|signature)"\s*:\s*"((?:[^"\\]|\\.)*)"')
    out["id"] = first(r'"unique_id"\s*:\s*"((?:[^"\\]|\\.)*)"')
    out["verify"] = first(r'"(?:custom_verify|enterprise_verify_reason)"\s*:\s*"((?:[^"\\]|\\.)*)"')
    out["school"] = first(r'"(?:school_name|schoolName)"\s*:\s*"((?:[^"\\]|\\.)*)"')
    ip_raw = first(
        r'"(?:ipLocation|ip_location)"\s*:\s*"((?:[^"\\]|\\.)*)"'
    )
    if not ip_raw:
        m = re.search(r"IP属地[:：]?\s*([\u4e00-\u9fff]{2,10})", norm_text)
        ip_raw = m.group(1) if m else ""
    ip_clean = re.sub(r"^IP属地[:：]?\s*", "", ip_raw).strip()
    if ip_clean:
        out["ip_location"] = ip_clean
    province = first(r'"province"\s*:\s*"((?:[^"\\]|\\.)*)"').strip()
    city = first(r'"city"\s*:\s*"((?:[^"\\]|\\.)*)"').strip()
    location = first(r'"location"\s*:\s*"((?:[^"\\]|\\.)*)"').strip()
    if not location and province:
        location = province + (f"·{city}" if city and city != province else "")
    if location:
        out["location"] = location
    age_raw = first(r'"age"\s*:\s*"?(-?\d{1,3})"?')
    if age_raw:
        try:
            age_i = int(age_raw)
            if 1 <= age_i <= 120:
                out["age"] = f"{age_i}岁"
            else:
                out["age_private"] = "未填写"
        except Exception:
            pass
    if not out.get("age"):
        m = re.search(r"(?:年龄|IP属地[^\n]{0,30}?)\s*[:：]?\s*(\d{1,2})\s*岁", norm_text)
        if m:
            out["age"] = f"{m.group(1)}岁"
    if not out.get("nickname"):
        m = re.search(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"', hay)
        if m:
            out["nickname"] = _json_field(m.group(1))
    return out


def _douyin_profile(sec_uid: str, url: str, timeout: int) -> str:
    raw = ""
    api = "https://www.iesdouyin.com/web/api/v2/user/info/?" + urlencode(
        {"sec_uid": sec_uid}
    )
    try:
        res = fetcher.fetch(api, timeout=min(timeout, 5), retries=0, use_cache=True)
        raw = fetcher.decode_body(res.raw, "") if res.ok and res.raw else ""
    except Exception:
        raw = ""
    fields: dict = {}
    notes: list[str] = []
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if isinstance(data, dict):
            user = data.get("user") or data.get("data") or data
            if isinstance(user, dict) and isinstance(user.get("user_info"), dict):
                user = user["user_info"]
            if isinstance(user, dict):
                fields["nickname"] = user.get("nickname") or ""
                fields["signature"] = user.get("signature") or ""
                fields["verify"] = user.get("custom_verify") or ""
                fields["school"] = user.get("school_name") or user.get("school") or ""
                fields["id"] = user.get("unique_id") or user.get("short_id") or ""
                province = str(user.get("province") or "").strip()
                city = str(user.get("city") or "").strip()
                location = str(user.get("location") or "").strip()
                if not location and province:
                    location = province + (f"·{city}" if city and city != province else "")
                if location:
                    fields["location"] = location
                if user.get("age"):
                    try:
                        age_val = int(user.get("age"))
                    except Exception:
                        age_val = 0
                    if 1 <= age_val <= 120:
                        fields["age"] = f"{age_val}岁"
                ip_loc = str(user.get("ip_location") or "").strip()
                if ip_loc:
                    fields["ip_location"] = ip_loc
                extra = []
                for key, label in (("province", "省份"), ("city", "城市"), ("age", "年龄")):
                    if user.get(key) and str(user.get(key)) != "-1":
                        extra.append(f"{label} {user.get(key)}")
                heat_raw = (
                    user.get("total_favorited")
                    or user.get("follower_count")
                    or user.get("mplatform_followers_count")
                )
                try:
                    heat_val = int(heat_raw) if heat_raw is not None else 0
                except Exception:
                    heat_val = 0
                if heat_val > 0:
                    fields["heat"] = f"获赞/粉丝量级 {heat_val}"
                    extra.append(f"获赞/粉丝量级 {heat_val}")
                if extra:
                    fields["extra"] = "，".join(extra)
    page = ""
    if not fields.get("nickname") and not fields.get("signature"):
        for page_url in (
            f"https://www.douyin.com/user/{sec_uid}",
            f"https://www.iesdouyin.com/share/user/{sec_uid}",
        ):
            page = _raw_get(page_url, min(timeout, 6))
            if page and ("signature" in page or "nickname" in page):
                break
        if page:
            def first(pat: str) -> str:
                m = re.search(pat, page)
                return _json_field(m.group(1)) if m else ""
            fields.setdefault("nickname", "")
            fields["nickname"] = fields.get("nickname") or first(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"')
            fields["signature"] = fields.get("signature") or first(r'"signature"\s*:\s*"((?:[^"\\]|\\.)*)"')
            fields["school"] = fields.get("school") or first(r'"(?:school_name|schoolName)"\s*:\s*"((?:[^"\\]|\\.)*)"')
            fields["verify"] = fields.get("verify") or first(r'"(?:custom_verify|enterprise_verify_reason)"\s*:\s*"((?:[^"\\]|\\.)*)"')
            fields["id"] = fields.get("id") or first(r'"unique_id"\s*:\s*"((?:[^"\\]|\\.)*)"')
            if not fields.get("location"):
                fields["location"] = first(r'"(?:location|province_name)"\s*:\s*"((?:[^"\\]|\\.)*)"')
            if not fields.get("ip_location"):
                fields["ip_location"] = first(r'"ip_location"\s*:\s*"([^"]*)"')
            if not fields.get("age"):
                age_val = first(r'"age"\s*:\s*"?(\d{1,2})"?')
                if age_val and 1 <= int(age_val) <= 120:
                    fields["age"] = f"{age_val}岁"
            if not fields.get("signature"):
                fields["signature"] = _meta_desc(page)
    # 旧接口与静态页通常没有年龄/所在地，且主页已被反爬 JS 保护：用无头浏览器补抓公开资料
    # 只要年龄或详细所在地任一缺失就渲染（不能因旧接口带了 IP 属地就跳过）。
    if not fields.get("age") or not fields.get("location"):
        try:
            rendered = _douyin_browser_profile(sec_uid, timeout)
        except Exception:
            rendered = {}
        if isinstance(rendered, dict) and rendered:
            for key in ("nickname", "signature", "id", "verify", "school", "location", "age", "ip_location"):
                if rendered.get(key):
                    fields[key] = rendered[key]
            if rendered.get("age_private") and not fields.get("age"):
                notes.append("主页年龄字段未填写（未公开）")
    if not fields.get("age") and not any("年龄" in n for n in notes):
        notes.append("主页未公开年龄")
    if not fields.get("location"):
        if fields.get("ip_location"):
            if not any("所在地" in n for n in notes):
                notes.append(
                    f"主页未单独填写所在地（主页公开显示 IP 属地：{fields.get('ip_location')}）"
                )
        elif not any("所在地" in n for n in notes):
            notes.append("主页未填写所在地")
    if notes:
        old_extra = fields.get("extra") or ""
        fields["extra"] = "；".join([x for x in (old_extra, *notes) if x])
    return _format_profile("抖音", url, fields)


def _douyin_video_id(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if "douyin.com" not in host:
        return ""
    m = re.search(r"/(?:share/)?video/(\d{8,})", parsed.path or "")
    return m.group(1) if m else ""


def _douyin_video_author(url: str, timeout: int) -> str:
    """抖音视频页 -> 分享页内嵌作者 sec_uid -> 作者主页（校验由上层按昵称做）。"""
    vid = _douyin_video_id(url)
    if not vid:
        return ""
    try:
        res = fetcher.fetch(
            f"https://www.iesdouyin.com/share/video/{vid}/",
            timeout=min(timeout, 6),
            retries=0,
            max_attempts=1,
            use_cache=True,
            mobile=True,
        )
        raw = fetcher.decode_body(res.raw, "") if res.ok and res.raw else ""
    except Exception:
        raw = ""
    if not raw:
        return ""
    m = re.search(r'"sec_uid"\s*:\s*"([A-Za-z0-9_\-]{8,})"', raw)
    if not m:
        m = re.search(r"sec_uid=([A-Za-z0-9_\-]{8,})", raw)
    if not m:
        return ""
    sec_uid = _json_field(m.group(1))
    if not sec_uid:
        return ""
    return _douyin_profile(
        sec_uid, f"https://www.douyin.com/user/{sec_uid}", timeout
    )


def _xiaohongshu_profile(user_id: str, url: str, timeout: int) -> str:
    page = _raw_get(f"https://www.xiaohongshu.com/user/profile/{user_id}", min(timeout, 6))
    fields: dict = {}
    if page:
        def first(pat: str) -> str:
            m = re.search(pat, page)
            return _json_field(m.group(1)) if m else ""
        fields["nickname"] = first(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"')
        fields["signature"] = first(r'"desc"\s*:\s*"((?:[^"\\]|\\.)*)"')
        fields["id"] = first(r'"red_id"\s*:\s*"([^"]*)"')
        tags: list[str] = []
        m = re.search(r'"tags"\s*:\s*\[(.*?)\]', page)
        if m:
            for tm in re.finditer(r'"name"\s*:\s*"((?:[^"\\]|\\.)*)"', m.group(1)):
                val = _json_field(tm.group(1)).strip()
                if val and val not in tags:
                    tags.append(val)
        if tags:
            fields["school"] = "、".join(tags[:8])
        if not fields.get("signature"):
            fields["signature"] = _meta_desc(page)
    return _format_profile("小红书", url, fields)


def _weibo_visitor_profile(uid: str, timeout: int) -> dict | None:
    """微博匿名接口常见 432/登录墙：先取 passport 访客 Cookie 再读 profile/info。"""
    try:
        from curl_cffi import requests as creq
    except Exception:
        return None
    limit = max(2.0, float(min(timeout, 8)))
    try:
        session = creq.Session(impersonate="chrome")
        fp = (
            '{"os":"1","browser":"Chrome124,0,0,0","fonts":"undefined",'
            '"screenInfo":"1920*1080*24","plugins":""}'
        )
        r1 = session.post(
            "https://passport.weibo.com/visitor/genvisitor",
            data={"cb": "gen_callback", "fp": fp},
            headers={"Referer": "https://weibo.com/"},
            timeout=min(3.0, limit),
        )
        m = re.search(r'"tid"\s*:\s*"([^"]+)"', r1.text or "")
        if not m:
            return None
        session.get(
            "https://passport.weibo.com/visitor/visitor",
            params={
                "a": "incarnate",
                "t": m.group(1),
                "w": "2",
                "c": "095",
                "gc": "",
                "cb": "cross_domain",
                "from": "weibo",
            },
            headers={"Referer": "https://weibo.com/"},
            timeout=min(3.0, limit),
        )
        r2 = session.get(
            "https://weibo.com/ajax/profile/info",
            params={"uid": uid},
            headers={
                "Referer": f"https://weibo.com/u/{uid}",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=min(3.0, limit),
        )
        if r2.status_code != 200:
            return None
        data = r2.json()
        if isinstance(data, dict) and data.get("ok"):
            user = (data.get("data") or {}).get("user")
            return user if isinstance(user, dict) else None
    except Exception:
        return None
    return None


def _weibo_profile(uid: str, url: str, timeout: int) -> str:
    raw = _raw_get(
        "https://m.weibo.cn/api/container/getIndex?type=uid&value=" + quote(uid),
        min(timeout, 5),
        max_bytes=128 * 1024,
    )
    fields: dict = {}
    info = None
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                info = (data.get("data") or {}).get("userInfo")
        except Exception:
            info = None
    if not isinstance(info, dict):
        raw2 = _raw_get("https://weibo.com/ajax/profile/info?uid=" + quote(uid), min(timeout, 5), max_bytes=128 * 1024)
        if raw2:
            try:
                data2 = json.loads(raw2)
                if isinstance(data2, dict):
                    info = (data2.get("data") or {}).get("user")
            except Exception:
                info = None
    if not isinstance(info, dict):
        info = _weibo_visitor_profile(uid, timeout)
    if isinstance(info, dict):
        fields["nickname"] = info.get("screen_name") or ""
        fields["signature"] = info.get("description") or info.get("desc_text") or ""
        fields["verify"] = info.get("verified_reason") or ""
        fields["school"] = info.get("school") or ""
        fields["location"] = info.get("location") or ""
        fields["id"] = str(info.get("id") or uid)
        extra = []
        if info.get("gender"):
            extra.append(str(info.get("gender")))
        if info.get("followers_count"):
            extra.append(f"粉丝 {info.get('followers_count')}")
        if extra:
            fields["extra"] = "，".join(extra)
    return _format_profile("微博", url, fields)


def _fetch_social_profile(kind: str, ident: str, url: str, timeout: int) -> str:
    if kind == "douyin":
        return _douyin_profile(ident, url, timeout)
    if kind == "xiaohongshu":
        return _xiaohongshu_profile(ident, url, timeout)
    if kind == "weibo":
        return _weibo_profile(ident, url, timeout)
    return ""


def _pdf_ocr(raw: bytes, timeout: int, max_pages: int = 4) -> str:
    """扫描版 PDF 没有文本层时，渲染前几页再用 RapidOCR 识别。"""
    import os
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="pf-pdf-")
    pdf_path = os.path.join(tmpdir, "doc.pdf")
    with open(pdf_path, "wb") as fh:
        fh.write(raw)
    try:
        ocr_deadline = time.time() + max(3.0, float(timeout))
        subprocess.run(
            ["pdftoppm", "-r", "150", "-png", "-f", "1", "-l", str(max_pages),
             pdf_path, os.path.join(tmpdir, "page")],
            capture_output=True,
            timeout=max(2, min(20, int(timeout))),
            check=False,
        )
        try:
            from tools.image_understand import get_ocr_engine, _OCR_ENGINE_LOCK

            engine = get_ocr_engine()
        except Exception:
            return ""
        texts: list[str] = []
        for name in sorted(os.listdir(tmpdir)):
            if time.time() >= ocr_deadline:
                break
            if not name.endswith(".png"):
                continue
            try:
                with _OCR_ENGINE_LOCK:
                    result, _ = engine(os.path.join(tmpdir, name))
            except Exception:
                continue
            for item in result or []:
                if len(item) >= 2 and item[1]:
                    texts.append(str(item[1]))
        return " ".join(" ".join(texts).split())
    except Exception:
        return ""
    finally:
        for name in os.listdir(tmpdir):
            try:
                os.remove(os.path.join(tmpdir, name))
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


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

        parsed_host = (urlsplit(url).hostname or "").lower()
        if parsed_host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtube-nocookie.com"} or parsed_host.endswith(".youtube.com"):
            return _youtube_lookup(url, timeout)

        # 抖音短链（v.douyin.com/xxx）先解析 302 到带 sec_uid 的最终地址
        if parsed_host == "v.douyin.com" or parsed_host.endswith(".v.douyin.com"):
            try:
                resolved = fetcher.fetch(
                    url, timeout=min(timeout, 8), retries=0, use_cache=True, mobile=True
                )
                final_url = getattr(resolved, "url", "") or ""
            except Exception:
                final_url = ""
            if final_url:
                final_social = _social_profile_target(final_url)
                if final_social and final_social[0] == "douyin":
                    profile_text = _douyin_profile(
                        final_social[1], final_url, timeout
                    )
                    if profile_text:
                        return profile_text
                url = final_url

        douyin_vid = _douyin_video_id(url)
        if douyin_vid:
            author_text = _douyin_video_author(url, timeout)
            if author_text:
                return author_text
            return "网页读取失败：抖音视频页未能解析到作者主页信息。"

        weibo_mid = _weibo_detail_mid(url)
        if weibo_mid:
            mirror_text = sina_weibo_post(weibo_mid, timeout)
            if mirror_text:
                return mirror_text

        social = _social_profile_target(url)
        if social and social[0] in {"douyin", "xiaohongshu", "weibo"}:
            profile_text = _fetch_social_profile(social[0], social[1], url, timeout)
            if profile_text:
                return profile_text

        zhihu_token = _zhihu_profile_token(url)
        if zhihu_token:
            return _fetch_zhihu_stats(zhihu_token, timeout)

        headers = {}
        if check_only:
            headers["Range"] = "bytes=0-0"
        result = fetcher.fetch(
            url,
            timeout=timeout,
            extra_headers=headers,
            max_bytes=MAX_PDF_BYTES,
            retries=1,
            throttle=0.3,
            use_cache=False,
        )
        if not result.ok:
            return f"网页读取失败：{result.error}"

        content_type = result.content_type
        if result.is_image:
            if check_only:
                if not result.raw:
                    return "图片链接不可用：服务器返回空图片内容。"
                return (
                    f"图片链接可访问。\nURL：{url}\n"
                    f"媒体类型：{content_type}"
                )
            size_note = (
                f"至少 {MAX_RESPONSE_BYTES} 字节（达到读取上限）"
                if len(result.raw) > MAX_RESPONSE_BYTES
                else f"{len(result.raw)} 字节"
            )
            return (
                f"图片资源可访问。\nURL：{url}\n"
                f"媒体类型：{content_type}\n读取数据：{size_note}\n"
                "说明：当前工具仅验证链接并读取媒体信息，不进行视觉内容识别。"
            )
        if result.is_pdf:
            if check_only:
                return (
                    f"PDF 链接可访问。\nURL：{url}\n"
                    "媒体类型：application/pdf"
                )
            raw = result.raw
            if len(raw) > MAX_PDF_BYTES:
                return "网页读取失败：PDF 超过 5 MiB 读取上限。"
            try:
                process = subprocess.run(
                    ["pdftotext", "-layout", "-", "-"],
                    input=raw,
                    capture_output=True,
                    timeout=timeout,
                )
            except Exception as exc:
                return (
                    "网页读取失败：PDF 解析失败："
                    f"{type(exc).__name__}: {exc}"
                )
            if process.returncode != 0:
                return "网页读取失败：PDF 解析失败。"
            text = " ".join(process.stdout.decode("utf-8", "replace").split())
            if len(text) < 80:
                # 文本层几乎为空 → 扫描版，走 OCR 兜底
                ocr_text = _pdf_ocr(raw, timeout)
                if ocr_text:
                    text = ocr_text
            note = "（已截断）" if len(text) > max_chars else ""
            return (
                f"标题：(PDF)\nURL：{url}\n正文：\n"
                f"{text[:max_chars]}{note}"
            )
        if not result.is_html:
            return f"不支持的内容类型：{content_type}"

        text = " ".join(result.text.split())
        title = result.title or "(无标题)"
        image_links = fetcher.format_image_links(
            result.url, result.image_links, MAX_EXTRACTED_IMAGE_LINKS
        )
        if len(result.raw) > MAX_RESPONSE_BYTES:
            text = text[:max_chars].rstrip()
            output = (
                f"标题：{title}\nURL：{url}\n正文：\n{text}\n"
                "（网页体积超过读取上限，仅处理前 512 KiB）"
            )
            return output + (f"\n{image_links}" if image_links else "")
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + "..."
        if text:
            output = f"标题：{title}\nURL：{url}\n正文：\n{text}"
        else:
            output = f"标题：{title}\nURL：{url}\n正文：（无可读文本）"
        # 正文抽取会丢掉表格、发布时间与结构化实体，这里补回来
        try:
            if len(result.raw) <= MAX_RESPONSE_BYTES:
                markup = fetcher.decode_body(result.raw, "")
                struct = html_struct(markup, url)
                if struct:
                    output += f"\n{struct}"
            hint = source_hints(url)
            if hint:
                output += f"\n来源类型：{hint}"
        except Exception:
            pass
        return output + (f"\n{image_links}" if image_links else "")

