from abc import ABC, abstractmethod
from typing import Callable, Optional


class Tool(ABC):
    """所有工具插件的基类，对应 dsh 里的 tool seam（能力接缝）。"""

    name: str
    description: str
    parameters: dict

    def set_event_callback(
        self, callback: Optional[Callable[[str, dict], None]]
    ) -> None:
        self._event_callback = callback

    def emit_event(self, event: str, payload: dict) -> None:
        callback = getattr(self, "_event_callback", None)
        if callback:
            callback(event, payload)

    @abstractmethod
    def execute(self, args: dict) -> str:
        """执行工具，返回给模型看的文本结果。"""

    def is_error_result(self, result: str) -> bool:
        """标记工具以文本形式返回的错误，供界面区分失败与正常结果。"""
        return False

    def schema(self) -> dict:
        """转成 OpenAI function-calling 格式的工具描述，供模型选择。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
