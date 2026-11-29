from abc import ABC, abstractmethod


class Tool(ABC):
    """所有工具插件的基类，对应 dsh 里的 tool seam（能力接缝）。"""

    name: str
    description: str
    parameters: dict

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
