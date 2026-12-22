import os
import threading

from openai import OpenAI


class ChatMessage:
    """兼容 OpenAI message 的轻量包装，额外保留 finish_reason 供调用方判断截断/空响应。"""

    def __init__(self, raw, finish_reason: str = "") -> None:
        self._raw = raw
        self.role = getattr(raw, "role", "assistant")
        self.content = getattr(raw, "content", None)
        self.tool_calls = getattr(raw, "tool_calls", None)
        self.finish_reason = str(finish_reason or "")
        self.reasoning_content = getattr(raw, "reasoning_content", None)

    def __getattr__(self, name):
        return getattr(self._raw, name)


class LLMClient:
    """OpenAI 兼容客户端，支持环境变量或显式传入的凭据与服务地址。"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 30,
        max_retries: int = 2,
    ) -> None:
        self.client = OpenAI(
            api_key=api_key if api_key is not None else os.getenv("DEEPSEEK_API_KEY", ""),
            base_url=base_url or os.getenv("LLM_BASE_URL", "https://api.deepseek.com"),
            timeout=timeout,
            max_retries=max_retries,
        )
        self.model = os.getenv("LLM_MODEL", "deepseek-chat")
        # OpenAI SDK 的 max_retries 在 client 实例上；按次限时时需要临时改为 0，
        # 用锁包住请求和恢复，避免并发调用互相覆盖。
        self._client_lock = threading.Lock()

    def chat(
        self,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int | None = None,
        tool_choice: str | None = None,
        timeout: float | None = None,
    ):
        try:
            temperature = float(os.getenv("LLM_TEMPERATURE", "0.7"))
        except ValueError:
            temperature = 0.7
        options = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            options["tools"] = tools
            options["tool_choice"] = tool_choice or "auto"
        limit = max_tokens if max_tokens is not None else os.getenv(
            "LLM_MAX_TOKENS", ""
        ).strip()
        if limit:
            try:
                options["max_tokens"] = int(limit)
            except (TypeError, ValueError):
                pass
        if os.getenv("PURRFORGE_BENCHMARK") == "1":
            effort = os.getenv("LLM_REASONING_EFFORT", "low").strip()
            if effort:
                options["extra_body"] = {"reasoning_effort": effort}
        if timeout is not None:
            # 按剩余时限截断，失败即放弃，避免 SDK 自动重试把预算翻倍
            options["timeout"] = max(3.0, float(timeout))
        with self._client_lock:
            prev_retries = getattr(self.client, "max_retries", None)
            if timeout is not None and prev_retries is not None:
                self.client.max_retries = 0
            try:
                resp = self.client.chat.completions.create(**options)
            finally:
                if timeout is not None and prev_retries is not None:
                    self.client.max_retries = prev_retries
        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise RuntimeError("模型网关未返回任何候选结果")
        message = choices[0].message
        if message is None:
            raise RuntimeError("模型网关返回了空消息")
        finish_reason = str(getattr(choices[0], "finish_reason", "") or "")
        return ChatMessage(message, finish_reason)