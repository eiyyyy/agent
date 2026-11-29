import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

from core.tool_base import Tool

MAX_RESULTS = 5
MAX_SNIPPET_CHARS = 1200


def _format_rows(items, title_key, url_key, body_key):
    rows = [
        f"- {i.get(title_key, '')}\n  {i.get(url_key, '')}\n  {i.get(body_key, '')}"
        for i in items
    ]
    return "\n\n".join(rows)


def _canonical_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return url.strip()
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, "")
    )


def _format_merged_rows(result_sets) -> str:
    merged = {}
    for source, items in result_sets:
        for rank, item in enumerate(items):
            url = (item.get("href") or item.get("url") or "").strip()
            if not url:
                continue
            key = _canonical_url(url)
            entry = merged.get(key)
            if entry is None:
                entry = {
                    "title": item.get("title", ""),
                    "url": url,
                    "snippets": [],
                    "sources": [],
                    "rank": rank,
                    "order": len(merged),
                }
                merged[key] = entry
            else:
                entry["rank"] = min(entry["rank"], rank)

            title = item.get("title", "")
            if len(title) > len(entry["title"]):
                entry["title"] = title
            if source not in entry["sources"]:
                entry["sources"].append(source)

            snippet = (item.get("body") or item.get("content") or "").strip()
            if snippet and snippet not in entry["snippets"]:
                entry["snippets"].append(snippet)

    ordered = sorted(
        merged.values(),
        key=lambda item: (-len(item["sources"]), item["rank"], item["order"]),
    )
    rows = []
    for item in ordered[:MAX_RESULTS]:
        snippet = " / ".join(item["snippets"])[:MAX_SNIPPET_CHARS]
        rows.append(
            f"- {item['title'] or '(无标题)'}\n"
            f"  {item['url']}\n"
            f"  来源：{'、'.join(item['sources'])}\n"
            f"  {snippet}"
        )
    return "\n\n".join(rows)


class WebSearchTool(Tool):
    """联网搜索工具：支持 DuckDuckGo 多引擎聚合及 Tavily 融合。"""

    name = "web-search"
    description = (
        "联网搜索公开网页，返回多搜索源合并、去重后的标题、链接和摘要。"
        "涉及实时信息、新闻、人物或网络梗解释时使用。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词"}
        },
        "required": ["query"],
    }

    def is_error_result(self, result: str) -> bool:
        return result.startswith(
            ("搜索关键词为空。", "搜索配置错误：", "搜索失败：")
        )

    def execute(self, args: dict) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return "搜索关键词为空。"

        backend = os.getenv("SEARCH_BACKEND", "multi").strip().lower()
        try:
            if backend == "ddg":
                return self._ddg(query.strip())
            if backend == "tavily":
                return self._tavily(query.strip())
            if backend == "multi":
                return self._multi(query.strip())
            return "搜索配置错误：SEARCH_BACKEND 仅支持 multi、ddg 或 tavily。"
        except Exception as exc:
            return (
                f"搜索失败：{type(exc).__name__}: {exc}。"
                "该搜索站可能不可达，请换关键词重试，或告知用户搜索不可用。"
            )

    @staticmethod
    def _timeout() -> int:
        timeout = int(os.getenv("SEARCH_TIMEOUT", "12"))
        if not 1 <= timeout <= 60:
            raise ValueError("SEARCH_TIMEOUT 必须在 1 到 60 秒之间。")
        return timeout

    def _ddg_rows(self, query: str, backend: str):
        from ddgs import DDGS

        with DDGS(timeout=self._timeout()) as ddgs:
            return ddgs.text(query, max_results=MAX_RESULTS, backend=backend)

    def _ddg(self, query: str) -> str:
        preferred = os.getenv("DDG_BACKEND", "").strip()
        candidates = [preferred] if preferred else [
            "duckduckgo",
            "bing",
            "yahoo",
            "brave",
            "mojeek",
        ]

        errors = []
        for name in candidates:
            try:
                rows = self._ddg_rows(query, name)
                if rows:
                    return _format_rows(rows, "title", "href", "body")
                errors.append(f"{name}: 无结果")
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")

        raise RuntimeError("所有搜索后端均失败（" + "；".join(errors) + "）")

    def _tavily_rows(self, query: str):
        from tavily import TavilyClient

        api_key = os.getenv("TAVILY_API_KEY", "").strip()
        if not api_key:
            raise ValueError("使用 Tavily 需要设置 TAVILY_API_KEY。")
        client = TavilyClient(api_key=api_key)
        data = client.search(
            query=query,
            max_results=MAX_RESULTS,
            timeout=self._timeout(),
        )
        return data.get("results", [])

    def _tavily(self, query: str) -> str:
        rows = self._tavily_rows(query)
        return _format_rows(rows, "title", "url", "content")

    def _multi(self, query: str) -> str:
        ddg_backend = os.getenv("DDG_BACKEND", "").strip() or "all"
        providers = [("DDGS 多引擎", lambda: self._ddg_rows(query, ddg_backend))]
        if os.getenv("TAVILY_API_KEY", "").strip():
            providers.append(("Tavily", lambda: self._tavily_rows(query)))

        results = []
        errors = []
        with ThreadPoolExecutor(max_workers=len(providers)) as executor:
            futures = [
                (name, executor.submit(search))
                for name, search in providers
            ]
            for name, future in futures:
                try:
                    rows = future.result()
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}")
                else:
                    results.append((name, rows or []))

        if not results and errors:
            raise RuntimeError("所有搜索后端均失败（" + "；".join(errors) + "）")

        output = _format_merged_rows(results)
        if not output:
            output = "没有找到搜索结果。"
        if errors:
            output += "\n\n部分搜索后端失败：" + "；".join(errors)
        return output
