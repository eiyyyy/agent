import base64
import binascii
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape as _html_unescape
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

from core.tool_base import Tool
from tools.query_terms import split_query_terms, term_matches, term_weight

MAX_RESULTS = 8
MAX_SNIPPET_CHARS = 1200


def configure(max_results: int | None = None, max_snippet_chars: int | None = None) -> None:
    """由入口按运行模式调整结果数量/摘要长度，避免写死在模块常量里。"""
    global MAX_RESULTS, MAX_SNIPPET_CHARS
    if max_results is not None:
        try:
            MAX_RESULTS = max(1, min(30, int(max_results)))
        except (TypeError, ValueError):
            pass
    if max_snippet_chars is not None:
        try:
            MAX_SNIPPET_CHARS = max(100, min(5000, int(max_snippet_chars)))
        except (TypeError, ValueError):
            pass


def _load_keywords() -> dict:
    path = Path(__file__).resolve().parent.parent / "keywords.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def _keyword_tuple(value) -> tuple:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, (str, int, float)))


_KEYWORDS = _load_keywords()
CURRENT_DATA_TERMS = _keyword_tuple(_KEYWORDS.get("current_data_terms", ()))
HISTORICAL_TERMS = _keyword_tuple(_KEYWORDS.get("historical_terms", ()))
MEME_SEARCH_TERMS = _keyword_tuple(_KEYWORDS.get("meme_search_terms", ()))
MEME_ASSOCIATIONS = {
    str(term): tuple(group for group in groups if isinstance(group, (list, tuple)))
    for term, groups in (_KEYWORDS.get("meme_associations") or {}).items()
    if isinstance(groups, (list, tuple))
}


def _expand_search_queries(query: str, intent_query: str) -> list[tuple[str, str]]:
    variants = [(query.strip(), "原始关键词")]
    terms = split_query_terms(query)
    keyword_query = " ".join(terms)
    if len(terms) > 1 and keyword_query.casefold() != query.strip().casefold():
        variants.append((keyword_query, "拆分关键词"))

    combined = f"{intent_query} {query}".casefold()
    associations = []
    for term, related_terms in MEME_ASSOCIATIONS.items():
        if term.casefold() in combined:
            associations.extend(related_terms)

    for related_terms in associations:
        expanded = " ".join((query.strip(), *related_terms))
        if expanded != query.strip():
            variants.append((expanded, "相关网络语境：" + " ".join(related_terms)))
        if len(variants) == 4:
            break
    return variants


def requires_current_data(query: str) -> bool:
    lowered = query.casefold()
    # 题面已经点明具体“年+月”时，是在问某个历史时间点的事实（如 2026年9月榜单），
    # 不能被“粉丝/播放量”等词误判成“最近24小时动态数据”。
    if re.search(r"(?<!\d)(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月", query):
        return False
    years = [
        int(year)
        for year in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", query)
    ]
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


def requires_meme_search(query: str) -> bool:
    lowered = query.casefold()
    return any(term.casefold() in lowered for term in MEME_ASSOCIATIONS) or any(
        term in lowered for term in MEME_SEARCH_TERMS
    ) or re.search(r"梗(?!概)", lowered) is not None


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


def _publication_age(value: str) -> timedelta | None:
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
    return datetime.now(timezone.utc) - published.astimezone(timezone.utc)


def _published_within_day(value: str) -> bool | None:
    age = _publication_age(value)
    return None if age is None else timedelta(0) <= age <= timedelta(days=1)


def _published_within_range(value: str, time_range: str) -> bool | None:
    max_days = {"day": 1, "week": 7, "month": 30, "year": 365}[time_range]
    age = _publication_age(value)
    return None if age is None else timedelta(0) <= age <= timedelta(days=max_days)


def _is_chinese_query(query: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in query)



