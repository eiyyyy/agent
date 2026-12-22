import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import main as harness_main
from core.agent_loop import AgentLoop
from core.registry import ToolRegistry
from core.tool_base import Tool
from rich.console import Console
from rich.markdown import Markdown
from tools.web_fetch import (
    MAX_RESPONSE_BYTES,
    WebFetchTool,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _PublicRedirectHandler,
    _TextExtractor,
    _format_image_links,
)
from tools.query_terms import split_query_terms, term_matches
from tools.web_image_search import (
    WebImageSearchTool,
    _query_terms,
    requires_image_search,
)
from tools.web_baike import (
    _theory_rank,
    extract_education,
    extract_proposer,
    noun_form_variants,
)
from tools.web_search import (
    WebSearchTool,
    _expand_search_queries,
    requires_meme_search,
    _search_options,
    configure as configure_web_search,
)
from tui.app import TuiApp


class FinalLLM:
    def chat(self, messages, tools):
        return SimpleNamespace(role="assistant", content="测试回答", tool_calls=None)


class ToolCallLLM:
    def __init__(self, arguments):
        self.arguments = arguments
        self.called_tool = False

    def chat(self, messages, tools):
        if not self.called_tool:
            self.called_tool = True
            call = SimpleNamespace(
                id="call-1",
                function=SimpleNamespace(name="sample", arguments=self.arguments),
            )
            return SimpleNamespace(
                role="assistant", content=None, tool_calls=[call]
            )
        return SimpleNamespace(role="assistant", content="处理完成", tool_calls=None)


class SampleTool(Tool):
    name = "sample"
    description = "test tool"
    parameters = {"type": "object", "properties": {}}

    def execute(self, args):
        return "工具执行成功"


