import json
import os
import time
from pathlib import Path
from typing import Callable, List, Optional

from core.registry import ToolRegistry
from core.tool_base import Tool
from tools.web_search import requires_current_data

# 事件回调：把工具调用/完成事件抛给 TUI 渲染
EventCallback = Callable[[str, dict], None]


class AgentLoop:
    """Agent 循环：对应 dsh 的 agent-loop，负责模型请求、工具执行与结果回填。"""

    SYSTEM_PROMPT = (
        "你是一个终端助手。需要实时或公开信息时，优先调用 web-search 工具；"
        "涉及近期新闻、热搜或网络热梗时，搜索词应尽量具体，并使用新闻主题和近期时间范围；"
        "涉及粉丝数、价格、排名、播放量等动态数值时，必须查最近 24 小时结果，"
        "优先官方来源并注明发布时间；没有足够新且可核实的来源时，明确说无法确认，"
        "不得用旧统计冒充当前数据；询问 Bilibili 粉丝数时，找到账号 UID 后用 web-fetch "
        "读取主页对应的官方实时统计，不要用旧媒体文章替代；"
        "用户索要照片、图片或表情包时，使用 web-image-search，返回搜索到的图片直链和来源页，"
        "只能复述工具实际返回的图片链接，不能补造链接或声称已视觉识别图片；"
        "搜索词保留用户给出的具体名称，不能擅自泛化成相似类别；"
        "需要核对图片链接时可调用 web-fetch。"
        "回答基于搜索结果，注明来源要点。没有需要查的内容时直接回答。"
    )

    def __init__(
        self,
        llm,
        registry: ToolRegistry,
        tools: List[Tool],
        on_event: Optional[EventCallback] = None,
        session_path: Optional[str] = None,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.tools = tools
        self.on_event = on_event
        self._pending_events: list[tuple[str, dict]] = []
        self.session_path = Path(session_path).expanduser() if session_path else None
        self.messages: list[dict] = [{"role": "system", "content": self.SYSTEM_PROMPT}]
        self._load_history()

    def _load_history(self) -> None:
        if not self.session_path or not self.session_path.exists():
            return
        try:
            invalid_lines = []
            for line_number, line in enumerate(
                self.session_path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    invalid_lines.append(line_number)
                    continue
                if isinstance(message, dict) and message.get("role") in {
                    "user",
                    "assistant",
                    "tool",
                }:
                    self.messages.append(message)
                else:
                    invalid_lines.append(line_number)
            if invalid_lines:
                self._emit(
                    "session_error",
                    {
                        "path": str(self.session_path),
                        "error": "忽略了无法解析的记录行：" + ", ".join(map(str, invalid_lines)),
                    },
                )
        except OSError:
            self._emit("session_error", {"path": str(self.session_path)})

    def clear_session(self) -> None:
        if self.session_path:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            self.session_path.write_text("", encoding="utf-8")
        self.messages = [{"role": "system", "content": self.SYSTEM_PROMPT}]

    def _persist(self, message: dict) -> None:
        if not self.session_path:
            return
        try:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            with self.session_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(message, ensure_ascii=False) + "\n")
        except OSError as exc:
            self._emit("session_error", {"path": str(self.session_path), "error": str(exc)})

    def _emit(self, event: str, payload: dict) -> None:
        if self.on_event:
            self.on_event(event, payload)
        else:
            self._pending_events.append((event, payload))

    def set_on_event(self, callback: EventCallback) -> None:
        self.on_event = callback
        for event, payload in self._pending_events:
            callback(event, payload)
        self._pending_events.clear()

    @staticmethod
    def _message_to_dict(msg) -> dict:
        d: dict = {"role": msg.role, "content": msg.content}
        if msg.tool_calls:
            d["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ]
        return d

    def run(self, user_input: str) -> str:
        self.messages.append({"role": "user", "content": user_input})
        self._persist(self.messages[-1])
        turn_messages = [self.messages[-1]]
        current_data_turn = requires_current_data(user_input)
        schemas = self.registry.schemas(self.tools)
        enabled_tools = {tool.name: tool for tool in self.tools}
        try:
            max_rounds = int(os.getenv("AGENT_MAX_ROUNDS", "8"))
        except ValueError as exc:
            raise RuntimeError("AGENT_MAX_ROUNDS 必须是整数。") from exc
        max_rounds = max(1, max_rounds)
        image_search_result = None

        for _ in range(max_rounds):
            active_messages = (
                [self.messages[0], *turn_messages]
                if current_data_turn
                else self.messages
            )
            msg = self.llm.chat(active_messages, schemas)
            message = self._message_to_dict(msg)
            self.messages.append(message)
            turn_messages.append(message)
            self._persist(message)

            # 模型不再调用工具，本轮结束，文本即最终回复
            if not msg.tool_calls:
                answer = message["content"] or "（无内容回复）"
                return answer

            for call_index, call in enumerate(msg.tool_calls):
                name = call.function.name
                cancelled = False
                try:
                    args = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = None
                if not isinstance(args, dict):
                    result = "模型返回的工具参数必须是有效的 JSON 对象。"
                    self._emit("tool_error", {"name": name, "error": result})
                else:
                    self._emit("tool_call", {"name": name, "args": args})

                    tool = enabled_tools.get(name)
                    t0 = time.time()
                    if tool is None:
                        result = f"工具未在当前预设中启用或不存在：{name}"
                        self._emit("tool_error", {"name": name, "error": result})
                    else:
                        try:
                            tool_args = args
                            if name == "web-image-search":
                                tool_args = {**args, "_relevance_query": user_input}
                            elif name == "web-search":
                                tool_args = {**args, "_freshness_query": user_input}
                            result = tool.execute(tool_args)
                        except KeyboardInterrupt:
                            result = "工具执行已被用户取消。"
                            cancelled = True
                            self._emit("tool_error", {"name": name, "error": result})
                        except Exception as exc:
                            result = f"工具执行异常：{type(exc).__name__}: {exc}"
                            self._emit("tool_error", {"name": name, "error": result})
                        else:
                            if tool.is_error_result(result):
                                self._emit(
                                    "tool_error", {"name": name, "error": result}
                                )
                    elapsed = int((time.time() - t0) * 1000)
                    self._emit("tool_result", {"name": name, "elapsed_ms": elapsed})

                if name == "web-image-search":
                    if result.startswith("图片搜索结果（"):
                        image_search_result = result
                    elif image_search_result is None:
                        image_search_result = result

                # 工具结果回填进历史，供下一轮模型读取
                tool_message = {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": name,
                    "content": result,
                }
                self.messages.append(tool_message)
                turn_messages.append(tool_message)
                self._persist(tool_message)
                if cancelled:
                    for pending_call in msg.tool_calls[call_index + 1 :]:
                        pending_result = "因用户取消，本工具调用未执行。"
                        pending_name = pending_call.function.name
                        self._emit(
                            "tool_error",
                            {"name": pending_name, "error": pending_result},
                        )
                        pending_message = {
                            "role": "tool",
                            "tool_call_id": pending_call.id,
                            "name": pending_name,
                            "content": pending_result,
                        }
                        self.messages.append(pending_message)
                        turn_messages.append(pending_message)
                        self._persist(pending_message)
                    raise KeyboardInterrupt

            if image_search_result is not None:
                final_message = {
                    "role": "assistant",
                    "content": image_search_result,
                }
                self.messages.append(final_message)
                turn_messages.append(final_message)
                self._persist(final_message)
                return image_search_result

        answer = "本轮模型与工具交互轮数已达上限，已停止继续执行。"
        final_message = {"role": "assistant", "content": answer}
        self.messages.append(final_message)
        self._persist(final_message)
        return answer