def _focus_variants(query: str) -> list[tuple[str, str]]:
    """中文多词查询在 Bing 抓取端常被退化成“按首字”检索（如“人物名 问题词”
    只返回“赵姓”词典页）。这里做通用的查询分解：把核心实体/精确短语单独
    作为一路检索，与原查询并行后按相关性合并。不针对任何具体实体写死。
    实体取原始空白分词的首个中文词，避免 jieba 把专名拆成单字。"""
    variants: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(text: str, label: str) -> None:
        text = text.strip()
        if text and text not in seen:
            variants.append((text, label))
            seen.add(text)

    if not _is_chinese_query(query):
        return variants
    for m in re.findall(r'["“]([^"”]{2,40})["”]', query):
        add(m, "精确短语")
    # 首个空白分隔的中文词（中文问句主体通常前置），保留完整专名
    for token in query.split():
        cjk = re.findall(r"[\u3400-\u9fff]{2,}", token)
        if cjk:
            add(cjk[0], "核心实体")
            break
    return variants[:2]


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
    combined_query = f"{query} {intent_query}".casefold()
    current_data = requires_current_data(intent_query)
    years = [
        int(year)
        for year in re.findall(
            r"(?<!\d)(?:19|20)\d{2}(?!\d)", combined_query
        )
    ]
    historical = any(year < datetime.now().year for year in years) or any(
        term in combined_query for term in HISTORICAL_TERMS
    )
    requested_range = None
    for selected_range, phrases in (
        ("day", ("今天", "今日", "昨天", "近24小时", "最近24小时")),
        ("week", ("本周", "这周", "最近一周", "近一周", "最近7天", "近7天")),
        (
            "month",
            ("本月", "最近一个月", "近一个月", "近30天", "过去30天"),
        ),
        ("year", ("今年", "本年度", "近一年", "最近一年")),
    ):
        if any(phrase in combined_query for phrase in phrases):
            requested_range = selected_range
            break
    if years and max(years) == datetime.now().year:
        requested_range = "year"
    if topic == "auto":
        recent_terms = (
            "热梗", "梗", "热搜", "流行语", "网络用语", "网络梗", "最近",
            "最新", "现在", "今天", "本周", "近期", "趋势", "meme",
            "slang", "viral", "latest", "today",
            "current", "trending", *CURRENT_DATA_TERMS,
        )
        topic = (
            "news"
            if current_data
            or (
                not historical
                and (
                    requires_meme_search(combined_query)
                    or any(term in combined_query for term in recent_terms)
                )
            )
            else "general"
        )
    if current_data:
        time_range = "day"
    else:
        # 题面点名前一年/更早年份的具体月份时，不能沿用默认“最近一周/最近一天”，
        # 否则目标历史帖会被时间过滤全部排除；宽化到 year 或取消时间限制。
        explicit_ym = re.search(
            r"(?<!\d)((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月", combined_query
        )
        if explicit_ym:
            try:
                ey = int(explicit_ym.group(1))
                now = datetime.now()
                # 同年月份放宽到 year；往年月份不能套 365 天窗口，直接不限时间
                time_range = "year" if ey == now.year else None
            except (TypeError, ValueError):
                pass
        if not explicit_ym and topic == "news" and time_range is None:
            time_range = requested_range or "week"
    return topic, time_range


def _current_data_notice(current_data: bool) -> str:
    if not current_data:
        return ""
    return (
        "\n\n动态数据提示：本次限定最近 24 小时；请优先核对官方来源和发布时间。"
        "未标注日期的结果不能单独作为当前准确数值。"
    )


def _format_rows(
    items,
    title_key,
    url_key,
    body_key,
    current_data=False,
    time_range=None,
):
    rows = []
    stale_count = 0
    for item in items:
        published = item.get("published_date", "")
        outside_range = (
            published
            and time_range
            and _published_within_range(published, time_range) is False
        )
        outside_current_data = (
            published and current_data and _published_within_day(published) is False
        )
        if outside_current_data or outside_range:
            stale_count += 1
            continue
        if len(rows) == MAX_RESULTS:
            break
        row = (
            f"- {item.get(title_key, '') or '(无标题)'}\n"
            f"  {item.get(url_key, '')}\n"
        )
        if published:
            row += f"  发布：{published}\n"
        elif current_data or time_range:
            row += "  发布时间：搜索源未提供\n"
        row += f"  {item.get(body_key, '')}"
        rows.append(row)
    output = "\n\n".join(rows)
    if stale_count:
        if not rows:
            output = _no_recent_results_message(time_range, current_data)
        output += (
            f"\n\n已排除 {stale_count} 条超出"
            f"{_time_range_label(time_range, current_data)}的结果。"
        )
    return output


def _time_range_label(time_range: str | None, current_data: bool) -> str:
    if current_data:
        return "24 小时"
    return {
        "day": "1 天",
        "week": "7 天",
        "month": "30 天",
        "year": "365 天",
    }.get(time_range, "所选时间范围")


def _no_recent_results_message(
    time_range: str | None, current_data: bool
) -> str:
    if current_data:
        return "没有找到最近 24 小时内发布的结果。"
    if time_range:
        return (
            "没有找到最近"
            f"{_time_range_label(time_range, current_data)}内发布的结果。"
        )
    return "没有找到搜索结果。"