class HarnessTests(unittest.TestCase):
    def test_benchmark_entry_uses_runner_arguments_and_writes_trace(self):
        benchmark_environment = {
            key: os.environ.get(key)
            for key in (
                "PURRFORGE_BENCHMARK",
                "AGENT_MAX_ROUNDS",
                "SEARCH_TIMEOUT",
                "WEB_FETCH_TIMEOUT",
                "SEARCH_BACKEND",
                "LLM_TEMPERATURE",
                "LLM_MAX_TOKENS",
            )
        }

        def restore_benchmark_environment():
            for key, value in benchmark_environment.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore_benchmark_environment)
        self.addCleanup(
            configure_web_search, max_results=8, max_snippet_chars=1200
        )
        args = harness_main.parse_benchmark_args(
            [
                "--baseurl",
                "http://127.0.0.1/v1",
                "--key",
                "test-key",
                "prompt",
                "测试提示",
            ]
        )
        self.assertEqual(args.prompt, "测试提示")

        with patch(
            "main.LLMClient", return_value=FinalLLM()
        ) as llm_client, patch.object(
            WebSearchTool, "execute", return_value="模拟搜索结果"
        ) as search_execute, patch.object(
            AgentLoop, "_plan_search_queries", return_value=[]
        ), patch.object(
            AgentLoop, "_plan_followup_queries", return_value=[]
        ):
            result = harness_main.run_benchmark(
                args.prompt,
                args.baseurl,
                args.key,
            )

        _bs = harness_main.load_benchmark_settings()
        llm_client.assert_called_once_with(
            api_key="test-key",
            base_url="http://127.0.0.1/v1",
            timeout=float(_bs.get("llm_timeout", 35)),
            max_retries=int(_bs.get("max_retries", 0)),
        )
        self.assertGreaterEqual(search_execute.call_count, 1)
        self.assertEqual(os.environ["PURRFORGE_BENCHMARK"], "1")
        self.assertEqual(os.environ["AGENT_MAX_ROUNDS"], "2")
        self.assertEqual(os.environ["SEARCH_TIMEOUT"], str(int(_bs.get("search_timeout", 5))))
        self.assertEqual(os.environ["WEB_FETCH_TIMEOUT"], str(int(_bs.get("web_fetch_timeout", 5))))
        self.assertEqual(os.environ["SEARCH_BACKEND"], "bench")
        self.assertEqual(os.environ["LLM_TEMPERATURE"], "0")
        self.assertEqual(os.environ["LLM_MAX_TOKENS"], str(_bs.get("max_tokens", 400)))
        trace_path = Path(result["trace"])
        try:
            self.assertTrue(trace_path.is_absolute())
            self.assertEqual(trace_path.suffix, ".jsonl")
            self.assertEqual(result["answer"], "测试回答")
            self.assertEqual(result["outputs"], [])
            self.assertNotIn("output", result)
            records = [
                json.loads(line)
                for line in trace_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                [record["role"] for record in records],
                ["user", "tool", "tool", "assistant"],
            )
            self.assertEqual(
                [record["seq"] for record in records], [0, 1, 2, 3]
            )
            self.assertTrue(
                all(isinstance(record["time"], int) for record in records)
            )
            # 运行器会拒绝多余字段，因此逐条核对允许的字段集合。
            self.assertEqual(
                set(records[0]), {"seq", "turn", "time", "role", "content"}
            )
            self.assertEqual(
                set(records[1]),
                {
                    "seq",
                    "turn",
                    "time",
                    "end_time",
                    "role",
                    "name",
                    "arguments",
                    "result",
                },
            )
            self.assertEqual(
                set(records[3]), {"seq", "turn", "time", "role", "content"}
            )
            for tool_record in records[1:3]:
                self.assertEqual(tool_record["name"], "web-search")
                self.assertIsInstance(tool_record["arguments"], dict)
                self.assertEqual(tool_record["result"], "模拟搜索结果")
                self.assertGreaterEqual(
                    tool_record["end_time"], tool_record["time"]
                )
            self.assertEqual(records[3]["content"], "测试回答")
        finally:
            trace_path.unlink(missing_ok=True)

    def test_benchmark_compaction_keeps_later_query_results(self):
        texts = [
            "搜索范围：general\n- 第一条\n  https://first.test/a\n  来源：Tavily\n"
            + "\n\n".join(f"导航段落 {index}" for index in range(30)),
            "搜索范围：general\n- 第二条\n  https://second.test/b\n  来源：Tavily\n"
            "实际落地时间是 8:52 a.m. MDT。",
        ]
        compacted = AgentLoop._compact_search_results(
            texts, "查询", max_chars=3000, max_results=4, result_chars=600
        )
        self.assertIn("https://first.test/a", compacted)
        self.assertIn("https://second.test/b", compacted)
        self.assertIn("8:52 a.m. MDT", compacted)

    def test_benchmark_urls_prioritize_profile_for_person_question(self):
        urls = AgentLoop._result_urls(
            [
                "https://www.zhihu.com/question/1/answer/2\n"
                "https://www.zhihu.com/people/MarryMea"
            ],
            limit=2,
            query="知乎大V测试答主的回答数",
        )
        self.assertEqual(urls[0], "https://www.zhihu.com/people/MarryMea")

    def test_benchmark_person_education_queries_extract_proposer(self):
        queries = AgentLoop._person_education_queries(
            "这个网络观点最早提出者的学历",
            "搞笑博主测试人物提出的“握力理论”走红。",
        )
        self.assertEqual(
            queries,
            ["测试人物 学历 毕业院校", "site:baike.baidu.com 测试人物"],
        )

    def test_benchmark_converts_thousand_usd_to_requested_usd(self):
        self.assertEqual(
            AgentLoop._normalize_requested_units(
                "2,400千美元", "研发开支是多少美元？"
            ),
            "2,400,000 美元",
        )

    def test_web_search_fuses_and_deduplicates_backend_results(self):
        tool = WebSearchTool()
        ddg_rows = [
            {
                "title": "Shared result",
                "href": "https://example.test/shared#section",
                "body": "DDGS summary",
            },
            {
                "title": "DDGS-only result",
                "href": "https://example.test/ddgs",
                "body": "Another summary",
            },
        ]
        tavily_rows = [
            {
                "title": "Shared result from Tavily",
                "url": "https://example.test/shared",
                "content": "Tavily summary",
            },
            {
                "title": "Tavily-only result",
                "url": "https://example.test/tavily",
                "content": "Third summary",
            },
        ]
        with patch.dict(
            os.environ,
            {"SEARCH_BACKEND": "multi", "TAVILY_API_KEY": "test-key"},
            clear=True,
        ), patch.object(tool, "_ddg_rows", return_value=ddg_rows), patch.object(
            tool, "_tavily_rows", return_value=tavily_rows
        ):
            result = tool.execute({"query": "example"})

        self.assertIn("来源：DDGS 多引擎、Tavily", result)
        self.assertIn("DDGS summary / Tavily summary", result)
        self.assertEqual(result.count("https://example.test/shared#section"), 1)
        self.assertIn("https://example.test/ddgs", result)
        self.assertIn("https://example.test/tavily", result)

    def test_benchmark_web_search_limits_query_expansion(self):
        tool = WebSearchTool()
        with patch.dict(
            os.environ,
            {"PURRFORGE_BENCHMARK": "1", "SEARCH_BACKEND": "multi"},
            clear=True,
        ), patch.object(tool, "_multi", return_value="result") as multi:
            tool.execute(
                {
                    "query": "林小满有哪些热梗",
                    "_intent_query": "林小满有哪些热梗",
                }
            )

        variants = multi.call_args.kwargs["query_variants"]
        self.assertEqual(len(variants), 2)
        self.assertEqual(variants[0], ("林小满有哪些热梗", "原始关键词"))
        self.assertEqual(variants[1][1], "拆分关键词")

    def test_web_search_returns_partial_results_when_a_backend_fails(self):
        tool = WebSearchTool()
        with patch.dict(
            os.environ,
            {"SEARCH_BACKEND": "multi", "TAVILY_API_KEY": "test-key"},
            clear=True,
        ), patch.object(
            tool,
            "_ddg_rows",
            return_value=[
                {
                    "title": "Available result",
                    "href": "https://example.test/available",
                    "body": "Usable summary",
                }
            ],
        ), patch.object(
            tool, "_tavily_rows", side_effect=TimeoutError()
        ):
            result = tool.execute({"query": "example"})

        self.assertIn("https://example.test/available", result)
        self.assertIn("部分搜索后端失败：Tavily: TimeoutError", result)
        self.assertFalse(tool.is_error_result(result))

    def test_web_search_ranks_results_by_split_keyword_matches(self):
        tool = WebSearchTool()
        query = "林小满演唱会现场高清照片"

        def fake_search(search_query, backend, time_range=None, topic="general"):
            if search_query == query:
                return [
                    {
                        "title": "青蛙公园动物照片",
                        "href": "https://example.test/generic",
                        "body": "动物图片",
                    }
                ]
            return [
                {
                    "title": "林小满演唱会现场高清照片",
                    "href": "https://example.test/exact",
                    "body": "演唱会现场照片",
                }
            ]

        with patch.dict(os.environ, {"SEARCH_BACKEND": "multi"}, clear=True), patch.object(
            tool, "_ddg_rows", side_effect=fake_search
        ):
            result = tool.execute({"query": query})

        self.assertLess(
            result.index("https://example.test/exact"),
            result.index("https://example.test/generic"),
        )

    def test_ddg_backend_merges_split_query_results(self):
        tool = WebSearchTool()
        query = "林小满演唱会现场高清照片"

        def fake_search(search_query, backend, time_range=None, topic="general"):
            title = (
                "林小满演唱会现场高清照片"
                if search_query != query
                else "普通动物照片"
            )
            return [
                {
                    "title": title,
                    "href": f"https://example.test/{'exact' if search_query != query else 'generic'}",
                    "body": title,
                }
            ]

        with patch.dict(
            os.environ,
            {"SEARCH_BACKEND": "ddg", "DDG_BACKEND": "all"},
            clear=True,
        ), patch.object(tool, "_ddg_rows", side_effect=fake_search):
            result = tool.execute({"query": query})

        self.assertLess(
            result.index("https://example.test/exact"),
            result.index("https://example.test/generic"),
        )
        self.assertNotIn("搜索词（拆分关键词）", result)

    def test_web_search_uses_all_ddgs_engines_by_default_without_tavily_key(self):
        tool = WebSearchTool()
        with patch.dict(
            os.environ,
            {"SEARCH_BACKEND": "multi"},
            clear=True,
        ), patch.object(
            tool,
            "_ddg_rows",
            return_value=[
                {
                    "title": "Result",
                    "href": "https://example.test/result",
                    "body": "Summary",
                }
            ],
        ) as ddg_rows, patch.object(tool, "_tavily_rows") as tavily_rows:
            result = tool.execute({"query": "example"})

        ddg_rows.assert_called_once_with("example", "all", None, "general")
        tavily_rows.assert_not_called()
        self.assertIn("https://example.test/result", result)

    def test_web_search_automatically_uses_recent_news_for_trending_queries(self):
        tool = WebSearchTool()
        with patch.dict(os.environ, {"SEARCH_BACKEND": "multi"}, clear=True), patch.object(
            tool,
            "_ddg_rows",
            return_value=[
                {
                    "title": "当前网络热梗",
                    "href": "https://example.test/meme",
                    "body": "近期流行",
                    "published_date": (
                        datetime.now(timezone.utc) - timedelta(days=1)
                    ).isoformat(),
                }
            ],
        ) as ddg_rows:
            result = tool.execute({"query": "最近的网络热梗"})

        searched_queries = {call.args[0] for call in ddg_rows.call_args_list}
        self.assertEqual(
            searched_queries,
            {"最近的网络热梗", "最近 网络 热梗"},
        )
        self.assertTrue(
            all(
                call.args[1:] == ("all", "week", "news")
                for call in ddg_rows.call_args_list
            )
        )
        self.assertIn("搜索范围：news / 最近week", result)
        self.assertIn("发布：", result)
        self.assertIn("来源：DDGS 多引擎", result)
        self.assertTrue(requires_meme_search("这个网络用语是什么意思"))
        self.assertFalse(requires_meme_search("这段文章的梗概是什么"))

    def test_web_search_expands_configured_associations(self):
        import tools.web_search as web_search_mod

        tool = WebSearchTool()
        query = "甲门第一阶和第二阶功法分别是什么"

        def fake_search(search_query, backend, time_range=None, topic="general"):
            return [
                {
                    "title": f"结果：{search_query}",
                    "href": f"https://example.test/{len(search_query)}",
                    "body": "搜索来源摘要",
                }
            ]

        configured = {
            "甲门": (("甲角色",), ("甲功法", "甲绝学")),
        }
        with patch.dict(
            os.environ, {"SEARCH_BACKEND": "multi"}, clear=True
        ), patch.object(
            web_search_mod, "MEME_ASSOCIATIONS", configured
        ), patch.object(tool, "_ddg_rows", side_effect=fake_search) as ddg_rows:
            result = tool.execute(
                {"query": query, "_intent_query": query}
            )

        searched_queries = [
            call.args[0] for call in ddg_rows.call_args_list
        ]
        self.assertIn(query, searched_queries)
        self.assertIn(query + " 甲角色", searched_queries)
        self.assertIn(query + " 甲功法 甲绝学", searched_queries)
        self.assertIn("相关网络语境：甲角色", result)
        self.assertIn("相关网络语境：甲功法 甲绝学", result)

    def test_chinese_queries_split_keywords_and_keep_original_query(self):
        query = "帮我搜一下林小满演唱会现场高清照片"
        terms = split_query_terms(query)
        variants = _expand_search_queries(query, query)

        self.assertIn("林小满", terms)
        self.assertIn("演唱会", terms)
        self.assertIn("现场", terms)
        self.assertEqual(variants[0], (query, "原始关键词"))
        self.assertEqual(
            variants[1],
            ("林小满 演唱会 现场 高清 照片", "拆分关键词"),
        )
        self.assertFalse(term_matches("cat", "education"))
        self.assertTrue(term_matches("cat", "cat meme"))

    def test_slang_search_uses_fresh_news_unless_a_historical_period_is_requested(self):
        self.assertEqual(
            _search_options(
                "林小满",
                "auto",
                None,
                "这个网络热梗现在是什么意思",
            ),
            ("news", "week"),
        )
        self.assertEqual(
            _search_options("今年有哪些网络热梗", "auto", None),
            ("news", "year"),
        )
        self.assertEqual(
            _search_options("本月网络用语", "auto", None),
            ("news", "month"),
        )
        self.assertEqual(
            _search_options("2020年网络流行语", "auto", None),
            ("general", None),
        )

    def test_meme_query_does_not_inherit_old_assistant_denial(self):
        query = "甲门第一阶和第二阶功法分别是什么"
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "role": "assistant",
                            "content": "甲门功法不存在，无法查证。",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

            class MemeLLM:
                def __init__(self):
                    self.calls = 0

                def chat(self, messages, tools):
                    self.calls += 1
                    transcript = json.dumps(messages, ensure_ascii=False)
                    if "甲门功法不存在" in transcript:
                        raise AssertionError("old refusal leaked into the new query")
                    if self.calls == 1:
                        call = SimpleNamespace(
                            id="meme-search",
                            function=SimpleNamespace(
                                name="web-search",
                                arguments=json.dumps({"query": query}, ensure_ascii=False),
                            ),
                        )
                        return SimpleNamespace(
                            role="assistant", content=None, tool_calls=[call]
                        )
                    self.assert_search_result(transcript)
                    return SimpleNamespace(
                        role="assistant",
                        content="我根据搜索到的来源来解释这个梗。",
                        tool_calls=None,
                    )

                @staticmethod
                def assert_search_result(transcript):
                    if "甲角色相关语境" not in transcript:
                        raise AssertionError("search evidence missing")

            search_tool = WebSearchTool()
            search_tool.execute = Mock(
                return_value="甲角色相关语境：原词和关联搜索结果"
            )
            registry = ToolRegistry()
            registry.register(search_tool)
            loop = AgentLoop(
                MemeLLM(), registry, [search_tool], session_path=path
            )

            with patch("core.agent_loop.requires_meme_search", return_value=True):
                self.assertEqual(
                    loop.run(query),
                    "我根据搜索到的来源来解释这个梗。",
                )

    def test_web_search_forces_day_for_current_follower_counts(self):
        tool = WebSearchTool()
        query = "罗翔说刑法 B站 粉丝数 3218万 最新"
        with patch.dict(os.environ, {"SEARCH_BACKEND": "multi"}, clear=True), patch.object(
            tool, "_multi", return_value="结果"
        ) as multi:
            result = tool.execute(
                {
                    "query": query,
                    "topic": "news",
                    "time_range": "month",
                    "_freshness_query": "罗翔说刑法 B站有多少粉丝",
                }
            )

        multi.assert_called_once()
        call = multi.call_args
        self.assertEqual(
            call.args,
            ("罗翔说刑法 B站 粉丝数 最新", "news", "day", True),
        )
        self.assertEqual(
            call.kwargs["query_variants"],
            [
                ("罗翔说刑法 B站 粉丝数 最新", "原始关键词"),
                ("罗翔 刑法 b 站 粉丝 数 最新", "拆分关键词"),
            ],
        )
        self.assertEqual(result, "结果")

    def test_web_search_discards_dated_results_older_than_one_day(self):
        tool = WebSearchTool()
        query = "罗翔说刑法 B站 粉丝数"
        today = datetime.now(timezone.utc).isoformat()
        with patch.dict(os.environ, {"SEARCH_BACKEND": "multi"}, clear=True), patch.object(
            tool,
            "_ddg_rows",
            return_value=[
                {
                    "title": "旧粉丝统计",
                    "href": "https://example.test/old",
                    "body": "旧数据",
                    "published_date": "2026-07-18",
                },
                {
                    "title": "今日粉丝统计",
                    "href": "https://example.test/today",
                    "body": "新数据",
                    "published_date": today,
                },
            ],
        ) as ddg_rows:
            result = tool.execute(
                {
                    "query": query,
                    "topic": "news",
                    "time_range": "month",
                    "_freshness_query": "罗翔说刑法 B站有多少粉丝",
                }
            )

        searched_queries = {call.args[0] for call in ddg_rows.call_args_list}
        self.assertEqual(
            searched_queries,
            {query, "罗翔 刑法 b 站 粉丝 数"},
        )
        self.assertTrue(
            all(
                call.args[1:] == ("all", "day", "news")
                for call in ddg_rows.call_args_list
            )
        )
        self.assertNotIn("旧粉丝统计", result)
        self.assertIn("今日粉丝统计", result)
        self.assertIn("动态数据提示", result)

    def test_web_search_uses_tavily_news_topic_and_date_filter(self):
        tool = WebSearchTool()
        client = Mock()
        client.search.return_value = {"results": []}
        with patch.dict(
            os.environ,
            {"SEARCH_BACKEND": "tavily", "TAVILY_API_KEY": "test-key"},
            clear=True,
        ), patch("tavily.TavilyClient", return_value=client):
            result = tool.execute({"query": "今天流行什么梗"})

        self.assertEqual(
            {call.kwargs["query"] for call in client.search.call_args_list},
            {"今天流行什么梗", "今天 流行 梗"},
        )
        self.assertEqual(len(client.search.call_args_list), 2)
        for call in client.search.call_args_list:
            self.assertEqual(call.kwargs["max_results"], 8)
            self.assertEqual(call.kwargs["search_depth"], "advanced")
            self.assertEqual(call.kwargs["topic"], "news")
            self.assertEqual(call.kwargs["time_range"], "day")
            self.assertEqual(call.kwargs["timeout"], 12)
            self.assertEqual(call.kwargs["country"], "China")
            self.assertEqual(call.kwargs["language"], "zh")
        self.assertIn("搜索范围：news / 最近day", result)
        self.assertIn("没有找到搜索结果", result)

    def test_web_search_uses_chinese_region_and_freshness_for_ddgs(self):
        tool = WebSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        with patch("ddgs.DDGS", return_value=ddgs_client):
            tool._ddg_rows("今天的热梗", "all", "day")

        ddgs_client.text.assert_called_once_with(
            "今天的热梗",
            max_results=8,
            backend="all",
            region="cn-zh",
            timelimit="d",
        )

    def test_ddgs_news_search_normalizes_publication_dates(self):
        tool = WebSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.news.return_value = [
            {
                "title": "热梗释义",
                "url": "https://example.test/meme",
                "body": "近期释义",
                "date": "2026-12-08T09:00:00+00:00",
            }
        ]
        with patch("ddgs.DDGS", return_value=ddgs_client):
            rows = tool._ddg_rows("网络热梗", "all", "week", "news")

        ddgs_client.news.assert_called_once_with(
            "网络热梗",
            max_results=8,
            backend="all",
            region="cn-zh",
            timelimit="w",
        )
        self.assertEqual(rows[0]["href"], "https://example.test/meme")
        self.assertEqual(
            rows[0]["published_date"],
            "2026-12-08T09:00:00+00:00",
        )
        ddgs_client.text.assert_not_called()

    def test_slang_queries_use_recent_news_and_exclude_stale_results(self):
        tool = WebSearchTool()
        query = "这个网络用语是什么意思"
        recent_date = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).isoformat()
        stale_date = (
            datetime.now(timezone.utc) - timedelta(days=8)
        ).isoformat()
        with patch.dict(
            os.environ, {"SEARCH_BACKEND": "multi"}, clear=True
        ), patch.object(
            tool,
            "_ddg_rows",
            return_value=[
                {
                    "title": "旧网络用语资料",
                    "href": "https://example.test/old",
                    "body": "旧解释",
                    "published_date": stale_date,
                },
                {
                    "title": "近期网络用语来源",
                    "href": "https://example.test/recent",
                    "body": "新解释",
                    "published_date": recent_date,
                },
            ],
        ) as ddg_rows:
            result = tool.execute({"query": query})

        self.assertTrue(
            all(
                call.args[2:] == ("week", "news")
                for call in ddg_rows.call_args_list
            )
        )
        self.assertIn("https://example.test/recent", result)
        self.assertNotIn("https://example.test/old", result)
        self.assertIn("已排除", result)

    def test_web_search_rejects_invalid_topic_and_time_range(self):
        tool = WebSearchTool()
        invalid_topic = tool.execute({"query": "example", "topic": "social"})
        invalid_range = tool.execute({"query": "example", "time_range": "hour"})

        self.assertIn("topic 仅支持", invalid_topic)
        self.assertIn("time_range 仅支持", invalid_range)

    def test_web_search_rejects_unknown_backend_configuration(self):
        tool = WebSearchTool()
        with patch.dict(os.environ, {"SEARCH_BACKEND": "unknown"}):
            result = tool.execute({"query": "example"})

        self.assertIn(
            "SEARCH_BACKEND 仅支持 multi、ddg、tavily、bing 或 bench", result
        )
        self.assertTrue(tool.is_error_result(result))

    def test_bing_backend_parses_search_page_without_ddgs(self):
        page = """
        <html><body>
        <li class="b_algo"><h2><a href="https://example.test/a">
        示例 <strong>结果</strong></a></h2>
        <div class="b_caption"><p class="b_lineclamp2">第一条摘要 &amp; 说明</p></div></li>
        <li class="b_algo"><h2><a href="https://www.bing.com/internal">内部链接</a></h2>
        <p>应被过滤</p></li>
        <li class="b_algo"><h2><a href="https://example.test/b">第二条结果</a></h2>
        <div class="b_caption"><p>第二条摘要</p></div>
        <span class="news_dt">2026年12月1日</span></li>
        </body></html>
        """
        response = MagicMock()
        response.__enter__.return_value.read.return_value = page.encode("utf-8")
        response.__exit__.return_value = False
        with patch.dict(os.environ, {"SEARCH_BACKEND": "bing"}, clear=True), patch(
            "tools.web_search.urllib.request.urlopen", return_value=response
        ):
            result = WebSearchTool().execute({"query": "示例"})

        self.assertIn("https://example.test/a", result)
        self.assertIn("第一条摘要 & 说明", result)
        self.assertIn("https://example.test/b", result)
        self.assertIn("2026年12月1日", result)
        self.assertNotIn("https://www.bing.com/internal", result)

    def test_web_image_search_returns_direct_and_source_links(self):
        tool = WebImageSearchTool()
        events = []
        registry = ToolRegistry()
        registry.register(tool)
        AgentLoop(
            FinalLLM(),
            registry,
            [tool],
            on_event=lambda event, payload: events.append((event, payload)),
        )
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/frog.jpg",
                "url": "https://images.example.test/frog-post",
                "thumbnail": "https://cdn.example.test/frog-small.jpg",
                "source": "Example Images",
                "width": 640,
                "height": 480,
            },
            {
                "title": "卡通青蛙",
                "image": "https://cdn.example.test/generic-frog.jpg",
                "url": "https://images.example.test/generic-frog",
            },
            {"title": "不安全结果", "image": "javascript:alert(1)"},
        ]
        with patch.dict(os.environ, {"SEARCH_TIMEOUT": "7"}, clear=True), patch(
            "ddgs.DDGS", return_value=ddgs_client
        ), patch(
            "tools.web_fetch.WebFetchTool.execute",
            return_value="图片链接可访问。\n媒体类型：image/jpeg",
        ) as verify_link:
            result = tool.execute(
                {
                    "query": "奶蛙照片",
                    "_relevance_query": "要奶蛙照片",
                }
            )

        image_calls = ddgs_client.images.call_args_list
        self.assertEqual(
            {call.args[0] for call in image_calls},
            {"奶蛙", "奶蛙照片"},
        )
        for call in image_calls:
            self.assertEqual(call.kwargs["backend"], "all")
            self.assertEqual(call.kwargs["max_results"], 8)
            self.assertEqual(call.kwargs["region"], "cn-zh")
            self.assertEqual(call.kwargs["safesearch"], "moderate")
        self.assertIn(
            "图片直链：[打开图片](<https://cdn.example.test/frog.jpg>)",
            result,
        )
        self.assertEqual(result.count("https://cdn.example.test/frog.jpg"), 1)
        self.assertIn(
            "来源页面：[打开来源](<https://images.example.test/frog-post>)",
            result,
        )
        self.assertEqual(result.count("https://images.example.test/frog-post"), 1)
        self.assertIn("尺寸：640×480", result)
        self.assertNotIn("javascript:", result)
        self.assertNotIn("generic-frog.jpg", result)
        self.assertIn(
            (
                "tool_call",
                {
                    "name": "web-fetch",
                    "args": {
                        "operation": "检查图片直链和来源页",
                        "url_count": 1,
                        "source_count": 1,
                    },
                },
            ),
            events,
        )
        self.assertTrue(
            any(
                event == "tool_result" and payload["name"] == "web-fetch"
                for event, payload in events
            )
        )
        verify_link.assert_any_call(
            {
                "url": "https://cdn.example.test/frog.jpg",
                "check_only": True,
            }
        )
        verify_link.assert_any_call(
            {
                "url": "https://images.example.test/frog-post",
                "max_chars": 1000,
            }
        )
        rendered = StringIO()
        Console(file=rendered, width=36, force_terminal=True).print(Markdown(result))
        terminal_output = rendered.getvalue()
        self.assertIn(
            ";https://cdn.example.test/frog.jpg\x1b\\",
            terminal_output,
        )
        self.assertIn(
            ";https://images.example.test/frog-post\x1b\\",
            terminal_output,
        )

    def test_web_image_search_ranks_exact_subject_and_requested_image_type_first(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client

        def image_results(query, **kwargs):
            if query == "奶蛙":
                return [
                    {
                        "title": "奶蛙大笑 app 下载安装",
                        "image": "https://cdn.example.test/app.jpg",
                    },
                    {
                        "title": "奶蛙手机壁纸",
                        "image": "https://cdn.example.test/wallpaper.jpg",
                    },
                    {
                        "title": "奶蛙",
                        "image": "https://cdn.example.test/photo.jpg",
                    },
                ]
            return [
                {
                    "title": "奶蛙高清照片：亚马逊奶蛙实拍",
                    "image": "https://cdn.example.test/photo.jpg",
                    "width": 1200,
                    "height": 800,
                }
            ]

        ddgs_client.images.side_effect = image_results
        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute",
            return_value="图片链接可访问。\n媒体类型：image/jpeg",
        ):
            result = tool.execute(
                {
                    "query": "给张奶蛙照片",
                    "_relevance_query": "给张奶蛙照片",
                }
            )

        self.assertLess(
            result.index("https://cdn.example.test/photo.jpg"),
            result.index("https://cdn.example.test/wallpaper.jpg"),
        )
        self.assertIn("奶蛙高清照片：亚马逊奶蛙实拍", result)
        self.assertLess(
            result.index("https://cdn.example.test/wallpaper.jpg"),
            result.index("https://cdn.example.test/app.jpg"),
        )
        self.assertIn("相关度排序", result)

    def test_image_query_strips_leading_measure_word(self):
        self.assertEqual(_query_terms("给张奶龙照片"), ["奶龙"])
        self.assertEqual(_query_terms("给张奶蛙照片"), ["奶蛙"])
        self.assertEqual(_query_terms("来张奶龙表情包"), ["奶龙"])
        self.assertEqual(_query_terms("给我来张奶龙表情包"), ["奶龙"])
        self.assertEqual(_query_terms("给我张杰照片"), ["张杰"])
        self.assertTrue(requires_image_search("给张奶龙照片"))
        self.assertFalse(requires_image_search("给张照片"))

    def test_web_image_search_omits_source_link_when_page_unreadable(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/milk-frog.jpg",
                "url": "https://blocked.example.test/post",
            }
        ]

        def fetch(args):
            if args.get("check_only"):
                return "图片链接可访问。\n媒体类型：image/jpeg"
            return "网页读取失败：HTTPError: 403"

        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute", side_effect=fetch
        ):
            result = tool.execute(
                {"query": "奶蛙照片", "_relevance_query": "给张奶蛙照片"}
            )

        self.assertIn("https://cdn.example.test/milk-frog.jpg", result)
        self.assertNotIn("https://blocked.example.test/post", result)
        self.assertIn("来源页面：自动读取失败", result)
        self.assertIn("1 个来源页面自动读取失败", result)

    def test_web_image_search_drops_result_when_image_and_source_unavailable(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/milk-frog.jpg",
                "url": "https://blocked.example.test/post",
            }
        ]

        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute",
            return_value="网页读取失败：HTTPError: 403",
        ):
            result = tool.execute(
                {"query": "奶蛙照片", "_relevance_query": "给张奶蛙照片"}
            )

        self.assertNotIn("https://cdn.example.test/milk-frog.jpg", result)
        self.assertNotIn("https://blocked.example.test/post", result)
        self.assertIn("图片直链或来源页面不可用", result)
        self.assertIn("bing.com/images/search", result)

    def test_web_image_search_filters_out_unrelated_results(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "普通卡通青蛙",
                "image": "https://cdn.example.test/cartoon-frog.jpg",
            },
            {
                "title": "亚马逊奶蛙照片",
                "image": "https://cdn.example.test/milk-frog.jpg",
            },
        ]
        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute",
            return_value="图片链接可访问。\n媒体类型：image/jpeg",
        ):
            result = tool.execute(
                {
                    "query": "奶蛙 卡通青蛙 图片",
                    "_relevance_query": "给我一张奶蛙照片",
                }
            )

        self.assertIn("https://cdn.example.test/milk-frog.jpg", result)
        self.assertNotIn("cartoon-frog.jpg", result)

    def test_web_image_search_keeps_direct_links_when_automatic_check_fails(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/good-frog.jpg",
            },
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/blocked-frog.jpg",
            },
        ]

        def verify(args):
            if args["url"].endswith("good-frog.jpg"):
                return "图片链接可访问。\n媒体类型：image/jpeg"
            return "网页读取失败：HTTPError: 403"

        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute", side_effect=verify
        ):
            result = tool.execute(
                {
                    "query": "奶蛙照片",
                    "_relevance_query": "给我一张奶蛙照片",
                }
            )

        self.assertIn("good-frog.jpg", result)
        self.assertIn("blocked-frog.jpg", result)
        self.assertIn("自动验证未通过或受站点限制", result)
        self.assertIn("链接仍按搜索源原样提供", result)

    def test_web_image_search_filters_links_confirmed_not_to_be_images(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "奶蛙照片",
                "image": "https://cdn.example.test/not-an-image",
            }
        ]
        with patch("ddgs.DDGS", return_value=ddgs_client), patch(
            "tools.web_fetch.WebFetchTool.execute",
            return_value="不支持的内容类型：text/html",
        ):
            result = tool.execute(
                {
                    "query": "奶蛙照片",
                    "_relevance_query": "给我一张奶蛙照片",
                }
            )

        self.assertNotIn("not-an-image", result)
        self.assertIn("自动检查确认链接不是可用的公开图片", result)

    def test_web_image_search_does_not_return_unrelated_only_results(self):
        tool = WebImageSearchTool()
        ddgs_client = MagicMock()
        ddgs_client.__enter__.return_value = ddgs_client
        ddgs_client.images.return_value = [
            {
                "title": "普通卡通青蛙",
                "image": "https://cdn.example.test/cartoon-frog.jpg",
            }
        ]
        with patch("ddgs.DDGS", return_value=ddgs_client):
            result = tool.execute(
                {
                    "query": "奶蛙照片",
                    "_relevance_query": "给我一张奶蛙照片",
                }
            )

        self.assertIn("没有找到与“奶蛙”匹配", result)
        self.assertNotIn("cartoon-frog.jpg", result)
        self.assertIn("不是已验证的图片直链", result)

    def test_web_image_search_returns_search_page_if_all_providers_fail(self):
        tool = WebImageSearchTool()
        with patch(
            "ddgs.DDGS",
            side_effect=TimeoutError("provider timeout"),
        ):
            result = tool.execute({"query": "奶蛙照片"})

        self.assertIn(
            "https://www.bing.com/images/search?q=%E5%A5%B6%E8%9B%99%E7%85%A7%E7%89%87",
            result,
        )
        self.assertIn("不是已验证的图片直链", result)

    def test_web_fetch_extracts_visible_text(self):
        parser = _TextExtractor()
        parser.feed(
            "<html><head><title>示例标题</title>"
            "<style>.x{}</style></head><body>"
            "<script>alert('x')</script><h1>公开正文</h1>"
            '<img src="../frog.jpg" alt="奶蛙">'
            '<img data-src="javascript:alert(1)" alt="bad">'
            "<p>第二段</p></body></html>"
        )
        title = " ".join("".join(parser.title_parts).split())
        text = " ".join("".join(parser.parts).split())
        self.assertEqual(title, "示例标题")
        self.assertIn("公开正文", text)
        self.assertNotIn("alert", text)
        image_links = _format_image_links(
            "https://example.test/articles/page.html", parser.image_links
        )
        self.assertIn("（奶蛙） https://example.test/frog.jpg", image_links)
        self.assertNotIn("javascript:", image_links)

    def test_web_fetch_validates_url(self):
        tool = WebFetchTool()
        self.assertIn("仅支持有效的 HTTP(S) 地址", tool.execute({"url": "not-a-url"}))
        self.assertTrue(tool.is_error_result("网页读取失败：TimeoutError"))

    def test_pinned_https_handler_builds_connection_without_extra_kwargs(self):
        handler = _PinnedHTTPSHandler()
        request = SimpleNamespace(full_url="https://example.com")
        with patch(
            "tools.web_fetch._validate_public_url", return_value=["93.184.216.34"]
        ), patch.object(handler, "do_open", return_value="ok") as do_open:
            self.assertEqual(handler.https_open(request), "ok")
            factory = do_open.call_args.args[0]
            connection = factory("example.com", timeout=1)

        self.assertIsInstance(connection, _PinnedHTTPSConnection)
        self.assertEqual(connection.address, "93.184.216.34")
        self.assertIs(connection._context, handler._context)

    def test_web_fetch_blocks_local_addresses_without_connecting(self):
        with patch("tools.fetcher.build_opener") as build_opener:
            result = WebFetchTool().execute({"url": "http://127.0.0.1/"})
        self.assertIn("不能读取本机或内网地址", result)
        build_opener.assert_not_called()

    def test_web_fetch_rejects_redirects_to_local_addresses(self):
        with self.assertRaisesRegex(ValueError, "不能读取本机或内网地址"):
            _PublicRedirectHandler().redirect_request(
                None, None, 302, "Found", {}, "http://127.0.0.1/private"
            )

    def test_web_fetch_reports_invalid_timeout_configuration(self):
        with patch.dict(os.environ, {"WEB_FETCH_TIMEOUT": "invalid"}):
            with patch(
                "tools.fetcher.socket.getaddrinfo",
                return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))
                ],
            ):
                result = WebFetchTool().execute({"url": "http://example.test/"})
        self.assertEqual(
            result,
            "配置错误：WEB_FETCH_TIMEOUT 必须是整数秒数。",
        )

    def test_web_fetch_limits_response_size(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "text/html; charset=utf-8"

            def geturl(self):
                return getattr(self, "url", "http://example.test/")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                self.requested_size = size
                return b"<title>large</title><p>text</p>" + b" " * MAX_RESPONSE_BYTES

        class FakeOpener:
            def __init__(self):
                self.response = FakeResponse()

            def open(self, request, timeout):
                return self.response

        opener = FakeOpener()
        with patch(
            "tools.fetcher.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))
            ],
        ), patch("tools.fetcher.build_opener", return_value=opener):
            result = WebFetchTool().execute({"url": "http://example.test/"})
        self.assertEqual(opener.response.requested_size, 5 * 1024 * 1024 + 1)
        self.assertIn("超过读取上限", result)

    def test_web_fetch_checks_image_direct_link_without_visual_claims(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "image/jpeg"
                self.read_size = None

            def geturl(self):
                return getattr(self, "url", "http://example.test/")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                self.read_size = size
                return b"jpeg-data"

        class FakeOpener:
            def __init__(self):
                self.response = FakeResponse()

            def open(self, request, timeout):
                return self.response

        opener = FakeOpener()
        with patch(
            "tools.fetcher.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.fetcher.build_opener", return_value=opener):
            result = WebFetchTool().execute(
                {"url": "https://images.example.test/frog.jpg"}
            )

        self.assertEqual(opener.response.read_size, 5 * 1024 * 1024 + 1)
        self.assertIn("图片资源可访问", result)
        self.assertIn("媒体类型：image/jpeg", result)
        self.assertIn("不进行视觉内容识别", result)

    def test_web_fetch_check_only_reads_a_single_byte_with_range_request(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "image/png"
                self.read_size = None

            def geturl(self):
                return getattr(self, "url", "http://example.test/")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                self.read_size = size
                return b"\x89"

        class FakeOpener:
            def __init__(self):
                self.response = FakeResponse()

            def open(self, request, timeout):
                self.request = request
                return self.response

        opener = FakeOpener()
        with patch(
            "tools.fetcher.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.fetcher.build_opener", return_value=opener):
            result = WebFetchTool().execute(
                {
                    "url": "https://images.example.test/frog.png",
                    "check_only": True,
                }
            )

        self.assertEqual(opener.request.get_header("Range"), "bytes=0-0")
        self.assertIn("图片链接可访问", result)

        opener.response.read = Mock(return_value=b"")
        with patch(
            "tools.fetcher.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.fetcher.build_opener", return_value=opener):
            empty_result = WebFetchTool().execute(
                {
                    "url": "https://images.example.test/empty.png",
                    "check_only": True,
                }
            )
        self.assertIn("图片链接不可用：服务器返回空图片内容", empty_result)

    def test_session_persists_and_reloads_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            registry = ToolRegistry()
            loop = AgentLoop(FinalLLM(), registry, [], session_path=path)
            answer = loop.run("你好")

            self.assertEqual(answer, "测试回答")
            with open(path, "r", encoding="utf-8") as handle:
                records = [json.loads(line) for line in handle.read().splitlines()]
            self.assertEqual(records[0]["role"], "user")
            self.assertEqual(records[0]["content"], "你好")
            self.assertEqual(records[-1]["role"], "assistant")

            reloaded = AgentLoop(FinalLLM(), registry, [], session_path=path)
            roles = [message["role"] for message in reloaded.messages]
            self.assertIn("user", roles)
            self.assertIn("assistant", roles)

    def test_clear_session_resets_memory_and_persistent_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            registry = ToolRegistry()
            loop = AgentLoop(FinalLLM(), registry, [], session_path=path)
            loop.run("旧对话")

            loop.clear_session()

            self.assertEqual(
                loop.messages,
                [{"role": "system", "content": AgentLoop.SYSTEM_PROMPT}],
            )
            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "")

    def test_agent_injects_current_date_and_weekday(self):
        note = AgentLoop._current_time_note(
            datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
        )
        self.assertIn("2026-12-08", note)
        self.assertIn("星期二", note)
        self.assertIn("UTC+00:00", note)
        self.assertIn("不要调用搜索工具", note)

        class RecordingLLM:
            def __init__(self):
                self.messages = None

            def chat(self, messages, tools):
                self.messages = messages
                return SimpleNamespace(
                    role="assistant", content="今天是星期二", tool_calls=None
                )

        llm = RecordingLLM()
        loop = AgentLoop(llm, ToolRegistry(), [])
        loop.run("今天星期几")

        self.assertEqual(llm.messages[0]["role"], "system")
        self.assertIn("当前系统时间：", llm.messages[0]["content"])

    def test_load_history_reports_invalid_json_after_event_callback_is_attached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{invalid json}\n")
            loop = AgentLoop(FinalLLM(), ToolRegistry(), [], session_path=path)
            events = []

            loop.set_on_event(lambda event, data: events.append((event, data)))

        self.assertEqual(events[0][0], "session_error")
        self.assertIn("1", events[0][1]["error"])

    def test_invalid_tool_json_is_reported_and_does_not_execute(self):
        llm = ToolCallLLM("null")
        registry = ToolRegistry()
        tool = SampleTool()
        registry.register(tool)
        events = []
        loop = AgentLoop(llm, registry, [tool], on_event=lambda event, data: events.append(event))

        self.assertEqual(loop.run("执行工具"), "处理完成")
        self.assertIn("tool_error", events)
        self.assertEqual(
            [message["role"] for message in loop.messages].count("tool"),
            1,
        )

    def test_benchmark_limits_tool_calls_and_returns_final_answer(self):
        class MultipleToolCalls:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools):
                self.calls += 1
                if self.calls == 1:
                    calls = [
                        SimpleNamespace(
                            id=f"call-{index}",
                            function=SimpleNamespace(name="sample", arguments="{}"),
                        )
                        for index in range(3)
                    ]
                    return SimpleNamespace(
                        role="assistant", content=None, tool_calls=calls
                    )
                return SimpleNamespace(
                    role="assistant", content="基于搜索结果的回答", tool_calls=None
                )

        tool = SampleTool()
        tool.execute = Mock(return_value="工具结果")
        registry = ToolRegistry()
        registry.register(tool)
        with patch.dict(
            os.environ,
            {"PURRFORGE_BENCHMARK": "1", "AGENT_MAX_ROUNDS": "3"},
            clear=True,
        ):
            loop = AgentLoop(MultipleToolCalls(), registry, [tool])
            answer = loop.run("测试基准限流")

        self.assertEqual(answer, "基于搜索结果的回答")
        self.assertEqual(tool.execute.call_count, 1)
        tool_messages = [message for message in loop.messages if message["role"] == "tool"]
        self.assertEqual(len(tool_messages), 3)
        self.assertIn("工具调用上限", tool_messages[-1]["content"])

    def test_preset_cannot_execute_registered_but_disabled_tool(self):
        llm = ToolCallLLM("{}")
        registry = ToolRegistry()
        tool = SampleTool()
        tool.execute = Mock(return_value="不应执行")
        registry.register(tool)
        loop = AgentLoop(llm, registry, [])

        self.assertEqual(loop.run("执行工具"), "处理完成")
        tool.execute.assert_not_called()
        self.assertIn("未在当前预设中启用", loop.messages[-2]["content"])

    def test_image_search_request_always_runs_fresh_tool_search(self):
        result = (
            "图片搜索结果（请优先使用图片直链，来源页面可用于核对）：\n"
            "- 奶蛙照片\n"
            "  图片直链：https://images.example.test/milk-frog.jpg\n"
            "  来源页面：https://example.test/milk-frog"
        )

        class NoModelCall:
            def chat(self, messages, tools):
                raise AssertionError("image requests must run a fresh search directly")

        tool = WebImageSearchTool()
        tool.execute = Mock(return_value=result)
        registry = ToolRegistry()
        registry.register(tool)
        loop = AgentLoop(NoModelCall(), registry, [tool])
        loop.messages.append(
            {"role": "assistant", "content": "旧会话曾报告图片搜索无结果。"}
        )

        answer = loop.run("给我一张奶蛙照片")

        self.assertEqual(answer, result)
        self.assertEqual(loop.messages[-1]["content"], result)
        self.assertNotIn("invented.example.test", answer)
        self.assertEqual(
            loop.messages[-3]["tool_calls"][0]["function"]["name"],
            "web-image-search",
        )
        tool.execute.assert_called_once_with(
            {
                "query": "给我一张奶蛙照片",
                "_relevance_query": "给我一张奶蛙照片",
            }
        )

    def test_image_search_detection_ignores_image_description_questions(self):
        self.assertTrue(requires_image_search("奶蛙照片"))
        self.assertTrue(requires_image_search("要奶蛙照片"))
        self.assertFalse(requires_image_search("这张照片里有什么？"))

    def test_web_search_receives_original_question_for_freshness_routing(self):
        user_query = "罗翔说刑法 B站有多少粉丝"

        class SearchLLM:
            def __init__(self):
                self.called = False

            def chat(self, messages, tools):
                if not self.called:
                    self.called = True
                    call = SimpleNamespace(
                        id="search-call",
                        function=SimpleNamespace(
                            name="web-search",
                            arguments=(
                                '{"query":"罗翔说刑法 B站 粉丝数 2026",'
                                '"topic":"news","time_range":"month"}'
                            ),
                        ),
                    )
                    return SimpleNamespace(
                        role="assistant", content=None, tool_calls=[call]
                    )
                return SimpleNamespace(
                    role="assistant", content="搜索完成", tool_calls=None
                )

        tool = WebSearchTool()
        tool.execute = Mock(return_value="搜索结果")
        registry = ToolRegistry()
        registry.register(tool)
        loop = AgentLoop(SearchLLM(), registry, [tool])

        self.assertEqual(loop.run(user_query), "搜索完成")
        tool.execute.assert_called_once_with(
            {
                "query": "罗翔说刑法 B站 粉丝数 2026",
                "topic": "news",
                "time_range": "month",
                "_freshness_query": user_query,
                "_intent_query": user_query,
            }
        )

    def test_current_data_turn_excludes_stale_session_context(self):
        user_query = "罗翔说刑法 B站有多少粉丝"
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {"role": "assistant", "content": "旧数据：3215.7万粉"}
                    )
                    + "\n"
                )

            class CurrentDataLLM:
                def __init__(self):
                    self.calls = 0

                def chat(self, messages, tools):
                    self.calls += 1
                    transcript = json.dumps(messages, ensure_ascii=False)
                    if self.calls == 1:
                        if "3215.7万" in transcript:
                            raise AssertionError("stale session data leaked")
                        call = SimpleNamespace(
                            id="profile-call",
                            function=SimpleNamespace(
                                name="web-fetch",
                                arguments='{"url":"https://space.bilibili.com/517327498"}',
                            ),
                        )
                        return SimpleNamespace(
                            role="assistant", content=None, tool_calls=[call]
                        )
                    if "3215.7万" in transcript:
                        raise AssertionError("stale session data leaked")
                    if "32,178,919" not in transcript:
                        raise AssertionError("official current result missing")
                    return SimpleNamespace(
                        role="assistant",
                        content="当前粉丝数已核实",
                        tool_calls=None,
                    )

            fetch_tool = WebFetchTool()
            fetch_tool.execute = Mock(
                return_value="B站账号 UID 517327498 当前粉丝数：32,178,919"
            )
            registry = ToolRegistry()
            registry.register(fetch_tool)
            loop = AgentLoop(
                CurrentDataLLM(), registry, [fetch_tool], session_path=path
            )

            self.assertEqual(loop.run(user_query), "当前粉丝数已核实")

    def test_web_fetch_uses_official_bilibili_stats_for_profile_url(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "application/json"

            def geturl(self):
                return getattr(self, "url", "http://example.test/")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                self.requested_size = size
                return (
                    b'{"code":0,"data":{"mid":517327498,"follower":32178919}}'
                )

        class FakeOpener:
            def __init__(self):
                self.response = FakeResponse()

            def open(self, request, timeout):
                self.request = request
                return self.response

        opener = FakeOpener()
        with patch(
            "tools.web_fetch.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.web_fetch.build_opener", return_value=opener):
            result = WebFetchTool().execute(
                {"url": "https://space.bilibili.com/517327498"}
            )

        self.assertIn("当前粉丝数：32,178,919", result)
        self.assertIn("Bilibili 官方关系统计接口", result)
        self.assertIn("查询时间：", result)
        self.assertIn(
            "https://api.bilibili.com/x/relation/stat?vmid=517327498",
            opener.request.full_url,
        )

    def test_cancelled_tool_calls_leave_valid_history_for_next_turn(self):
        class MultiCallLLM:
            def __init__(self):
                self.called = False

            def chat(self, messages, tools):
                if self.called:
                    return SimpleNamespace(
                        role="assistant", content="继续完成", tool_calls=None
                    )
                self.called = True
                calls = [
                    SimpleNamespace(
                        id=f"call-{index}",
                        function=SimpleNamespace(name="sample", arguments="{}"),
                    )
                    for index in range(2)
                ]
                return SimpleNamespace(
                    role="assistant", content=None, tool_calls=calls
                )

        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/session.jsonl"
            registry = ToolRegistry()
            tool = SampleTool()
            tool.execute = Mock(side_effect=KeyboardInterrupt)
            registry.register(tool)
            loop = AgentLoop(
                MultiCallLLM(), registry, [tool], session_path=path
            )

            with self.assertRaises(KeyboardInterrupt):
                loop.run("执行工具")

            tool_messages = [
                message for message in loop.messages if message["role"] == "tool"
            ]
            self.assertEqual(
                [message["tool_call_id"] for message in tool_messages],
                ["call-0", "call-1"],
            )
            self.assertIn("未执行", tool_messages[1]["content"])

            reloaded = AgentLoop(FinalLLM(), registry, [tool], session_path=path)
            self.assertEqual(reloaded.run("继续"), "测试回答")

    def test_tui_history_and_help_commands(self):
        loop = SimpleNamespace(
            messages=[
                {"role": "user", "content": "问题"},
                {"role": "assistant", "content": "回答"},
            ]
        )
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._handle_command("/help")
            app._handle_command("/history")

        rendered = StringIO()
        test_console = Console(file=rendered, width=80, force_terminal=False)
        for call in mocked_console.print.call_args_list:
            test_console.print(call.args[0])
        printed = rendered.getvalue()
        self.assertIn("/clear", printed)
        self.assertIn("提问", printed)
        self.assertIn("问题", printed)
        self.assertIn("Agent", printed)
        self.assertIn("回答", printed)
        self.assertNotIn("你 ›", printed)

    def test_tui_banner_uses_inline_image_with_emoji_fallback(self):
        for term_program, expected in (
            (
                "vscode",
                "\x1b]1337;File=inline=1;width=20;height=10;preserveAspectRatio=1:",
            ),
            ("unknown-terminal", "🐱"),
        ):
            with self.subTest(term_program=term_program):
                rendered = StringIO()
                test_console = Console(file=rendered, width=80, force_terminal=True)
                with patch("tui.app.PromptSession"), patch(
                    "tui.app.console", test_console
                ), patch.dict(
                    os.environ,
                    {"TERM": "xterm-256color", "TERM_PROGRAM": term_program},
                    clear=True,
                ):
                    TuiApp(SimpleNamespace(tools=[]), "test-model").banner()

                self.assertIn(expected, rendered.getvalue())
                self.assertIn("🐱", rendered.getvalue())
                if term_program == "vscode":
                    self.assertIn("\x1b[u\x1b[22C", rendered.getvalue())

    def test_tui_tool_events_render_named_progress_and_errors(self):
        loop = SimpleNamespace(tools=[])
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._on_event(
                "tool_call",
                {"name": "web-search", "args": {"query": "最近热梗"}},
            )
            app._on_event(
                "tool_error",
                {"name": "web-search", "error": "搜索超时"},
            )
            app._on_event(
                "tool_result",
                {"name": "web-search", "elapsed_ms": 1200},
            )
            app._on_event(
                "tool_call",
                {"name": "web-fetch", "args": {"url": "https://example.test"}},
            )
            app._on_event(
                "tool_result",
                {"name": "web-fetch", "elapsed_ms": 300},
            )
            app._render_tool_events()

        rendered = StringIO()
        test_console = Console(file=rendered, width=80, force_terminal=False)
        for call in mocked_console.print.call_args_list:
            test_console.print(call.args[0])
        output = rendered.getvalue()
        self.assertIn("网页搜索", output)
        self.assertIn("web-search", output)
        self.assertIn("搜索超时", output)
        self.assertIn("有错误 · 1200 ms", output)
        self.assertIn("网页读取", output)
        self.assertIn("web-fetch", output)
        self.assertEqual(mocked_console.print.call_count, 1)

    def test_tui_clear_command_handles_persistence_error(self):
        loop = SimpleNamespace(clear_session=Mock(side_effect=OSError("disk full")))
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._handle_command("/clear")

        loop.clear_session.assert_called_once()
        rendered = StringIO()
        Console(file=rendered, width=80, force_terminal=False).print(
            mocked_console.print.call_args.args[0]
        )
        self.assertIn("清空会话失败", rendered.getvalue())

    def test_tui_rejects_command_arguments(self):
        loop = SimpleNamespace(messages=[])
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._handle_command("/clear extra")

        self.assertIn("不接受参数", str(mocked_console.print.call_args.args[0]))


class BaikeEntityChainTests(unittest.TestCase):
    def test_noun_form_variants_strip_verb_prefix(self):
        self.assertIn("握力理论", noun_form_variants("练握力"))

    def test_noun_form_variants_dedupe(self):
        forms = noun_form_variants("喝大水")
        self.assertEqual(forms, list(dict.fromkeys(forms)))

    def test_extract_proposer_from_phrase(self):
        text = "2026年8月29日，博主测试人物发布视频，提出握力理论。"
        self.assertEqual(extract_proposer(text), "测试人物")

    def test_extract_proposer_uses_inner_link(self):
        text = '该说法由<a href="/item/测试人物Alan/55573864">测试人物</a>提出'
        from tools.web_baike import _strip_html
        clean, links = _strip_html(text)
        self.assertEqual(extract_proposer(clean, links), "测试人物Alan")

    def test_extract_proposer_skips_theory_word(self):
        text = "大水理论由网友提出并传播"
        self.assertNotEqual(extract_proposer(text), "理论")

    def test_extract_education_abroad(self):
        self.assertIn("留美", extract_education("测试人物Alan，留美八年的高材生，B站UP主") or "")

    def test_extract_education_degree(self):
        self.assertIn("硕士", extract_education("毕业于北京大学，获硕士") or "")

    def test_theory_rank_prefers_title_with_theory(self):
        self.assertLess(
            _theory_rank({"title": "握力理论", "desc": "网络流行语"}),
            _theory_rank({"title": "练握力", "desc": "网络流行梗"}),
        )


if __name__ == "__main__":
    unittest.main()
