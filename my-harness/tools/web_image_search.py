import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlencode, urlsplit

from core.tool_base import Tool
from tools.query_terms import split_query_terms, term_matches

MAX_IMAGE_RESULTS = 8
IMAGE_TYPES = ("表情包", "梗图", "照片", "图片", "相片", "壁纸", "头像", "原图")
IMAGE_REQUEST_VERBS = ("找", "搜", "搜索", "要", "想要", "需要", "给我", "发我")
IMAGE_QUERY_STOPWORDS = frozenset(
    {
        "图片",
        "照片",
        "相片",
        "表情包",
        "表情",
        "梗图",
        "壁纸",
        "头像",
        "原图",
        "高清",
        "包",
        "jpg",
        "jpeg",
        "png",
        # 请求里的量词/动词，避免把“给张奶龙照片”拆成“张奶龙”
        "张",
        "份",
        "副",
        "条",
        "个",
        "位",
        "来",
        "拿",
        "换",
        "求",
        "整",
        "搞",
        "想",
    }
)
IMAGE_INTENT_TERMS = {
    "照片": ("照片", "实拍", "摄影", "写真"),
    "相片": ("相片", "照片", "实拍", "摄影", "写真"),
    "图片": ("图片", "照片", "相片", "实拍", "摄影"),
    "原图": ("原图", "高清", "照片"),
    "壁纸": ("壁纸", "背景图"),
    "头像": ("头像", "大头照"),
    "表情包": ("表情包", "表情", "梗图"),
    "梗图": ("梗图", "表情包", "表情"),
}
LOW_RELEVANCE_TITLE_TERMS = (
    "游戏中心",
    "游戏攻略",
    "下载安装",
    "app下载安装",
)

# “给张X照片”“来张X表情包”里的“张”是量词；但如果用户说的是
# “给我张杰照片”，张是姓氏，不能去掉。这里只处理句首的“动词+张”。
_LEADING_MEASURE_RE = re.compile(
    r"^(?:(?:请|麻烦|帮我)\s*)?(?:(?:给我|发我)\s*)?"
    r"(?:给|来|发|要|拿|换|求|整|搞)张"
)


def _strip_leading_measure(query: str) -> str:
    normalized = unicodedata.normalize("NFKC", query).strip()
    stripped = _LEADING_MEASURE_RE.sub("", normalized, count=1).strip()
    return stripped or normalized


def _query_terms(query: str) -> list[str]:
    return [
        term
        for term in split_query_terms(_strip_leading_measure(query))
        if term not in IMAGE_QUERY_STOPWORDS
    ]


def build_image_search_query(query: str) -> str:
    return " ".join(_query_terms(query))


def requires_image_search(query: str) -> bool:
    normalized = unicodedata.normalize("NFKC", query).casefold().strip()
    if not any(term in normalized for term in IMAGE_TYPES):
        return False
    if any(
        phrase in normalized
        for phrase in ("这张照片", "这张图片", "照片里", "图片里", "图中")
    ):
        return False
    if not build_image_search_query(query):
        return False
    return any(verb in normalized for verb in IMAGE_REQUEST_VERBS) or normalized.rstrip(
        "。.!?！？ "
    ).endswith(IMAGE_TYPES)


def _matches_query(result: dict, query_terms: list[str]) -> bool:
    if not query_terms:
        return False
    fields = (
        result.get("title", ""),
        result.get("source", ""),
        result.get("url", ""),
        result.get("image", ""),
    )
    searchable = unicodedata.normalize(
        "NFKC",
        unquote(" ".join(str(field) for field in fields)),
    ).casefold()
    return all(term_matches(term, searchable) for term in query_terms)


def _image_relevance_score(
    result: dict, query_terms: list[str], requested_query: str
) -> int:
    title = unicodedata.normalize(
        "NFKC", str(result.get("title", ""))
    ).casefold()
    source = unicodedata.normalize(
        "NFKC", str(result.get("source", ""))
    ).casefold()
    source_url = unicodedata.normalize(
        "NFKC", str(result.get("url", ""))
    ).casefold()
    image_url = unicodedata.normalize(
        "NFKC", str(result.get("image", ""))
    ).casefold()

    score = 0
    for term in query_terms:
        if term_matches(term, title):
            score += 100 + min(len(term), 20)
            if title.strip().startswith(term):
                score += 12
        elif term_matches(term, source):
            score += 20
        elif term_matches(term, source_url):
            score += 8
        elif term_matches(term, image_url):
            score += 4

    requested_types = [
        image_type
        for image_type in IMAGE_INTENT_TERMS
        if image_type in requested_query
    ]
    for image_type in requested_types:
        if any(term in title for term in IMAGE_INTENT_TERMS[image_type]):
            score += 15
        elif image_type == "照片":
            score -= 15 if any(term in title for term in ("壁纸", "头像")) else 0

    score -= 80 * sum(term in title for term in LOW_RELEVANCE_TITLE_TERMS)
    if result.get("width") and result.get("height"):
        score += 2
    return score


