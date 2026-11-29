import os

from openai import OpenAI


class LLMClient:
    """DeepSeek 适配器：走 OpenAI 兼容协议，Key 从环境变量读。"""

    def __init__(self) -> None:
        self.client = OpenAI(
            api_key=os.getenv("DEEPSEEK_API_KEY", ""),
            base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com"),
            timeout=30,
        )
        self.model = os.getenv("LLM_MODEL", "deepseek-chat")

    def chat(self, messages: list[dict], tools: list[dict]):
        resp = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools or None,
            tool_choice="auto",
            temperature=0.7,
        )
        return resp.choices[0].message
