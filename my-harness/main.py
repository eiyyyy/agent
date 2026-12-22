#!/usr/bin/env python3
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _use_project_venv() -> None:
    if sys.prefix != sys.base_prefix:
        return
    python = ROOT / ".venv" / "bin" / "python"
    if python.is_file():
        os.execv(
            str(python),
            [str(python), str(Path(__file__).resolve()), *sys.argv[1:]],
        )


if __name__ == "__main__":
    _use_project_venv()

import yaml

# 保证项目根目录在 import 路径里
sys.path.insert(0, str(ROOT))

from core.registry import ToolRegistry
from core.agent_loop import AgentLoop
from tools.web_search import WebSearchTool, configure as configure_web_search
from tools.web_image_search import WebImageSearchTool
from tools.web_fetch import WebFetchTool
from tools.web_baike import BaikeTool
from tools.web_finreport import FinReportTool
from llm.client import LLMClient
from tui.app import TuiApp


def _build_loop(
    llm,
    session_path: str | None = None,
    benchmark_settings: dict | None = None,
) -> AgentLoop:
    cfg = load_presets(ROOT / "presets.yaml")
    presets = cfg.get("presets") or {}
    preset_name = cfg.get("default", "standard")
    if preset_name not in presets:
        preset_name = "standard" if "standard" in presets else next(iter(presets), "standard")
    preset = presets.get(preset_name) or {"plugins": []}
    plugins = preset.get("plugins") if isinstance(preset, dict) else []
    if not isinstance(plugins, list):
        plugins = []

    registry = ToolRegistry()
    registry.register(WebSearchTool())
    registry.register(WebImageSearchTool())
    registry.register(WebFetchTool())
    registry.register(BaikeTool())
    registry.register(FinReportTool())
    tools = registry.for_preset(plugins)
    return AgentLoop(
        llm,
        registry,
        tools,
        session_path=session_path,
        benchmark_settings=benchmark_settings,
    )


def _safe_float(value, default: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed:  # NaN
        return default
    return min(high, max(low, parsed))


def _safe_int(value, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, parsed))


def load_benchmark_settings() -> dict:
    """读取 presets.yaml 的 benchmark 段；环境变量只覆盖显式设置的项。"""
    cfg = load_presets(ROOT / "presets.yaml")
    settings = dict(cfg.get("benchmark") or {})
    env_map = {
        "search_backend": "BENCH_SEARCH_BACKEND",
        "search_timeout": "BENCH_SEARCH_TIMEOUT",
        "web_fetch_timeout": "BENCH_WEB_FETCH_TIMEOUT",
        "llm_timeout": "BENCH_LLM_TIMEOUT",
        "max_retries": "BENCH_MAX_RETRIES",
        "temperature": "BENCH_TEMPERATURE",
        "max_tokens": "BENCH_MAX_TOKENS",
        "max_search_chars": "BENCH_MAX_SEARCH_CHARS",
        "max_results": "BENCH_MAX_RESULTS",
        "max_snippet_chars": "BENCH_MAX_SNIPPET_CHARS",
        "max_queries": "BENCH_MAX_QUERIES",
    }
    for key, env in env_map.items():
        value = os.getenv(env)
        if value not in (None, ""):
            settings[key] = value
    settings["search_timeout"] = _safe_int(
        settings.get("search_timeout"), 8, 1, 60
    )
    settings["web_fetch_timeout"] = _safe_int(
        settings.get("web_fetch_timeout"), 6, 1, 60
    )
    settings["llm_timeout"] = _safe_float(
        settings.get("llm_timeout"), 45.0, 3.0, 300.0
    )
    settings["max_retries"] = _safe_int(settings.get("max_retries"), 0, 0, 5)
    settings["temperature"] = _safe_float(settings.get("temperature"), 0.0, 0.0, 2.0)
    settings["max_tokens"] = _safe_int(settings.get("max_tokens"), 1500, 32, 8192)
    settings["max_search_chars"] = _safe_int(
        settings.get("max_search_chars"), 9000, 500, 50000
    )
    settings["max_results"] = _safe_int(settings.get("max_results"), 10, 1, 30)
    settings["max_snippet_chars"] = _safe_int(
        settings.get("max_snippet_chars"), 1200, 100, 5000
    )
    settings["max_queries"] = _safe_int(settings.get("max_queries"), 3, 1, 8)
    backend = str(settings.get("search_backend") or "bench").strip().lower()
    if backend not in {"multi", "ddg", "tavily", "bing", "bench"}:
        backend = "bench"
    settings["search_backend"] = backend
    return settings


