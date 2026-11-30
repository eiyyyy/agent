import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

from core.tool_base import Tool

MAX_RESULTS = 8
MAX_SNIPPET_CHARS = 1200
CURRENT_DATA_TERMS = (
    "粉丝",
    "关注数",
    "订阅数",
    "订阅量",
    "当前价格",
    "现价",
    "股价",
    "汇率",
    "市值",
    "播放量",
    "观看人数",
    "在线人数",
    "票房",
    "当前排名",
    "最新排名",
)
HISTORICAL_TERMS = ("历史", "去年", "前年", "当年", "过去一年")


def requires_current_data(query: str) -> bool:
    lowered = query.casefold()
    years = [int(year) for year in re.findall(r"\b(?:19|20)\d{2}\b", query)]
    if any(year < datetime.now().year for year in years):
        return False
    if any(term in lowered for term in HISTORICAL_TERMS):
        return False
    if any(
        term in lowered
        for term in ("最近一个月", "近一个月", "本月", "近30天", "过去30天")
    ):
        return False
    return any(term in lowered for term in CURRENT_DATA_TERMS)


def _remove_unrequested_numbers(query: str, user_query: str) -> str:
    allowed_numbers = set(re.findall(r"\d+(?:[.,]\d+)*", user_query))

    def keep_number(match):
        return match.group(0) if match.group(0) in allowed_numbers else ""

    cleaned = re.sub(
        r"\d+(?:[.,]\d+)*(?:万|亿|%|元|美元)?",
        keep_number,
        query,
    )
    return " ".join(cleaned.split())


def _published_within_day(value: str) -> bool | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        published = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            published = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - published.astimezone(timezone.utc)
    return timedelta(0) <= age <= timedelta(days=1)


def _is_chinese_query(query: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in query)


def _search_options(
    query: str,
    topic: str,
    time_range: str | None,
    intent_query: str | None = None,
):
    if not isinstance(topic, str) or topic not in {"auto", "general", "news"}:
        raise ValueError("topic 仅支持 auto、general 或 news。")
    if time_range is not None and (
        not isinstance(time_range, str)
        or time_range not in {"day", "week", "month", "year"}
    ):
        raise ValueError("time_range 仅支持 day、week、month 或 year。")

    intent_query = intent_query or query
    current_data = requires_current_data(intent_query)
    if topic == "auto":
        recent_terms = (
            "热梗", "梗", "热搜", "流行语", "最近", "最新", "现在", "今天",
            "本周", "近期", "趋势", "meme", "viral", "latest", "today",
            "current", "trending", *CURRENT_DATA_TERMS,
        )
        topic = (
            "news"
            if current_data
            or any(term in query.casefold() for term in recent_terms)
            else "general"
        )
    if current_data:
        time_range = "day"
    elif topic == "news" and time_range is None:
        time_range = "week"
    return topic, time_range


def _current_data_notice(current_data: bool) -> str:
    if not current_data:
        return ""
    return (
        "\n\n动态数据提示：本次限定最近 24 小时；请优先核对官方来源和发布时间。"
        "未标注日期的结果不能单独作为当前准确数值。"
    )


def _format_rows(items, title_key, url_key, body_key, current_data=False):
    rows = []
    stale_count = 0
    for item in items[:MAX_RESULTS]:
        published = item.get("published_date", "")
        if current_data and published and _published_within_day(published) is False:
            stale_count += 1
            continue
        row = (
            f"- {item.get(title_key, '') or '(无标题)'}\n"
            f"  {item.get(url_key, '')}\n"
        )
        if published:
            row += f"  发布：{published}\n"
        elif current_data:
            row += "  发布时间：搜索源未提供\n"
        row += f"  {item.get(body_key, '')}"
        rows.append(row)
    output = "\n\n".join(rows)
    if stale_count:
        if not rows:
            output = "没有找到最近 24 小时内发布的结果。"
        output += f"\n\n已排除 {stale_count} 条超过 24 小时的结果。"
    return output


