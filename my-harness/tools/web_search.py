import os

from core.tool_base import Tool


def _format_rows(items, title_key, url_key, body_key):
    rows = [
        f"- {i.get(title_key, '')}\n  {i.get(url_key, '')}\n  {i.get(body_key, '')}"
        for i in items
    ]
    return "\n\n".join(rows)


class WebSearchTool(Tool):
    """联网搜索工具插件：默认 DuckDuckGo（免 Key），可切 Tavily。

    国内服务器访问海外搜索站常超时，因此 DuckDuckGo 侧会按 DDG_BACKEND
    逐个尝试；全部失败时把错误作为工具结果返回，由模型自行决定
    换关键词重试或如实说明，而不是中断整轮对话。
    """

    name = "web-search"
    description = (
        "联网搜索公开网页，返回标题、链接和摘要。"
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
        return result.startswith(("搜索关键词为空。", "搜索失败："))

    def execute(self, args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "搜索关键词为空。"

        backend = os.getenv("SEARCH_BACKEND", "ddg").lower()
        try:
            if backend == "tavily":
                return self._tavily(query)
            return self._ddg(query)
        except Exception as exc:
            return (
                f"搜索失败：{type(exc).__name__}: {exc}。"
                "该搜索站可能不可达，请换关键词重试，或告知用户搜索不可用。"
            )

    def _ddg(self, query: str) -> str:
        # 新版包名 ddgs；若装的是旧版 duckduckgo-search，改回此 import
        from ddgs import DDGS

        timeout = int(os.getenv("SEARCH_TIMEOUT", "12"))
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
                with DDGS(timeout=timeout) as ddgs:
                    rows = ddgs.text(query, max_results=5, backend=name)
                if rows:
                    return _format_rows(rows, "title", "href", "body")
                errors.append(f"{name}: 无结果")
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")

        raise RuntimeError("所有搜索后端均失败（" + "；".join(errors) + "）")

    def _tavily(self, query: str) -> str:
        from tavily import TavilyClient

        client = TavilyClient(api_key=os.getenv("TAVILY_API_KEY", ""))
        data = client.search(query=query, max_results=5)
        return _format_rows(data.get("results", []), "title", "url", "content")