def load_presets(path: Path) -> dict:
    default = {
        "default": "standard",
        "presets": {"standard": {"plugins": []}},
        "benchmark": {},
    }
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError):
        return default
    if not isinstance(data, dict):
        return default
    raw_presets = data.get("presets")
    presets: dict[str, dict] = {}
    if isinstance(raw_presets, dict):
        for name, value in raw_presets.items():
            if not isinstance(value, dict):
                continue
            plugins = value.get("plugins")
            if not isinstance(plugins, list):
                plugins = []
            cleaned = dict(value)
            cleaned["plugins"] = [
                str(plugin) for plugin in plugins if isinstance(plugin, str)
            ]
            presets[str(name)] = cleaned
    if not presets:
        presets = {"standard": {"plugins": []}}
    default_name = data.get("default")
    if not isinstance(default_name, str) or default_name not in presets:
        default_name = "standard" if "standard" in presets else next(iter(presets))
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, dict):
        benchmark = {}
    return {"default": default_name, "presets": presets, "benchmark": benchmark}


def parse_benchmark_args(argv: list[str]) -> argparse.Namespace | None:
    if not argv or argv[0] != "--baseurl":
        return None

    parser = argparse.ArgumentParser(prog="purrforge")
    parser.add_argument("--baseurl", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("mode", choices=["prompt"])
    parser.add_argument("prompt")
    return parser.parse_args(argv)


# harness-bench 的 trace 记录只接受下列字段；出现多余字段会被判为
# “unknown or duplicate field”，整个任务记为 output_error。
_TRACE_RECORD_FIELDS = {
    "user": ("seq", "turn", "time", "role", "content"),
    "assistant": ("seq", "turn", "time", "role", "content"),
    "system": ("seq", "turn", "time", "role", "content"),
    "context": ("seq", "turn", "time", "role", "content", "source"),
    "tool": (
        "seq",
        "turn",
        "time",
        "end_time",
        "role",
        "name",
        "arguments",
        "result",
    ),
}


def _trace_record(seq: int, event: dict) -> dict:
    role = event.get("role")
    if role not in _TRACE_RECORD_FIELDS:
        raise ValueError(f"不支持的 trace 角色：{role!r}")
    record = {
        "seq": seq,
        "turn": int(event.get("turn", 1)),
        "time": int(event.get("time", 0)),
        "role": role,
    }
    if role == "tool":
        end_time = int(event.get("end_time", record["time"]))
        record.update(
            {
                "end_time": max(end_time, record["time"]),
                "name": str(event.get("name") or "web-search"),
                "arguments": event.get("arguments")
                if isinstance(event.get("arguments"), dict)
                else {},
                "result": str(event.get("result") or ""),
            }
        )
    else:
        content = event.get("content")
        if content is None:
            content = ""
        record["content"] = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False)
        )
        if role == "context":
            record["source"] = str(event.get("source") or "context")
    # 只输出协议允许的字段；多余字段会被运行器直接拒绝。
    return {key: record[key] for key in _TRACE_RECORD_FIELDS[role]}


def _write_trace_file(records: list[dict]) -> str:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="purrforge-bench-",
        suffix=".jsonl",
        delete=False,
    ) as trace:
        for record in records:
            trace.write(json.dumps(record, ensure_ascii=False) + "\n")
        return trace.name


def _write_benchmark_trace(loop: AgentLoop) -> str:
    events = getattr(loop, "benchmark_events", None)
    if not events:
        # 兼容直接调用 loop.run() 的旧路径：把消息历史还原成最小 trace。
        events = []
        for message in loop.messages:
            role = message.get("role")
            if role not in {"user", "assistant", "tool"}:
                continue
            content = message.get("content")
            if content is None and message.get("tool_calls"):
                content = ""
            elif not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            events.append(
                {
                    "role": role,
                    "content": content,
                    "name": message.get("name", "web-search"),
                    "arguments": {},
                    "result": content,
                }
            )

    records = []
    for seq, event in enumerate(events):
        records.append(_trace_record(seq, event))
    return _write_trace_file(records)


