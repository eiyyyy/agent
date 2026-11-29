import json
import os
import socket
import tempfile
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.agent_loop import AgentLoop
from core.registry import ToolRegistry
from core.tool_base import Tool
from tools.web_fetch import (
    MAX_RESPONSE_BYTES,
    WebFetchTool,
    _PublicRedirectHandler,
    _TextExtractor,
)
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

        ddg_rows.assert_called_once_with("example", "all")
        tavily_rows.assert_not_called()
        self.assertIn("https://example.test/result", result)

    def test_web_search_rejects_unknown_backend_configuration(self):
        tool = WebSearchTool()
        with patch.dict(os.environ, {"SEARCH_BACKEND": "unknown"}):
            result = tool.execute({"query": "example"})

        self.assertIn("SEARCH_BACKEND 仅支持 multi、ddg 或 tavily", result)
        self.assertTrue(tool.is_error_result(result))

    def test_web_fetch_extracts_visible_text(self):
        parser = _TextExtractor()
        parser.feed(
            "<html><head><title>示例标题</title>"
            "<style>.x{}</style></head><body>"
            "<script>alert('x')</script><h1>公开正文</h1>"
            "<p>第二段</p></body></html>"
        )
        title = " ".join("".join(parser.title_parts).split())
        text = " ".join("".join(parser.parts).split())
        self.assertEqual(title, "示例标题")
        self.assertIn("公开正文", text)
        self.assertNotIn("alert", text)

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