def _canonical_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return url.strip()
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, "")
    )


def _strip_html(value: str) -> str:
    """把搜索结果里的 HTML 片段压成纯文本。"""
    text = re.sub(r"<[^>]+>", " ", value or "")
    return " ".join(_html_unescape(text).split())


BING_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)


_DICTIONARY_HOSTS = tuple(_KEYWORDS.get("dictionary_hosts", ()))

_LEXICON_MARKERS = (
    "拼音", "部首", "笔画", "组词", "读音", "怎么读", "释义", "汉语文字",
    "汉字", "英语单词", "词性", "过去式", "过去分词", "第三人称",
    "Definition", "Meaning", "翻译", "词典", "字典", "康熙字典", "说文",
)


def _looks_like_lexicon(title: str, snippet: str) -> bool:
    """识别字典/词典/单字词条页，按通用信号判断，不针对具体某个字。"""
    text = f"{title} {snippet}".casefold()
    markers = sum(1 for m in _LEXICON_MARKERS if m.casefold() in text)
    core = re.sub(r"[_\s（）()【】\-]+", "", title)
    single_char = bool(re.fullmatch(r"[一-鿿]", core))
    # “X（汉语汉字）/X（姓氏）_百度百科”这类单字词条：标题以单个汉字开头且
    # 紧跟着左括号。
    single_lemma = bool(re.match(r"^[一-鿿][（(]", title.strip()))
    return markers >= 2 or (single_char and markers >= 1) or single_lemma



def _is_dictionary_url(href: str) -> bool:
    lowered = href.lower()
    return any(marker in lowered for marker in _DICTIONARY_HOSTS)


def _decode_bing_href(href: str) -> str:
    """Bing 有时把结果包在 /ck/a?...&u=a1<base64url> 里，这里还原真实地址。"""
    href = _html_unescape(href.strip())
    try:
        parsed = urlsplit(href)
    except ValueError:
        return href
    if parsed.netloc.lower().endswith("bing.com") and parsed.path.startswith("/ck/"):
        target = urllib.parse.parse_qs(parsed.query).get("u", [""])[0]
        if target:
            if target.startswith("a1"):
                target = target[2:]
            target = target.replace("-", "+").replace("_", "/")
            target += "=" * ((4 - len(target) % 4) % 4)
            try:
                decoded = base64.urlsafe_b64decode(target).decode(
                    "utf-8", "replace"
                )
            except (ValueError, binascii.Error):
                decoded = ""
            if decoded.startswith(("http://", "https://")):
                return decoded
    return href


