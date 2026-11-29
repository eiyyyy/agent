from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from core.agent_loop import AgentLoop

console = Console()


class TuiApp:
    """终端界面：输入框、工具调用轨迹、最终回复、底部状态栏。"""

    def __init__(self, loop: AgentLoop, model_label: str) -> None:
        self.loop = loop
        self.model_label = model_label
        self.session: PromptSession = PromptSession()

    def _on_event(self, event: str, payload: dict) -> None:
        if event == "tool_call":
            console.print(f"[yellow]● {payload['name']} {payload['args']}[/yellow]")
        elif event == "tool_result":
            console.print(
                f"[green]▸ {payload['name']} · {payload['elapsed_ms']} ms[/green]"
            )
        elif event == "session_error":
            console.print(
                Text(
                    f"会话记录异常：{payload['path']}"
                    f"{' · ' + payload['error'] if payload.get('error') else ''}",
                    style="red",
                )
            )
        elif event == "tool_error":
            console.print(
                Text(f"工具 {payload['name']} 出错：{payload['error']}", style="red")
            )

    def _handle_command(self, text: str) -> bool:
        parts = text.split(maxsplit=1)
        command = parts[0]
        if len(parts) > 1:
            console.print(
                Text(f"{command} 不接受参数。输入 /help 查看用法。\n", style="yellow")
            )
            return True
        if command == "/help":
            console.print(
                "可用命令：\n"
                "  /help     显示帮助\n"
                "  /history  显示最近对话\n"
                "  /clear    清空当前对话和本地会话记录\n"
                "  Ctrl+C    取消当前请求或退出\n"
            )
        elif command == "/history":
            entries = [
                message
                for message in self.loop.messages
                if message.get("role") in {"user", "assistant"}
                and not message.get("tool_calls")
            ][-20:]
            if not entries:
                console.print("当前会话还没有对话记录。\n")
            else:
                lines = []
                for message in entries:
                    role = "你" if message["role"] == "user" else "Agent"
                    content = str(message.get("content") or "").replace("\n", " ")
                    if len(content) > 300:
                        content = content[:297] + "..."
                    lines.append(f"{role}: {content}")
                console.print(Text("\n".join(lines)))
        elif command == "/clear":
            try:
                self.loop.clear_session()
            except OSError as exc:
                console.print(Text(f"清空会话失败：{exc}", style="red"))
            else:
                console.print("当前对话和本地会话记录已清空。\n")
        else:
            console.print(
                Text(f"未知命令：{command}。输入 /help 查看用法。\n", style="yellow")
            )
        return True

    def banner(self) -> None:
        console.print("[cyan]AGENT-HARNESS[/cyan]")
        console.print("/help 帮助 · /history 历史 · /clear 清空 · Ctrl+C 取消或退出\n")

    def run(self) -> None:
        self.banner()
        while True:
            try:
                with patch_stdout():
                    user_input = self.session.prompt("> ")
            except (KeyboardInterrupt, EOFError):
                console.print("\n再见。")
                break

            text = user_input.strip()
            if not text:
                continue
            if text.startswith("/"):
                self._handle_command(text)
                continue

            try:
                answer = self.loop.run(text)
            except KeyboardInterrupt:
                console.print("[yellow]已取消当前请求。[/yellow]\n")
                continue
            except Exception as exc:  # 网络 / Key 等异常不崩 TUI
                console.print(Text(f"出错：{exc}\n", style="red"))
                continue

            console.print(Markdown(answer))
            console.print(f"\n{self.model_label} · 就绪 · 待处理 0\n")
