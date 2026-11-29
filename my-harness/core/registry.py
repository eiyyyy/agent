from typing import List, Optional

from core.tool_base import Tool


class ToolRegistry:
    """工具注册表：对应 dsh 的 registry 服务，集中登记工具并按预设取用。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def schemas(self, tools: List[Tool]) -> list[dict]:
        return [t.schema() for t in tools]

    def for_preset(self, plugin_names: List[str]) -> List[Tool]:
        """按预设声明里的 plugins 列表，挑出本会话挂载的工具。"""
        return [self._tools[n] for n in plugin_names if n in self._tools]
