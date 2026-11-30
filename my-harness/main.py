import os
import sys
from pathlib import Path

import yaml

# 保证项目根目录在 import 路径里
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.registry import ToolRegistry
from core.agent_loop import AgentLoop
from tools.web_search import WebSearchTool
from tools.web_image_search import WebImageSearchTool
from tools.web_fetch import WebFetchTool
from llm.client import LLMClient
from tui.app import TuiApp


def load_presets(path: Path) -> dict:
    if not path.exists():
        return {"default": "standard", "presets": {"standard": {"plugins": []}}}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def main() -> None:
    cfg = load_presets(ROOT / "presets.yaml")
    preset_name = cfg.get("default", "standard")
    preset = cfg["presets"][preset_name]

    # 1. 注册工具插件
    registry = ToolRegistry()
    registry.register(WebSearchTool())
    registry.register(WebImageSearchTool())
    registry.register(WebFetchTool())

    # 2. 按预设装配本会话工具集（对应 dsh preset 挂载子插件）
    tools = registry.for_preset(preset.get("plugins", []))

    if not os.getenv("DEEPSEEK_API_KEY"):
        print("提示：未设置 DEEPSEEK_API_KEY，可先在 shell 中 export 后再启动。")

    llm = LLMClient()
    session_path = os.getenv("AGENT_SESSION_FILE", str(ROOT / ".agent-session.jsonl"))
    loop = AgentLoop(llm, registry, tools, session_path=session_path)
    app = TuiApp(loop, model_label=os.getenv("LLM_MODEL", "deepseek-chat"))
    loop.set_on_event(app._on_event)
    app.run()


if __name__ == "__main__":
    main()