def _canonical_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return url.strip()
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, "")
    )


def _format_merged_rows(result_sets, current_data=False) -> str:
    merged = {}
    stale_count = 0
    for source, items in result_sets:
        for rank, item in enumerate(items):
            published = item.get("published_date", "")
            if current_data and published and _published_within_day(published) is False:
                stale_count += 1
                continue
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
                    "score": 0.0,
                    "order": len(merged),
                    "published": item.get("published_date", ""),
                }
                merged[key] = entry
            entry["score"] += 1 / (60 + rank + 1)
            if not entry["published"]:
                entry["published"] = item.get("published_date", "")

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
        key=lambda item: (-item["score"], item["order"]),
    )
    rows = []
    for item in ordered[:MAX_RESULTS]:
        snippet = " / ".join(item["snippets"])[:MAX_SNIPPET_CHARS]
        published = (
            f"  发布：{item['published']}\n" if item["published"] else ""
        )
        if current_data and not item["published"]:
            published = "  发布时间：搜索源未提供\n"
        rows.append(
            f"- {item['title'] or '(无标题)'}\n"
            f"  {item['url']}\n"
            f"{published}"
            f"  来源：{'、'.join(item['sources'])}\n"
            f"  {snippet}"
        )
    output = "\n\n".join(rows)
    if stale_count:
        if not rows:
            output = "没有找到最近 24 小时内发布的结果。"
        output += f"\n\n已排除 {stale_count} 条超过 24 小时的结果。"
    return output


