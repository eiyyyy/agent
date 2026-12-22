import base64
import json
import os
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from rich.align import Align
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.status import Status
from rich.table import Table
from rich.text import Text

from core.agent_loop import AgentLoop

console = Console()

TOOL_LABELS = {
    "web-search": "网页搜索",
    "web-image-search": "图片搜索",
    "web-fetch": "网页读取",
}

PROMPT_STYLE = Style.from_dict({"prompt": "bold ansicyan"})


class TuiApp:
    """终端界面：会话面板、工具轨迹、最终回复和状态栏。"""

    _BANNER_IMAGE_COLUMNS = 20
    _BANNER_IMAGE_ROWS = 10
    _BANNER_IMAGE_GAP = 2
    _BANNER_PANEL_MIN_WIDTH = 42
    _BANNER_PANEL_MAX_WIDTH = 72

    def __init__(self, loop: AgentLoop, model_label: str) -> None:
        self.loop = loop
        self.model_label = model_label
        self.session: PromptSession = PromptSession(style=PROMPT_STYLE)
        self.enabled_tool_count = len(getattr(loop, "tools", []))
        self._active_status: Status | None = None
        self._tool_errors: set[str] = set()
        self._tool_events: list[tuple[str, dict]] = []

    @staticmethod
    def _tool_label(name: str) -> str:
        label = TOOL_LABELS.get(name)
        return f"{label} ({name})" if label else name

    def _on_event(self, event: str, payload: dict) -> None:
        if event == "tool_call":
            name = payload["name"]
            self._tool_errors.discard(name)
            self._tool_events.append((event, payload))
            if self._active_status:
                self._active_status.update(f"正在{self._tool_label(name)}…")
        elif event == "tool_result":
            self._tool_events.append((event, payload))
            if self._active_status:
                self._active_status.update("正在整理回复…")
        elif event == "session_error":
            console.print(
                Panel(
                    Text(
                        f"{payload['path']}"
                        f"{' · ' + payload['error'] if payload.get('error') else ''}",
                        style="red",
                    ),
                    title="[bold red]会话记录异常[/bold red]",
                    border_style="red",
                )
            )
        elif event == "tool_error":
            self._tool_errors.add(payload["name"])
            self._tool_events.append((event, payload))

    def _render_tool_events(self) -> None:
        if not self._tool_events:
            return

        content = Text()
        has_errors = False
        for event, payload in self._tool_events:
            name = payload["name"]
            label = self._tool_label(name)
            if event == "tool_call":
                args = json.dumps(payload.get("args", {}), ensure_ascii=False)
                if len(args) > 180:
                    args = args[:177] + "..."
                content.append(f"↗ {label}  ", style="bold cyan")
                content.append(f"{args}\n", style="dim")
            elif event == "tool_error":
                has_errors = True
                content.append(f"   × {payload['error']}\n", style="red")
            elif event == "tool_result":
                if name in self._tool_errors:
                    has_errors = True
                    content.append(
                        f"   × {label} · 有错误 · {payload['elapsed_ms']} ms\n",
                        style="bold red",
                    )
                    self._tool_errors.discard(name)
                else:
                    content.append(
                        f"   ✓ {label} · {payload['elapsed_ms']} ms\n",
                        style="bold green",
                    )

        content.rstrip()
        console.print(
            Panel(
                content,
                title=f"[bold {'red' if has_errors else 'cyan'}]工具过程[/bold {'red' if has_errors else 'cyan'}]",
                border_style="red" if has_errors else "cyan",
                padding=(0, 1),
            )
        )
        self._tool_events.clear()

    def _handle_command(self, text: str) -> bool:
        parts = text.split(maxsplit=1)
        command = parts[0]
        if len(parts) > 1:
            console.print(
                Text(f"{command} 不接受参数。输入 /help 查看用法。\n", style="yellow")
            )
            return True
        if command == "/help":
            help_text = Text(
                "/help     显示帮助\n"
                "/history  显示最近对话\n"
                "/clear    清空当前对话和本地会话记录\n"
                "Ctrl+C    取消当前请求或退出",
                style="white",
            )
            console.print(
                Panel(
                    help_text,
                    title="[bold cyan]命令[/bold cyan]",
                    border_style="cyan",
                    padding=(0, 1),
                )
            )
        elif command == "/history":
            entries = [
                message
                for message in self.loop.messages
                if message.get("role") in {"user", "assistant"}
                and not message.get("tool_calls")
            ][-20:]
            if not entries:
                console.print("当前会话还没有对话记录。\n", style="dim")
            else:
                for message in entries:
                    is_user = message["role"] == "user"
                    role = "提问" if is_user else "Agent"
                    style = "blue" if is_user else "cyan"
                    content = str(message.get("content") or "")
                    if len(content) > 1000:
                        content = content[:997] + "..."
                    console.print(
                        Panel(
                            Markdown(content) if not is_user else Text(content),
                            title=f"[bold {style}]{role}[/bold {style}]",
                            border_style=style,
                            padding=(0, 1),
                        )
                    )
        elif command == "/clear":
            try:
                self.loop.clear_session()
            except OSError as exc:
                console.print(
                    Panel(
                        Text(f"清空会话失败：{exc}", style="red"),
                        border_style="red",
                    )
                )
            else:
                console.print(
                    Text("当前对话和本地会话记录已清空。", style="green")
                )
        else:
            console.print(
                Text(f"未知命令：{command}。输入 /help 查看用法。\n", style="yellow")
            )
        return True

    def banner(self) -> None:
        heading = Text()
        heading.append("AGENT", style="bold bright_cyan")
        heading.append("  /  HARNESS", style="bold white")
        details = Text.assemble(
            ("模型 ", "dim"),
            (self.model_label, "bold white"),
            ("   ·   ", "dim"),
            (f"{self.enabled_tool_count} 项工具已挂载", "green"),
        )
        identity = Text.assemble(heading, "\n", details)
        layout = Table.grid(padding=(0, 2))
        layout.add_row(Text("🐱"), identity)
        image_displayed = self._print_inline_logo()
        panel_width = min(
            self._BANNER_PANEL_MAX_WIDTH,
            console.width - self._BANNER_IMAGE_COLUMNS - self._BANNER_IMAGE_GAP,
        )
        side_by_side = (
            image_displayed and panel_width >= self._BANNER_PANEL_MIN_WIDTH
        )
        if side_by_side:
            panel = Panel(
                Align.left(layout),
                border_style="bright_cyan",
                padding=(1, 2),
                width=panel_width,
            )
            with console.capture() as capture:
                console.print(panel)
            panel_lines = capture.get().splitlines()
            column_offset = self._BANNER_IMAGE_COLUMNS + self._BANNER_IMAGE_GAP
            console.file.write("\x1b[u")
            for line in panel_lines:
                console.file.write(f"\x1b[{column_offset}C{line}\r\n")
            console.file.write(
                "\r\n"
                * (max(0, self._BANNER_IMAGE_ROWS - len(panel_lines)) + 1)
            )
            console.file.flush()
            console.print(
                Text(
                    "输入问题开始对话  ·  /help 查看命令  ·  Ctrl+C 退出",
                    style="dim",
                )
            )
            return
        elif image_displayed:
            console.file.write("\n")
            console.file.flush()

        console.print(
            Panel(
                Align.left(layout),
                border_style="bright_cyan",
                padding=(1, 2),
            )
        )
        console.print(
            Text(
                "输入问题开始对话  ·  /help 查看命令  ·  Ctrl+C 退出",
                style="dim",
            )
        )

    @staticmethod
    def _print_inline_logo() -> bool:
        protocol = os.environ.get("AGENT_TUI_IMAGE_PROTOCOL", "auto").lower()
        if protocol not in {"auto", "iterm2", "off"}:
            return False
        if protocol == "off" or not console.is_terminal:
            return False

        supported_terminal = os.environ.get("TERM_PROGRAM") in {
            "vscode",
            "iTerm.app",
            "WezTerm",
        }
        if protocol == "auto" and not supported_terminal:
            return False

        try:
            logo_path = (
                Path(__file__).resolve().parents[1]
                / "assets"
                / "agent-cat-logo.png"
            )
            if not logo_path.is_file() or logo_path.stat().st_size > 2 * 1024 * 1024:
                return False
            image_data = base64.b64encode(logo_path.read_bytes()).decode("ascii")
            sequence = (
                "\x1b]1337;File=inline=1;width=20;height=10;"
                f"preserveAspectRatio=1:{image_data}\x07"
            )
            console.file.write("\x1b[s")
            console.file.write(sequence)
            console.file.flush()
            return True
        except Exception:
            return False

    def _print_status(self, label: str, style: str) -> None:
        status = Text.assemble(
            ("● ", style),
            (label, f"bold {style}"),
            ("   ·   模型 ", "dim"),
            (self.model_label, "white"),
            ("   ·   /help", "dim"),
        )
        console.print(status)

    def run(self) -> None:
        self.banner()
        while True:
            try:
                with patch_stdout():
                    user_input = self.session.prompt([("class:prompt", "› ")])
            except (KeyboardInterrupt, EOFError):
                console.print("\n再见。", style="dim")
                break

            text = user_input.strip()
            if not text:
                continue
            if text.startswith("/"):
                self._handle_command(text)
                continue

            console.print(
                Panel(
                    Text(text),
                    title="[bold blue]提问[/bold blue]",
                    border_style="blue",
                    padding=(0, 1),
                )
            )

            try:
                with console.status(
                    "[bold cyan]正在思考…[/bold cyan]", spinner="dots"
                ) as status:
                    self._active_status = status
                    answer = self.loop.run(text)
            except KeyboardInterrupt:
                console.print(Text("请求已取消。", style="yellow"))
                self._print_status("就绪", "green")
                continue
            except Exception as exc:  # 网络 / Key 等异常不崩 TUI
                console.print(
                    Panel(
                        Text(f"请求失败：{exc}", style="red"),
                        title="[bold red]出错[/bold red]",
                        border_style="red",
                    )
                )
                self._print_status("就绪", "green")
                continue
            finally:
                self._active_status = None
                self._render_tool_events()

            console.print(
                Panel(
                    Markdown(answer),
                    title="[bold bright_cyan]Agent[/bold bright_cyan]",
                    border_style="bright_cyan",
                    padding=(1, 2),
                )
            )
            self._print_status("就绪", "green")
