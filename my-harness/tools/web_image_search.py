import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlencode, urlsplit

from core.tool_base import Tool

MAX_IMAGE_RESULTS = 8
QUERY_STOPWORDS = (
    "请帮我找一下",
    "请帮我找",
    "帮我找一下",
    "帮我找",
    "搜索一下",
    "搜一下",
    "给我一张",
    "给我一个",
    "给我",
    "请给",
    "找一下",
    "帮我",
    "图片链接",
    "照片链接",
    "表情包",
    "表情",
    "梗图",
    "图片",
    "照片",
    "壁纸",
    "头像",
    "原图",
    "高清",
    "一张",
    "一只",
    "的",
)


def _query_terms(query: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", unquote(query)).casefold()
    for stopword in QUERY_STOPWORDS:
        normalized = normalized.replace(stopword, " ")
    normalized = re.sub(
        r"\b(?:please|find|search|show|give|me|a|an|the|photo|photos|image|"
        r"images|picture|pictures|meme|memes|wallpaper|wallpapers|sticker|"
        r"stickers|高清|jpg|jpeg|png)\b",
        " ",
        normalized,
    )
    return re.findall(r"[a-z0-9]+|[\u3040-\u30ff\u3400-\u9fff]+", normalized)


def _matches_query(result: dict, query_terms: list[str]) -> bool:
    if not query_terms:
        return False
    fields = (
        result.get("title", ""),
        result.get("source", ""),
        result.get("url", ""),
    )
    searchable = unicodedata.normalize(
        "NFKC",
        unquote(" ".join(str(field) for field in fields)),
    ).casefold()
    return all(term in searchable for term in query_terms)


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
            if any("\u4e00" <= char <= "\u9fff" for char in query)
            else "us-en"
        )

        def search(backend):
            from ddgs import DDGS

            with DDGS(timeout=timeout) as ddgs:
                return ddgs.images(
                    query.strip(),
                    max_results=MAX_IMAGE_RESULTS,
                    backend=backend,
                    region=region,
                    safesearch="moderate",
                )

        provider_rows = []
        errors = []
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                (backend, executor.submit(search, backend))
                for backend in ("duckduckgo", "bing")
            ]
            for backend, future in futures:
                try:
                    provider_rows.append((backend, future.result() or []))
                except Exception as exc:
                    errors.append(f"{backend}: {type(exc).__name__}")

        if not provider_rows and errors:
            fallback_urls = (
                "https://www.bing.com/images/search?"
                + urlencode({"q": query.strip()})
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

        results = []
        for rank in range(max((len(rows) for _, rows in provider_rows), default=0)):
            for _, rows in provider_rows:
                if rank < len(rows):
                    results.append(rows[rank])

        candidates = []
        seen_images = set()
        for result in results or []:
            if not _matches_query(result, query_terms):
                continue
            image_url = result.get("image", "")
            if not isinstance(image_url, str):
                continue
            image_url = image_url.strip()
            if not _is_http_url(image_url) or image_url in seen_images:
                continue
            seen_images.add(image_url)
            candidates.append(result)
            if len(candidates) == MAX_IMAGE_RESULTS:
                break

        verified = []
        if candidates:
            from tools.web_fetch import WebFetchTool

            fetch_tool = WebFetchTool()
            with ThreadPoolExecutor(max_workers=len(candidates)) as executor:
                checks = [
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
                for result, check in checks:
                    try:
                        verification = check.result()
                    except Exception:
                        continue
                    if verification.startswith("图片链接可访问。"):
                        verified.append(result)

        rows = []
        for result in verified:
            image_url = result["image"].strip()
            title = result.get("title") or "(无标题)"
            row = f"- {title}\n  图片直链：[打开图片](<{image_url}>)"
            source_url = result.get("url", "")
            if isinstance(source_url, str) and _is_http_url(source_url):
                row += f"\n  来源页面：[打开来源](<{source_url}>)"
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
                + urlencode({"q": query.strip()})
            )
            if candidates:
                output = (
                    f"找到 {len(candidates)} 个匹配结果，但图片链接无法访问或不是图片，"
                    "已过滤。"
                )
            else:
                output = f"没有找到与“{' '.join(query_terms)}”匹配的图片结果。"
            output += (
                f"\n[打开图片搜索页](<{fallback_url}>)"
                "\n这是搜索页，不是已验证的图片直链。"
            )
        else:
            output = (
                "图片搜索结果（图片链接已检查可访问，来源页面可用于核对）：\n"
                + "\n\n".join(rows)
            )
            filtered_count = len(candidates) - len(verified)
            if filtered_count:
                output += f"\n\n已过滤 {filtered_count} 个无法访问或非图片链接。"
        if errors:
            output += "\n\n部分图片搜索源失败：" + "；".join(errors)
        return output