class WebSearchTool(Tool):
    """联网搜索工具：支持 DuckDuckGo 多引擎聚合及 Tavily 融合。"""

    name = "web-search"
    description = (
        "联网搜索公开网页，返回多搜索源合并、去重后的标题、链接和摘要。"
        "涉及实时信息、新闻或网络热梗时使用；这类查询选择 topic=news，"
        "并优先搜索具体梗词及其来源、含义。粉丝数、价格、排名等动态数据默认限定最近 24 小时，"
        "优先官方来源；没有足够新的证据时明确说明无法确认。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "具体搜索词；热梗请包含梗词及来源或含义",
            },
            "topic": {
                "type": "string",
                "enum": ["auto", "general", "news"],
                "description": "搜索主题；近期新闻或网络热梗使用 news",
            },
            "time_range": {
                "type": "string",
                "enum": ["day", "week", "month", "year"],
                "description": "结果时间范围；动态数值默认 day，热梗可用 day 或 week",
            },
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

        try:
            freshness_query = args.get("_freshness_query")
            if not isinstance(freshness_query, str) or not freshness_query.strip():
                freshness_query = query.strip()
            topic, time_range = _search_options(
                query.strip(),
                args.get("topic", "auto"),
                args.get("time_range"),
                freshness_query,
            )
        except ValueError as exc:
            return f"搜索配置错误：{exc}"
        current_data = requires_current_data(freshness_query)
        search_query = query.strip()
        if current_data:
            search_query = _remove_unrequested_numbers(
                search_query, freshness_query
            )
            if not search_query:
                search_query = freshness_query

        backend = os.getenv("SEARCH_BACKEND", "multi").strip().lower()
        try:
            if backend == "ddg":
                return self._ddg(search_query, time_range, current_data)
            if backend == "tavily":
                return self._tavily(
                    search_query, topic, time_range, current_data
                )
            if backend == "multi":
                return self._multi(
                    search_query, topic, time_range, current_data
                )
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

    def _ddg_rows(self, query: str, backend: str, time_range: str | None = None):
        from ddgs import DDGS

        timelimit = {
            "day": "d",
            "week": "w",
            "month": "m",
            "year": "y",
        }.get(time_range)
        with DDGS(timeout=self._timeout()) as ddgs:
            options = {
                "max_results": MAX_RESULTS,
                "backend": backend,
                "region": "cn-zh" if _is_chinese_query(query) else "us-en",
            }
            if timelimit:
                options["timelimit"] = timelimit
            return ddgs.text(query, **options)

    def _ddg(
        self,
        query: str,
        time_range: str | None = None,
        current_data: bool = False,
    ) -> str:
        preferred = os.getenv("DDG_BACKEND", "").strip()
        candidates = [preferred] if preferred else [
            "duckduckgo",
            "bing",
            "yahoo",
            "brave",
            "mojeek",
        ]

        errors = []
        stale_count = 0
        for name in candidates:
            try:
                rows = self._ddg_rows(query, name, time_range)
                if rows:
                    usable_rows = rows
                    if current_data:
                        usable_rows = [
                            item
                            for item in rows
                            if not item.get("published_date")
                            or _published_within_day(item["published_date"]) is not False
                        ]
                        stale_count += len(rows) - len(usable_rows)
                    if not usable_rows:
                        errors.append(f"{name}: 结果均早于 24 小时")
                        continue
                    output = _format_rows(
                        usable_rows,
                        "title",
                        "href",
                        "body",
                        current_data=current_data,
                    )
                    if stale_count:
                        output += (
                            f"\n\n已排除 {stale_count} 条超过 24 小时的结果。"
                        )
                    return output + _current_data_notice(current_data)
                errors.append(f"{name}: 无结果")
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")

        if stale_count:
            return (
                "没有找到最近 24 小时内发布的结果。"
                f"\n已排除 {stale_count} 条超过 24 小时的结果。"
                + _current_data_notice(current_data)
            )
        raise RuntimeError("所有搜索后端均失败（" + "；".join(errors) + "）")

    def _tavily_rows(
        self, query: str, topic: str = "general", time_range: str | None = None
    ):
        from tavily import TavilyClient

        api_key = os.getenv("TAVILY_API_KEY", "").strip()
        if not api_key:
            raise ValueError("使用 Tavily 需要设置 TAVILY_API_KEY。")
        client = TavilyClient(api_key=api_key)
        options = {
            "query": query,
            "max_results": MAX_RESULTS,
            "search_depth": "advanced" if topic == "news" else "basic",
            "topic": topic,
            "time_range": time_range,
            "timeout": self._timeout(),
        }
        if _is_chinese_query(query):
            options.update(country="China", language="zh")
        data = client.search(
            **options,
        )
        return data.get("results", [])

    def _tavily(
        self,
        query: str,
        topic: str = "general",
        time_range: str | None = None,
        current_data: bool = False,
    ) -> str:
        rows = self._tavily_rows(query, topic, time_range)
        output = _format_rows(
            rows, "title", "url", "content", current_data=current_data
        )
        return f"搜索范围：{topic}" + (
            f" / 最近{time_range}" if time_range else ""
        ) + (
            f"\n{output}" if output else "\n没有找到搜索结果。"
        ) + _current_data_notice(current_data)

    def _multi(
        self,
        query: str,
        topic: str = "general",
        time_range: str | None = None,
        current_data: bool = False,
    ) -> str:
        ddg_backend = os.getenv("DDG_BACKEND", "").strip() or "all"
        providers = [
            (
                "DDGS 多引擎",
                lambda: self._ddg_rows(query, ddg_backend, time_range),
            )
        ]
        if os.getenv("TAVILY_API_KEY", "").strip():
            providers.append(
                (
                    "Tavily",
                    lambda: self._tavily_rows(query, topic, time_range),
                )
            )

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

        output = f"搜索范围：{topic}" + (
            f" / 最近{time_range}" if time_range else ""
        )
        output += "\n" + (
            _format_merged_rows(results, current_data=current_data)
            or "没有找到搜索结果。"
        )
        if errors:
            output += "\n\n部分搜索后端失败：" + "；".join(errors)
        return output + _current_data_notice(current_data)