def _is_http_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
        )
    except ValueError:
        return False


_SOURCE_ERROR_PREFIXES = (
    "无效 URL：",
    "无法读取该 URL：",
    "参数错误：",
    "配置错误：",
    "不支持的内容类型：",
    "图片链接不可用：",
    "网页读取失败：",
)


def _source_page_usable(result: str) -> bool:
    """判断 web-fetch 读取来源页的结果是否真的能打开且有正文。"""
    if result.startswith(_SOURCE_ERROR_PREFIXES):
        return False
    return "正文：（无可读文本）" not in result


class WebImageSearchTool(Tool):
    """搜索公开图片，返回图片直链和来源页面链接。"""

    name = "web-image-search"
    description = (
        "搜索公开图片。用户要照片、图片或表情包时使用；"
        "返回图片直链及来源页面，不要编造链接。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "图片搜索词。保留用户给出的具体名称，避免擅自改成泛化类别；"
                    "只有用户明确要求某种风格时才追加风格词。"
                ),
            }
        },
        "required": ["query"],
    }

    def is_error_result(self, result: str) -> bool:
        return result.startswith(
            ("图片搜索关键词为空。", "图片搜索配置错误：", "图片搜索失败：")
        )

    def execute(self, args: dict) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return "图片搜索关键词为空。"
        relevance_query = args.get("_relevance_query")
        if not isinstance(relevance_query, str) or not relevance_query.strip():
            relevance_query = query
        query_terms = _query_terms(relevance_query)
        if not query_terms:
            return "请提供具体的图片主体关键词。"

        try:
            timeout = int(os.getenv("SEARCH_TIMEOUT", "12"))
        except ValueError:
            return "图片搜索配置错误：SEARCH_TIMEOUT 必须是整数秒数。"
        if not 1 <= timeout <= 60:
            return "图片搜索配置错误：SEARCH_TIMEOUT 必须在 1 到 60 秒之间。"

        region = (
            "cn-zh"
            if any("\u4e00" <= char <= "\u9fff" for char in relevance_query)
            else "us-en"
        )

        keyword_query = " ".join(query_terms)
        normalized_query = _strip_leading_measure(query)
        search_queries = []
        for search_query in (keyword_query, normalized_query):
            if search_query and search_query.casefold() not in {
                existing.casefold() for existing in search_queries
            }:
                search_queries.append(search_query)

        results = []
        errors = []
        try:
            from ddgs import DDGS
        except ImportError as exc:
            return f"图片搜索失败：缺少 DDGS 依赖（{type(exc).__name__}）。"

        def search_images(search_query):
            with DDGS(timeout=timeout) as ddgs:
                return ddgs.images(
                    search_query,
                    max_results=MAX_IMAGE_RESULTS,
                    backend="all",
                    region=region,
                    safesearch="moderate",
                )

        with ThreadPoolExecutor(max_workers=len(search_queries)) as executor:
            futures = [
                (search_query, executor.submit(search_images, search_query))
                for search_query in search_queries
            ]
            for search_query, future in futures:
                try:
                    results.extend(future.result() or [])
                except Exception as exc:
                    errors.append(
                        f"{search_query}: {type(exc).__name__}"
                    )

        if not results and errors:
            fallback_urls = (
                "https://www.bing.com/images/search?"
                + urlencode({"q": normalized_query})
            )
            return (
                "图片搜索失败：所有搜索源均失败（"
                + "；".join(errors)
                + "）。可先打开备用图片搜索页：\n"
                + "[打开 Bing 图片搜索](<"
                + fallback_urls
                + ">)"
                + "\n以上是搜索页，不是已验证的图片直链。"
            )

        candidates_by_image = {}
        for result in results or []:
            if not _matches_query(result, query_terms):
                continue
            image_url = result.get("image", "")
            if not isinstance(image_url, str):
                continue
            image_url = image_url.strip()
            if not _is_http_url(image_url):
                continue
            existing = candidates_by_image.get(image_url)
            if existing is None or _image_relevance_score(
                result, query_terms, relevance_query
            ) > _image_relevance_score(existing, query_terms, relevance_query):
                candidates_by_image[image_url] = result

        candidates = list(candidates_by_image.values())
        candidates.sort(
            key=lambda result: _image_relevance_score(
                result, query_terms, relevance_query
            ),
            reverse=True,
        )
        candidates = candidates[:MAX_IMAGE_RESULTS]

        verification_status = {}
        source_status = {}
        invalid_images = set()
        source_urls: dict[str, str] = {}
        if candidates:
            from tools.web_fetch import WebFetchTool

            fetch_tool = WebFetchTool()
            for result in candidates:
                image_url = result["image"].strip()
                source_url = result.get("url", "")
                if (
                    isinstance(source_url, str)
                    and _is_http_url(source_url)
                    and source_url.strip() != image_url
                ):
                    source_urls[image_url] = source_url.strip()
            unique_sources = list(dict.fromkeys(source_urls.values()))

            fetch_started = time.monotonic()
            self.emit_event(
                "tool_call",
                {
                    "name": "web-fetch",
                    "args": {
                        "operation": "检查图片直链和来源页",
                        "url_count": len(candidates),
                        "source_count": len(unique_sources),
                    },
                },
            )
            max_workers = min(8, max(1, len(candidates) + len(unique_sources)))
            try:
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    image_checks = [
                        (
                            result,
                            executor.submit(
                                fetch_tool.execute,
                                {
                                    "url": result["image"].strip(),
                                    "check_only": True,
                                },
                            ),
                        )
                        for result in candidates
                    ]
                    source_checks = [
                        (
                            source_url,
                            executor.submit(
                                fetch_tool.execute,
                                {"url": source_url, "max_chars": 1000},
                            ),
                        )
                        for source_url in unique_sources
                    ]
                    for result, check in image_checks:
                        try:
                            verification = check.result()
                        except Exception:
                            continue
                        image_url = result["image"].strip()
                        if verification.startswith(
                            (
                                "不支持的内容类型：",
                                "图片链接不可用：",
                                "无法读取该 URL：",
                            )
                        ):
                            invalid_images.add(image_url)
                            continue
                        verification_status[image_url] = (
                            verification.startswith("图片链接可访问。")
                        )
                    for source_url, check in source_checks:
                        try:
                            source_status[source_url] = _source_page_usable(
                                check.result()
                            )
                        except Exception:
                            source_status[source_url] = False
            finally:
                self.emit_event(
                    "tool_result",
                    {
                        "name": "web-fetch",
                        "elapsed_ms": int(
                            (time.monotonic() - fetch_started) * 1000
                        ),
                    },
                )

        checked_candidates = []
        rejected_count = 0
        source_dropped = 0
        for result in candidates:
            image_url = result["image"].strip()
            if image_url in invalid_images:
                rejected_count += 1
                continue
            source_url = result.get("url", "")
            source_key = source_url.strip() if isinstance(source_url, str) else ""
            if (
                source_status.get(source_key) is False
                and not verification_status.get(image_url)
            ):
                # 图片直链和来源页都不可用，返回给用户只会得到坏链接
                rejected_count += 1
                source_dropped += 1
                continue
            checked_candidates.append(result)
        candidates = checked_candidates

        rows = []
        unavailable_sources = 0
        for result in candidates:
            image_url = result["image"].strip()
            title = result.get("title") or "(无标题)"
            row = f"- {title}\n  图片直链：[打开图片](<{image_url}>)"
            if verification_status.get(image_url):
                row += "\n  链接状态：已验证可访问"
            else:
                row += "\n  链接状态：自动验证未通过或受站点限制，请点击确认"
            source_url = result.get("url", "")
            if isinstance(source_url, str) and _is_http_url(source_url):
                source_key = source_url.strip()
                if source_status.get(source_key) is False:
                    unavailable_sources += 1
                    row += "\n  来源页面：自动读取失败（站点可能限制访问，已省略链接）"
                else:
                    row += f"\n  来源页面：[打开来源](<{source_key}>)"
            source = result.get("source")
            if source:
                row += f"\n  图片来源：{source}"
            width = result.get("width")
            height = result.get("height")
            if width and height:
                row += f"\n  尺寸：{width}×{height}"
            rows.append(row)

        if not rows:
            fallback_url = (
                "https://www.bing.com/images/search?"
                + urlencode({"q": normalized_query})
            )
            if not candidates:
                if rejected_count:
                    if invalid_images and not source_dropped:
                        output = (
                            f"找到 {len(invalid_images)} 个匹配结果，但自动检查确认"
                            "链接不是可用的公开图片，已过滤。"
                        )
                    else:
                        output = (
                            f"找到 {rejected_count} 个匹配结果，但自动检查确认"
                            "图片直链或来源页面不可用，已过滤。"
                        )
                else:
                    output = f"没有找到与“{' '.join(query_terms)}”匹配的图片结果。"
                output += (
                    f"\n[打开图片搜索页](<{fallback_url}>)"
                    "\n这是搜索页，不是已验证的图片直链。"
                )
        else:
            output = (
                "图片搜索结果（按主体词和图片类型相关度排序；提供搜索源返回的直链，"
                "来源页面可用于核对）：\n"
                + "\n\n".join(rows)
            )
            unverified_count = sum(
                not verification_status.get(result["image"].strip())
                for result in candidates
            )
            if unverified_count:
                output += (
                    f"\n\n{unverified_count} 个直链未通过自动访问检查；"
                    "部分图片站会限制自动检查，链接仍按搜索源原样提供。"
                )
            if unavailable_sources:
                output += (
                    f"\n\n{unavailable_sources} 个来源页面自动读取失败，"
                    "已省略不可用的来源链接。"
                )
        if errors:
            output += "\n\n部分图片搜索源失败：" + "；".join(errors)
        return output