def _discover_benchmark_model(base_url: str, api_key: str) -> str | None:
    """优先尊重环境变量，否则从平台网关 /models 选择最像对话模型的 id。"""
    configured = os.getenv("LLM_MODEL", "").strip()
    if configured:
        return configured
    try:
        import httpx

        resp = httpx.get(
            base_url.rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=4.5,
            trust_env=True,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        ids = []
        for item in data:
            mid = (item or {}).get("id") if isinstance(item, dict) else item
            if mid and str(mid) not in ids:
                ids.append(str(mid))
        if not ids:
            return None

        def score(mid: str) -> int:
            low = mid.lower()
            if any(
                token in low
                for token in (
                    "embed", "whisper", "tts", "audio", "speech", "image",
                    "dall", "moderation", "rerank", "transcription",
                )
            ):
                return -100
            points = 0
            if any(
                token in low
                for token in (
                    "chat", "instruct", "gpt", "claude", "qwen", "deepseek",
                    "glm", "llama", "gemini", "moonshot", "baichuan",
                )
            ):
                points += 5
            if "vision" in low:
                points += 1
            return points

        ranked = sorted(
            enumerate(ids),
            key=lambda pair: (-score(pair[1]), pair[0]),
        )
        positive = [mid for _, mid in ranked if score(mid) > 0]
        return positive[0] if positive else ids[0]
    except Exception:
        pass
    return None


def run_benchmark(prompt: str, base_url: str, api_key: str) -> dict:
    settings = load_benchmark_settings()
    os.environ["PURRFORGE_BENCHMARK"] = "1"
    os.environ["AGENT_MAX_ROUNDS"] = "2"
    os.environ["SEARCH_TIMEOUT"] = str(settings.get("search_timeout", 5))
    os.environ["WEB_FETCH_TIMEOUT"] = str(settings.get("web_fetch_timeout", 5))
    os.environ["SEARCH_BACKEND"] = str(settings.get("search_backend", "bench"))
    temperature = settings.get("temperature", 0)
    try:
        temperature = float(temperature)
    except (TypeError, ValueError):
        temperature = 0.0
    os.environ["LLM_TEMPERATURE"] = (
        str(int(temperature)) if temperature.is_integer() else str(temperature)
    )
    os.environ["LLM_MAX_TOKENS"] = str(settings.get("max_tokens", 400))
    discovered_model = _discover_benchmark_model(base_url, api_key)
    if discovered_model:
        os.environ["LLM_MODEL"] = discovered_model
    configure_web_search(
        max_results=settings.get("max_results"),
        max_snippet_chars=settings.get("max_snippet_chars"),
    )
    loop = None
    try:
        llm = LLMClient(
            api_key=api_key,
            base_url=base_url,
            timeout=float(settings.get("llm_timeout", 35)),
            max_retries=int(settings.get("max_retries", 0)),
        )
        loop = _build_loop(llm, benchmark_settings=settings)
        answer = loop.run_benchmark(prompt)
    except Exception as exc:  # 任何异常都要落成合法提交，避免 agent_failed
        answer = f"（运行失败：{type(exc).__name__}: {exc}）"
    try:
        if loop is None:
            raise RuntimeError("loop unavailable")
        trace = _write_benchmark_trace(loop)
    except Exception:
        now_ms = int(time.time() * 1000)
        trace = _write_trace_file(
            [
                _trace_record(
                    0,
                    {"role": "user", "content": prompt, "time": now_ms},
                ),
                _trace_record(
                    1,
                    {"role": "assistant", "content": answer, "time": now_ms},
                ),
            ]
        )
    return {
        "answer": answer,
        "outputs": [],
        "trace": trace,
    }


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    benchmark_args = parse_benchmark_args(argv)
    if benchmark_args is not None:
        result = run_benchmark(
            benchmark_args.prompt,
            benchmark_args.baseurl,
            benchmark_args.key,
        )
        # 运行器支持 <hb_result> 包裹；即使第三方库向 stdout 打印了
        # 警告，也仍能从中提取出结果对象。
        print("<hb_result>", flush=True)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        print("</hb_result>", flush=True)
        return

    if not os.getenv("DEEPSEEK_API_KEY"):
        print("提示：未设置 DEEPSEEK_API_KEY，可先在 shell 中 export 后再启动。")

    llm = LLMClient()
    session_path = os.getenv("AGENT_SESSION_FILE", str(ROOT / ".agent-session.jsonl"))
    loop = _build_loop(llm, session_path=session_path)
    app = TuiApp(loop, model_label=os.getenv("LLM_MODEL", "deepseek-chat"))
    loop.set_on_event(app._on_event)
    app.run()


if __name__ == "__main__":
    main()
