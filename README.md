# PurrForge

本仓库包含两个独立的 Python 程序：

| 路径 | 用途 | 启动方式 |
| --- | --- | --- |
| `main.py`、`core/`、`test_core.py` | 最小 Agent Core 示例，使用 Mock LLM 演示会话与 Agent 循环 | 在仓库根目录运行 `python3 main.py` |
| `my-harness/` | 带终端界面、联网工具、预设配置和猫咪图标的 Agent Harness | 进入该目录后运行 `.venv/bin/python main.py` |

Harness 的入口会以 `main.py` 所在目录定位 `presets.yaml`、图标资源和默认会话文件，不依赖当前终端所在目录或仓库的绝对路径。详细安装和使用说明见 [`my-harness/README.md`](my-harness/README.md)。