def _format_merged_rows(
    result_sets,
    current_data=False,
    query_terms: list[str] | None = None,
    time_range: str | None = None,
) -> str:
    query_terms = query_terms or []
    merged = {}
    stale_count = 0
    for source, items in result_sets:
        for rank, item in enumerate(items):
            published = item.get("published_date", "")
            outside_range = (
                published
                and time_range
                and _published_within_range(published, time_range) is False
            )
            outside_current_data = (
                published
                and current_data
                and _published_within_day(published) is False
            )
            if outside_current_data or outside_range:
                stale_count += 1
                continue
            url = (item.get("href") or item.get("url") or "").strip()
            if not url:
                continue
            title = item.get("title", "")
            snippet = (item.get("body") or item.get("content") or "").strip()
            if _looks_like_lexicon(title, snippet):
                continue
            key = _canonical_url(url)
            entry = merged.get(key)
            if entry is None:
                entry = {
                    "title": title,
                    "url": url,
                    "snippets": [],
                    "sources": [],
                    "score": 0.0,
                    "order": len(merged),
                    "published": item.get("published_date", ""),
                }
                merged[key] = entry
            entry["score"] += 1 / (60 + rank + 1)
            age = _publication_age(published) if published else None
            if age is not None:
                if age.total_seconds() < entry.get("age_seconds", float("inf")):
                    entry["age_seconds"] = age.total_seconds()
                    entry["published"] = published
            elif not entry["published"]:
                entry["published"] = published

            searchable = f"{title} {snippet}"
            entry["relevance"] = max(
                entry.get("relevance", 0),
                sum(
                    term_weight(term) * term_matches(term, searchable)
                    for term in query_terms
                ),
            )
            if len(title) > len(entry["title"]):
                entry["title"] = title
            if source not in entry["sources"]:
                entry["sources"].append(source)

            if snippet and snippet not in entry["snippets"]:
                entry["snippets"].append(snippet)

    # 多源印证：同一个链接被多个检索路/多个搜索源同时命中，说明它在多个
    # 查询视角下都排名靠前，可信度高于只出现一次的条目。
    for item in merged.values():
        agreement = min(len(item.get("sources", [])), 4) - 1
        item["final_relevance"] = item.get("relevance", 0) + 1.5 * max(0, agreement)
    ordered = sorted(
        merged.values(),
        key=lambda item: (
            -item.get("final_relevance", 0),
            item.get("age_seconds", float("inf")) if time_range else 0,
            -item["score"],
            item["order"],
        ),
    )
    # 来源多样性：每个搜索源至少保留一条代表结果，避免主源把第二公开源
    # 的独有结果整页挤掉；余下名额仍按综合得分排序。
    provider_names = list(dict.fromkeys(name for name, _ in result_sets))
    normal = list(range(min(MAX_RESULTS, len(ordered))))
    extras: list[int] = []
    for name in provider_names:
        if any(
            name in ordered[i].get("sources", []) for i in normal + extras
        ):
            continue
        for idx, item in enumerate(ordered):
            if (
                idx not in normal
                and idx not in extras
                and name in item.get("sources", [])
            ):
                extras.append(idx)
                break
    if extras:
        # 补充源放在列表末尾：保证可见，但不压过主源的高相关结果
        normal = normal[: MAX_RESULTS - len(extras)] + extras
    chosen = sorted(set(normal))
    rows = []
    for item in (ordered[i] for i in chosen):
        snippet = " / ".join(item["snippets"])[:MAX_SNIPPET_CHARS]
        published = (
            f"  发布：{item['published']}\n" if item["published"] else ""
        )
        if (current_data or time_range) and not item["published"]:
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
            output = _no_recent_results_message(time_range, current_data)
        output += (
            f"\n\n已排除 {stale_count} 条超出"
            f"{_time_range_label(time_range, current_data)}的结果。"
        )
    return output


