import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import Message
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from core.agent_loop import AgentLoop
from core.registry import ToolRegistry
from core.tool_base import Tool
from rich.console import Console
from rich.markdown import Markdown
from tools.web_fetch import (
    MAX_RESPONSE_BYTES,
    WebFetchTool,
    _PublicRedirectHandler,
    _TextExtractor,
    _format_image_links,
)
from tools.web_image_search import WebImageSearchTool
from tools.web_search import WebSearchTool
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

        ddg_rows.assert_called_once_with("example", "all", None)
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
                    "published_date": "2026-11-29",
                }
            ],
        ) as ddg_rows:
            result = tool.execute({"query": "最近的网络热梗"})

        ddg_rows.assert_called_once_with("最近的网络热梗", "all", "week")
        self.assertIn("搜索范围：news / 最近week", result)
        self.assertIn("发布：2026-11-29", result)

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

        multi.assert_called_once_with(
            "罗翔说刑法 B站 粉丝数 最新",
            "news",
            "day",
            True,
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

        ddg_rows.assert_called_once_with(query, "all", "day")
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

        client.search.assert_called_once_with(
            query="今天流行什么梗",
            max_results=8,
            search_depth="advanced",
            topic="news",
            time_range="week",
            timeout=12,
            country="China",
            language="zh",
        )
        self.assertIn("搜索范围：news / 最近week", result)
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

        self.assertIn("SEARCH_BACKEND 仅支持 multi、ddg 或 tavily", result)
        self.assertTrue(tool.is_error_result(result))

    def test_web_image_search_returns_direct_and_source_links(self):
        tool = WebImageSearchTool()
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
                    "_relevance_query": "给我一张奶蛙照片",
                }
            )

        self.assertEqual(ddgs_client.images.call_count, 2)
        self.assertCountEqual(
            [call.kwargs["backend"] for call in ddgs_client.images.call_args_list],
            ["duckduckgo", "bing"],
        )
        for call in ddgs_client.images.call_args_list:
            self.assertEqual(call.args[0], "奶蛙照片")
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
        verify_link.assert_called_once_with(
            {
                "url": "https://cdn.example.test/frog.jpg",
                "check_only": True,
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

    def test_web_image_search_filters_unreachable_image_links(self):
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
        self.assertNotIn("blocked-frog.jpg", result)
        self.assertIn("已过滤 1 个无法访问", result)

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

    def test_web_fetch_blocks_local_addresses_without_connecting(self):
        with patch("tools.web_fetch.build_opener") as build_opener:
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
                "tools.web_fetch.socket.getaddrinfo",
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
            "tools.web_fetch.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))
            ],
        ), patch("tools.web_fetch.build_opener", return_value=opener):
            result = WebFetchTool().execute({"url": "http://example.test/"})
        self.assertEqual(opener.response.requested_size, MAX_RESPONSE_BYTES + 1)
        self.assertIn("超过读取上限", result)

    def test_web_fetch_checks_image_direct_link_without_visual_claims(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "image/jpeg"
                self.read_size = None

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
            "tools.web_fetch.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.web_fetch.build_opener", return_value=opener):
            result = WebFetchTool().execute(
                {"url": "https://images.example.test/frog.jpg"}
            )

        self.assertEqual(opener.response.read_size, MAX_RESPONSE_BYTES + 1)
        self.assertIn("图片资源可访问", result)
        self.assertIn("媒体类型：image/jpeg", result)
        self.assertIn("不进行视觉内容识别", result)

    def test_web_fetch_check_only_reads_a_single_byte_with_range_request(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "image/png"
                self.read_size = None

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
            "tools.web_fetch.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.web_fetch.build_opener", return_value=opener):
            result = WebFetchTool().execute(
                {
                    "url": "https://images.example.test/frog.png",
                    "check_only": True,
                }
            )

        self.assertEqual(opener.response.read_size, 1)
        self.assertEqual(opener.request.get_header("Range"), "bytes=0-0")
        self.assertIn("图片链接可访问", result)

        opener.response.read = Mock(return_value=b"")
        with patch(
            "tools.web_fetch.socket.getaddrinfo",
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
            ],
        ), patch("tools.web_fetch.build_opener", return_value=opener):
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

    def test_image_search_reply_uses_tool_output_not_model_generated_links(self):
        result = (
            "图片搜索结果（请优先使用图片直链，来源页面可用于核对）：\n"
            "- 奶蛙照片\n"
            "  图片直链：https://images.example.test/milk-frog.jpg\n"
            "  来源页面：https://example.test/milk-frog"
        )

        class ImageSearchLLM:
            def __init__(self):
                self.called = False
                self.calls = 0

            def chat(self, messages, tools):
                self.calls += 1
                if not self.called:
                    self.called = True
                    self.assert_image_tool_enabled(tools)
                    call = SimpleNamespace(
                        id="image-call",
                        function=SimpleNamespace(
                            name="web-image-search",
                            arguments='{"query":"奶蛙照片"}',
                        ),
                    )
                    return SimpleNamespace(
                        role="assistant", content=None, tool_calls=[call]
                    )
                return SimpleNamespace(
                    role="assistant",
                    content="https://invented.example.test/fake.jpg",
                    tool_calls=None,
                )

            @staticmethod
            def assert_image_tool_enabled(tools):
                names = [item["function"]["name"] for item in tools]
                if "web-image-search" not in names:
                    raise AssertionError("image search tool was not provided to the LLM")

        tool = WebImageSearchTool()
        tool.execute = Mock(return_value=result)
        registry = ToolRegistry()
        registry.register(tool)
        loop = AgentLoop(ImageSearchLLM(), registry, [tool])

        answer = loop.run("给我一张奶蛙照片")

        self.assertEqual(answer, result)
        self.assertEqual(loop.messages[-1]["content"], result)
        self.assertNotIn("invented.example.test", answer)
        self.assertEqual(loop.llm.calls, 1)
        tool.execute.assert_called_once_with(
            {
                "query": "奶蛙照片",
                "_relevance_query": "给我一张奶蛙照片",
            }
        )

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

        printed = "\n".join(
            str(call.args[0]) for call in mocked_console.print.call_args_list
        )
        self.assertIn("/clear", printed)
        self.assertIn("你: 问题", printed)
        self.assertIn("Agent: 回答", printed)

    def test_tui_clear_command_handles_persistence_error(self):
        loop = SimpleNamespace(clear_session=Mock(side_effect=OSError("disk full")))
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._handle_command("/clear")

        loop.clear_session.assert_called_once()
        self.assertIn("清空会话失败", str(mocked_console.print.call_args.args[0]))

    def test_tui_rejects_command_arguments(self):
        loop = SimpleNamespace(messages=[])
        with patch("tui.app.PromptSession"), patch("tui.app.console") as mocked_console:
            app = TuiApp(loop, "test-model")
            app._handle_command("/clear extra")

        self.assertIn("不接受参数", str(mocked_console.print.call_args.args[0]))


if __name__ == "__main__":
    unittest.main()
