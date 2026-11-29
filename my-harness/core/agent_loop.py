import json
import os
import time
from pathlib import Path
from typing import Callable, List, Optional

from core.registry import ToolRegistry
from core.tool_base import Tool

# 事件回调：把工具调用/完成事件抛给 TUI 渲染
EventCallback = Callable[[str, dict], None]


class AgentLoop:
    """Agent 循环：对应 dsh 的 agent-loop，负责模型请求、工具执行与结果回填。"""

    SYSTEM_PROMPT = (
        "你是一个终端助手。需要实时或公开信息时，优先调用 web-search 工具；"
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
        schemas = self.registry.schemas(self.tools)
        enabled_tools = {tool.name: tool for tool in self.tools}
        try:
            max_rounds = int(os.getenv("AGENT_MAX_ROUNDS", "8"))
        except ValueError as exc:
            raise RuntimeError("AGENT_MAX_ROUNDS 必须是整数。") from exc
        max_rounds = max(1, max_rounds)

        for _ in range(max_rounds):
            msg = self.llm.chat(self.messages, schemas)
            message = self._message_to_dict(msg)
            self.messages.append(message)
            self._persist(message)

            # 模型不再调用工具，本轮结束，文本即最终回复
            if not msg.tool_calls:
                answer = msg.content or "（无内容回复）"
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
                            result = tool.execute(args)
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

                # 工具结果回填进历史，供下一轮模型读取
                tool_message = {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": name,
                    "content": result,
                }
                self.messages.append(tool_message)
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
                        self._persist(pending_message)
                    raise KeyboardInterrupt

        answer = "本轮模型与工具交互轮数已达上限，已停止继续执行。"
        final_message = {"role": "assistant", "content": answer}
        self.messages.append(final_message)
        self._persist(final_message)
        return answer