class WebSearchTool(Tool):
    """联网搜索工具：支持 DuckDuckGo 多引擎聚合及 Tavily 融合。"""

    name = "web-search"
    description = (
        "联网搜索公开网页，返回多搜索源合并、去重后的标题、链接和摘要。"
        "涉及实时信息、新闻、网络用语或网络热梗时使用；这类查询选择 topic=news，"
        "默认搜索最近一周并排除已标记为过期的结果，优先搜索具体原词、来源和含义。"
        "粉丝数、价格、排名等动态数据默认限定最近 24 小时，"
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
            intent_query = args.get("_intent_query")
            if not isinstance(intent_query, str) or not intent_query.strip():
                intent_query = query.strip()
            freshness_query = args.get("_freshness_query")
            if not isinstance(freshness_query, str) or not freshness_query.strip():
                freshness_query = intent_query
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
        query_variants = _expand_search_queries(search_query, intent_query)
        if os.getenv("PURRFORGE_BENCHMARK") == "1":
            query_variants = query_variants[:2]

        backend = os.getenv("SEARCH_BACKEND", "multi").strip().lower()
        try:
            if backend == "ddg":
                return self._ddg(
                    search_query,
                    time_range,
                    current_data,
                    topic=topic,
                    query_variants=query_variants,
                )
            if backend == "tavily":
                return self._tavily(
                    search_query,
                    topic,
                    time_range,
                    current_data,
                    query_variants=query_variants,
                )
            if backend == "bing":
                return self._bing(
                    search_query, topic, time_range, current_data
                )
            if backend == "bench":
                return self._bench(
                    search_query,
                    topic,
                    time_range,
                    current_data,
                    query_variants=query_variants,
                )
            if backend == "multi":
                if len(query_variants) > 1:
                    return self._multi(
                        search_query,
                        topic,
                        time_range,
                        current_data,
                        query_variants=query_variants,
                    )
                return self._multi(
                    search_query, topic, time_range, current_data
                )
            return (
                "搜索配置错误：SEARCH_BACKEND 仅支持 multi、ddg、tavily、"
                "bing 或 bench。"
            )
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

    def _ddg_rows(
        self,
        query: str,
        backend: str,
        time_range: str | None = None,
        topic: str = "general",
    ):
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
            search = ddgs.news if topic == "news" else ddgs.text
            rows = search(query, **options)
        if topic == "news":
            normalized_rows = []
            for item in rows:
                row = dict(item)
                row.setdefault("href", row.get("url", ""))
                row.setdefault("published_date", row.get("date", ""))
                row.setdefault("body", row.get("content", ""))
                normalized_rows.append(row)
            return normalized_rows
        return rows

    def _ddg(
        self,
        query: str,
        time_range: str | None = None,
        current_data: bool = False,
        topic: str = "general",
        query_variants: list[tuple[str, str]] | None = None,
    ) -> str:
        if query_variants and len(query_variants) > 1:
            results = []
            errors = []
            with ThreadPoolExecutor(max_workers=len(query_variants)) as executor:
                futures = [
                    (
                        label,
                        executor.submit(
                            self._ddg_rows_with_fallback,
                            variant_query,
                            time_range,
                            current_data,
                            topic,
                        ),
                    )
                    for variant_query, label in query_variants
                ]
                for label, future in futures:
                    try:
                        backend_name, rows, backend_errors = future.result()
                        results.append((f"DDGS {backend_name}（{label}）", rows))
                        errors.extend(
                            f"{label} / {error}" for error in backend_errors
                        )
                    except Exception as exc:
                        results.append(
                            (f"DDGS（{label}）", [])
                        )
                        errors.append(
                            f"{label}: {type(exc).__name__}: {exc}"
                        )
            if not any(rows for _, rows in results) and errors:
                raise RuntimeError("所有关键词搜索均失败（" + "；".join(errors) + "）")
            output = _format_merged_rows(
                results,
                current_data=current_data,
                query_terms=split_query_terms(query_variants[0][0]),
                time_range=time_range,
            )
            if not output:
                output = (
                    "没有找到最近 24 小时内发布的结果。"
                    if current_data
                    else "没有找到搜索结果。"
                )
            if errors:
                output += "\n\n部分搜索查询失败：" + "；".join(errors)
            return output + _current_data_notice(current_data)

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
                rows = self._ddg_rows(query, name, time_range, topic)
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
                        time_range=time_range,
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

    def _ddg_rows_with_fallback(
        self,
        query: str,
        time_range: str | None,
        current_data: bool,
        topic: str,
    ) -> tuple[str, list, list[str]]:
        preferred = os.getenv("DDG_BACKEND", "").strip()
        candidates = [preferred] if preferred else [
            "duckduckgo",
            "bing",
            "yahoo",
            "brave",
            "mojeek",
        ]
        errors = []
        stale_rows = []
        for backend_name in candidates:
            try:
                rows = self._ddg_rows(query, backend_name, time_range, topic)
            except Exception as exc:
                errors.append(f"{backend_name}: {type(exc).__name__}")
                continue
            if rows:
                if current_data:
                    usable_rows = [
                        item
                        for item in rows
                        if not item.get("published_date")
                        or _published_within_day(item["published_date"]) is not False
                    ]
                    if usable_rows:
                        return backend_name, rows, errors
                    stale_rows.extend(rows)
                    errors.append(f"{backend_name}: 结果均早于 24 小时")
                    continue
                return backend_name, rows, errors
            errors.append(f"{backend_name}: 无结果")
        if stale_rows:
            return "all", stale_rows, errors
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
        query_variants: list[tuple[str, str]] | None = None,
    ) -> str:
        if query_variants and len(query_variants) > 1:
            results = []
            errors = []
            with ThreadPoolExecutor(max_workers=len(query_variants)) as executor:
                futures = [
                    (
                        label,
                        executor.submit(self._tavily_rows, variant_query, topic, time_range),
                    )
                    for variant_query, label in query_variants
                ]
                for label, future in futures:
                    try:
                        results.append((f"Tavily（{label}）", future.result() or []))
                    except Exception as exc:
                        errors.append(f"{label}: {type(exc).__name__}: {exc}")
            if not results and errors:
                raise RuntimeError("所有关键词搜索均失败（" + "；".join(errors) + "）")
            output = _format_merged_rows(
                results,
                current_data=current_data,
                query_terms=split_query_terms(query_variants[0][0]),
                time_range=time_range,
            )
            if not output:
                output = (
                    "没有找到最近 24 小时内发布的结果。"
                    if current_data
                    else "没有找到搜索结果。"
                )
            if errors:
                output += "\n\n部分搜索查询失败：" + "；".join(errors)
            return (
                f"搜索范围：{topic}"
                + (f" / 最近{time_range}" if time_range else "")
                + f"\n{output}"
                + _current_data_notice(current_data)
            )

        rows = self._tavily_rows(query, topic, time_range)
        output = _format_rows(
            rows,
            "title",
            "url",
            "content",
            current_data=current_data,
            time_range=time_range,
        )
        return f"搜索范围：{topic}" + (
            f" / 最近{time_range}" if time_range else ""
        ) + (
            f"\n{output}" if output else "\n没有找到搜索结果。"
        ) + _current_data_notice(current_data)

    def _bing_fetch(self, params: dict) -> str:
        request = urllib.request.Request(
            "https://www.bing.com/search?"
            + urllib.parse.urlencode(params),
            headers={
                "User-Agent": BING_USER_AGENT,
                "Accept-Language": (
                    "zh-CN,zh;q=0.9,en;q=0.6"
                    if params.get("setlang", "").startswith("zh")
                    else "en-US,en;q=0.9"
                ),
            },
        )
        from tools.fetcher import env_proxy_active

        if env_proxy_active():
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=self._timeout()) as response:
                return response.read(1024 * 1024).decode("utf-8", "replace")
        with urllib.request.urlopen(request, timeout=self._timeout()) as response:
            return response.read(1024 * 1024).decode("utf-8", "replace")

    def _bing_html_rows(self, params: dict) -> list[dict]:
        page = self._bing_fetch(params)
        parts = re.split(r'(?=<li class="b_algo)', page)
        rows: list[dict] = []
        for part in parts[1:]:
            title_match = re.search(
                r"<h2[^>]*>.*?<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
                part,
                re.S,
            )
            if not title_match:
                continue
            href = _decode_bing_href(title_match.group(1))
            host = urlsplit(href).netloc.lower()
            if host.endswith("bing.com") or host.endswith("microsoft.com"):
                continue
            if _is_dictionary_url(href):
                continue
            title = _strip_html(title_match.group(2))
            if not title:
                continue
            snippet_match = re.search(
                r'<div class="b_caption"[^>]*>.*?<p[^>]*>(.*?)</p>', part, re.S
            ) or re.search(r"<p[^>]*>(.*?)</p>", part, re.S)
            body = _strip_html(snippet_match.group(1)) if snippet_match else ""
            date_match = re.search(
                r'<span class="news_dt"[^>]*>(.*?)</span>', part, re.S
            )
            published = _strip_html(date_match.group(1)) if date_match else ""
            rows.append(
                {
                    "title": title,
                    "href": href,
                    "body": body,
                    "published_date": published,
                }
            )
            if len(rows) >= MAX_RESULTS:
                break
        return rows

    def _bing_rss_rows(self, params: dict) -> list[dict]:
        page = self._bing_fetch({**params, "format": "rss"})
        rows = []
        try:
            channel = ET.fromstring(page).find("channel")
        except (ET.ParseError, ValueError):
            return rows
        if channel is None:
            return rows
        for item in channel.findall("item"):
            href = _decode_bing_href(item.findtext("link", default=""))
            if not href or _is_dictionary_url(href):
                continue
            rows.append(
                {
                    "title": _strip_html(item.findtext("title", default="")),
                    "href": href,
                    "body": _strip_html(item.findtext("description", default="")),
                    "published_date": _strip_html(
                        item.findtext("pubDate", default="")
                    ),
                }
            )
            if len(rows) >= MAX_RESULTS:
                break
        return rows

    def _bing_rows(
        self, query: str, topic: str = "general", time_range: str | None = None
    ) -> list[dict]:
        """直接抓取 Bing 搜索结果页。

        ddgs 在当前网络里连接不到 DuckDuckGo/Yahoo/Brave 时，Bing 仍可用，
        因此保留一个不依赖第三方搜索 SDK 的后端作为兜底。
        """
        chinese = _is_chinese_query(query)
        params = {
            "q": query,
            "count": str(MAX_RESULTS * 2),
            "setlang": "zh-Hans" if chinese else "en-US",
        }
        if time_range:
            # Bing 的 freshness 过滤：day/week/month/year 对应 ez1..ez4 的近似值
            params["filters"] = {
                "day": 'ex1:"ez1"',
                "week": 'ex1:"ez2"',
                "month": 'ex1:"ez3"',
                "year": 'ex1:"ez4"',
            }[time_range]
        errors = []
        # RSS 结果更紧凑，且在该网络下比 HTML 更少受反爬随机化影响。
        for loader in (self._bing_rss_rows, self._bing_html_rows):
            try:
                rows = loader(params)
            except Exception as exc:
                errors.append(type(exc).__name__)
                continue
            if rows:
                return rows
        raise RuntimeError("Bing 未返回可解析的搜索结果（" + "、".join(errors) + "）")

    def _so360_rows(
        self, query: str, topic: str = "general", time_range: str | None = None
    ) -> list[dict]:
        """360 搜索（www.so.com）结果页解析，作为 Bing 之外的第二公开搜索源。

        公开结果页无需登录；链接常包在 so.com/link 跳转里，真实地址在
        标题锚点的 data-mdurl 属性上。
        """
        if topic == "news":
            endpoint = "https://news.so.com/ns?"
        else:
            endpoint = "https://www.so.com/s?"
        url = endpoint + urllib.parse.urlencode({"q": query})
        from tools.fetcher import fetch

        result = fetch(
            url,
            timeout=min(self._timeout(), 8),
            retries=1,
            use_cache=True,
            referer="https://www.so.com/",
        )
        if not result.ok:
            raise RuntimeError(f"360 搜索请求失败：{result.error or result.status}")
        raw = result.raw or b""
        if len(raw) < 8000:
            raise RuntimeError(f"360 搜索返回挑战页（{len(raw)} 字节）")
        try:
            from lxml import html as lh

            doc = lh.document_fromstring(raw)
            nodes = doc.xpath('//li[contains(@class,"res-list")]')
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"360 搜索页面解析失败：{type(exc).__name__}") from exc

        rows: list[dict] = []
        seen: set[str] = set()
        aggregator_hosts = (
            "www.so.com", "ai.so.com", "image.so.com", "video.so.com",
            "map.so.com", "u.so.com", "m.so.com", "zhanzhang.so.com",
        )
        for node in nodes:
            text = " ".join(node.text_content().split())
            head = text[:120]
            # onebox 聚合块（文库/图片/视频/问答聚合）通常以样式表或 # 开头
            if (
                len(text) < 20
                or "{" in head
                or "::" in head
                or text.startswith(("#", "."))
            ):
                continue
            anchors = node.xpath(".//a[@href]")
            title = ""
            href = ""
            for a in anchors:
                real = (a.get("data-mdurl") or "").strip()
                link = (a.get("href") or "").strip()
                label = " ".join(a.text_content().split())
                candidate = real or link
                if not candidate.startswith(("http://", "https://")):
                    continue
                host = urlsplit(candidate).netloc.lower()
                if not real and (
                    host in aggregator_hosts or "/link?" in candidate
                ):
                    continue
                if not real and host.endswith(("360.cn", "360.com", "qhimg.com")):
                    continue
                if len(label) < 4:
                    continue
                title, href = label, candidate
                break
            if not href or not title:
                continue
            if _is_dictionary_url(href):
                continue
            key = _canonical_url(href)
            if key in seen:
                continue
            seen.add(key)
            body = text
            if title and title in body:
                body = body.replace(title, " ", 1)
            # 清掉结果页里的脚本残留/站点导航字样
            body = re.sub(r"TIME\.[^。;]{0,80};?", " ", body)
            body = re.sub(r"更多\s+\S.{0,30}?(?:>>|>)", " ", body)
            body = re.sub(
                r"\b[a-z0-9.\-]+\.(?:com|cn|net|org)(?:\.cn)?\s*反馈",
                " ",
                body,
                flags=re.I,
            )
            body = body.replace("反馈", " ")
            body = " ".join(body.split()).strip(" -_|")
            if len(body) > 400:
                body = body[:400] + "…"
            published = ""
            date_match = re.search(
                r"(\d{4}年\d{1,2}月\d{1,2}日|\d{4}-\d{1,2}-\d{1,2})", text
            )
            if date_match:
                published = date_match.group(1)
            rows.append(
                {
                    "title": title,
                    "href": href,
                    "body": body,
                    "published_date": published,
                }
            )
            if len(rows) >= MAX_RESULTS:
                break
        if not rows:
            raise RuntimeError("360 搜索未解析到结果")
        return rows

    def _bing(
        self,
        query: str,
        topic: str = "general",
        time_range: str | None = None,
        current_data: bool = False,
    ) -> str:
        rows = self._bing_rows(query, topic, time_range)
        output = _format_rows(
            rows,
            "title",
            "href",
            "body",
            current_data=current_data,
            time_range=time_range,
        )
        return (
            "搜索范围：" + topic
            + (f" / 最近{time_range}" if time_range else "")
            + f"\n{output}"
            + _current_data_notice(current_data)
        )

    def _run_providers(
        self,
        providers: list[tuple[str, object]],
        query: str,
        topic: str,
        time_range: str | None,
        current_data: bool,
        quiet_errors: bool = False,
    ) -> str:
        results = []
        errors = []
        with ThreadPoolExecutor(max_workers=max(1, len(providers))) as executor:
            futures = [(name, executor.submit(search)) for name, search in providers]
            for name, future in futures:
                try:
                    rows = future.result()
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}")
                else:
                    results.append((name, rows or []))

        if not any(rows for _, rows in results) and errors:
            raise RuntimeError("所有搜索后端均失败（" + "；".join(errors) + "）")

        output = f"搜索范围：{topic}" + (
            f" / 最近{time_range}" if time_range else ""
        )
        output += "\n" + (
            _format_merged_rows(
                results,
                current_data=current_data,
                query_terms=split_query_terms(query),
                time_range=time_range,
            )
            or "没有找到搜索结果。"
        )
        if errors and not quiet_errors:
            output += "\n\n部分搜索后端失败：" + "；".join(errors)
        return output + _current_data_notice(current_data)

    def _bench(
        self,
        query: str,
        topic: str = "general",
        time_range: str | None = None,
        current_data: bool = False,
        query_variants: list[tuple[str, str]] | None = None,
    ) -> str:
        """基准模式：只用 Bing（或配置了 Key 时的 Tavily），跳过 ddgs。"""
        base = list(query_variants or [(query, "原始关键词")])
        seen_q = {v[0].strip() for v in base}
        for v, label in _focus_variants(query):
            if v.strip() not in seen_q:
                base.append((v, label))
                seen_q.add(v.strip())
        variants = base[:4]
        primary_query = variants[0][0]
        has_tavily = bool(os.getenv("TAVILY_API_KEY", "").strip())

        def tavily_search():
            rows = self._tavily_rows(primary_query, topic, time_range)
            if not rows:
                raise RuntimeError("Tavily 未返回结果")
            return rows

        def tavily_provider():
            return [("Tavily", tavily_search)]

        def bing_provider():
            providers = [
                (
                    "Bing 网页" + (f"（{label}）" if label != "原始关键词" else ""),
                    lambda v=variant_query: self._bing_rows(v, topic, time_range),
                )
                for variant_query, label in variants
            ]
            # 第二公开搜索源：与 Bing 并行，结果按 URL 去重并互相印证
            providers.append(
                (
                    "360 搜索",
                    lambda: self._so360_rows(primary_query, topic, time_range),
                )
            )
            return providers

        if has_tavily:
            try:
                return self._run_providers(
                    tavily_provider(),
                    primary_query,
                    topic,
                    time_range,
                    current_data,
                )
            except RuntimeError:
                pass
        return self._run_providers(
            bing_provider(),
            primary_query,
            topic,
            time_range,
            current_data,
            quiet_errors=True,
        )

    def _multi(
        self,
        query: str,
        topic: str = "general",
        time_range: str | None = None,
        current_data: bool = False,
        query_variants: list[tuple[str, str]] | None = None,
    ) -> str:
        ddg_backend = os.getenv("DDG_BACKEND", "").strip() or "all"
        variants = query_variants or [(query, "原始关键词")]
        providers = []
        for variant_query, label in variants:
            suffix = f"（{label}）" if label != "原始关键词" else ""
            providers.append(
                (
                    f"DDGS 多引擎{suffix}",
                    lambda variant_query=variant_query: self._ddg_rows(
                        variant_query, ddg_backend, time_range, topic
                    ),
                )
            )
            if os.getenv("TAVILY_API_KEY", "").strip():
                providers.append(
                    (
                        f"Tavily{suffix}",
                        lambda variant_query=variant_query: self._tavily_rows(
                            variant_query, topic, time_range
                        ),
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
            # ddgs 的多个引擎在部分网络环境下会整体不可达；Bing 直连通常仍可用。
            try:
                rows = self._bing_rows(query, topic, time_range)
            except Exception as exc:
                errors.append(f"Bing 网页: {type(exc).__name__}")
                raise RuntimeError(
                    "所有搜索后端均失败（" + "；".join(errors) + "）"
                ) from exc
            results.append(("Bing 网页", rows))
            errors.append("ddgs 不可用，已改用 Bing 网页搜索结果")

        output = f"搜索范围：{topic}" + (
            f" / 最近{time_range}" if time_range else ""
        )
        output += "\n" + (
            _format_merged_rows(
                results,
                current_data=current_data,
                query_terms=split_query_terms(variants[0][0]),
                time_range=time_range,
            )
            or "没有找到搜索结果。"
        )
        if errors:
            output += "\n\n部分搜索后端失败：" + "；".join(errors)
        return output + _current_data_notice(current_data)
