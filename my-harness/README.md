# 复刻 dsh 插件机制的最小 Agent Harness（TUI + 网页工具）

本项目对照 DeepSeek Harness（dsh）的「一切皆插件」思路，用 Python 实现一个最小可运行版本：
预设（preset）装配工具插件 → Agent 循环调用 LLM → 按需搜索或读取网页 → 回填结果 → 输出最终回复。

## 一、dsh 原理对照（先读懂，再看代码）

| dsh 里的概念 | 本项目对应实现 | 说明 |
| --- | --- | --- |
| Cordis 插件行 | `core/tool_base.py` 的 `Tool` 基类 | 每个能力（这里是工具）是一个可替换单元 |
| registry 服务 | `core/registry.py` 的 `ToolRegistry` | 集中登记工具，按预设取用 |
| agent preset（YAML 声明） | `presets.yaml` | 一个预设 = 一组子插件的命名组合 |
| 会话按预设挂载子插件 | `main.py` 里 `registry.for_preset(...)` | 启动时按选中的预设装配本会话工具集 |
| agent-loop | `core/agent_loop.py` 的 `AgentLoop` | 模型请求 → 工具调用 → 结果回填 → 再请求 |
| tool seam / 执行流水线 | `tools/web_search.py` | 工具暴露 schema 给模型，`execute` 执行 |
| 模型适配器 | `llm/client.py` | OpenAI 兼容协议接 DeepSeek |
| TUI | `tui/app.py` | 输入框、工具轨迹、最终回复、状态栏 |

### preset 管理的关键机制（dsh 源码要点）
1. 注册表集中存放所有预设，重复 ID 加载时报错。
2. 预设用声明式配置写：`id`、`plugins[]`、`name`、`description`。
3. 启动时先加载声明；会话创建时按所选预设把对应子插件挂进自己的插件图。
4. 已运行会话的组合保持不变，改配置只影响之后新建的会话。

## 二、目录结构

```
my-harness/
├── presets.yaml            # 预设声明（哪个预设挂哪些工具）
├── main.py                 # 入口：读预设 → 注册工具 → 装配 → 启动 TUI
├── requirements.txt
├── core/
│   ├── tool_base.py        # 工具基类
│   ├── registry.py          # 工具注册表
│   └── agent_loop.py        # Agent 循环
├── tools/
│   ├── web_search.py        # web-search 工具插件
│   └── web_fetch.py         # web-fetch 工具插件
├── llm/
│   └── client.py            # DeepSeek 客户端
├── test_harness.py          # Agent Harness 功能测试
└── tui/
    └── app.py               # 终端界面
```

## 三、在 8 GB 云服务器上运行（VSCode Remote SSH）

### 1. 获取项目
在服务器终端克隆 GitHub 仓库并进入项目目录：
```bash
git clone https://github.com/eiyyyy/agent.git
cd agent/my-harness
```

### 2. 建虚拟环境并装依赖
```bash
cd my-harness
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 配置环境变量
```bash
# 必填：DeepSeek API Key（https://platform.deepseek.com 申请）
export DEEPSEEK_API_KEY="你的key"

# 可选：模型名，默认 deepseek-chat
export LLM_MODEL="deepseek-chat"

# 可选：搜索模式，multi（默认，DDGS 多引擎聚合；配置 Tavily Key 后会同时搜索并融合）
export SEARCH_BACKEND="multi"
# 仅用 DuckDuckGo/DDGS 的多引擎结果：
# export SEARCH_BACKEND="ddg"
# 仅用 Tavily：
# export SEARCH_BACKEND="tavily"
# export TAVILY_API_KEY="你的tavily key"

# 可选：指定 DDGS 单一后端；默认 multi 模式使用 DDGS 的 all 聚合
# export DDG_BACKEND="brave"
# 可选：搜索请求超时秒数，默认 12，范围 1–60
# export SEARCH_TIMEOUT="12"

# 可选：会话 JSONL 文件（默认 agent 目录下的 .agent-session.jsonl）
# export AGENT_SESSION_FILE="/path/to/session.jsonl"

# 可选：限制一次用户请求中模型与工具之间的往返轮数（默认 8）
# export AGENT_MAX_ROUNDS="8"
```

### 4. 启动
```bash
python main.py
```

### 5. 会话命令与网页读取限制

- `/help`：查看命令说明。
- `/history`：查看最近 20 条用户与 Agent 对话。
- `/clear`：清空当前对话和配置的 JSONL 会话文件；此操作不可恢复。
- `Ctrl+C`：取消当前请求或退出程序。
- `web-fetch` 仅接受 HTTP(S) 网页，拒绝解析到本机/内网地址的主机及指向这些地址的重定向。
- 网页读取默认超时 12 秒、最多读取 512 KiB；`WEB_FETCH_TIMEOUT` 可设为 1–60 秒。

## 四、验收清单（对照参考例图）

- [ ] 启动后显示标题与命令行：`/help 帮助 · /history 历史 · /clear 清空 · Ctrl+C 取消或退出`
- [ ] 输入一个需要联网的问题回车
- [ ] 轨迹区出现黄色 `web-search` 或 `web-fetch` 调用行
- [ ] 随后出现绿色工具完成行，失败时显示红色错误说明
- [ ] 工具结果回填后，模型输出带依据的最终回答
- [ ] 底部状态栏显示模型名 · 就绪 · 待处理 0

## 五、8 GB 服务器运行说明

- 本项目是命令行应用，不需要额外安装 Web 框架；按 `requirements.txt` 安装依赖即可。
- 搜索结果最多 5 条；multi 模式并发查询 DDGS 多引擎及已配置的 Tavily，
  按 URL 去重、优先展示多个搜索源共同命中的结果并标注来源；每条融合摘要最多 1200 字符。
  这些限制用于控制模型上下文长度和调用成本。单个搜索源失败时仍返回其他来源结果和失败提示。
- LLM 客户端已设 30 秒超时；接口异常在 TUI 内打印，不会退出程序。
- Tavily 是可选搜索源，配置 `TAVILY_API_KEY` 后会与 DDGS 多引擎结果融合；不配置时仍可使用 DDGS 多引擎搜索。

## 六、可继续扩展（对应 dsh 的更多机制）

- 多预设切换：TUI 里加 `/preset offline` 命令，热切换工具集。
- 流式输出：逐步渲染模型生成的文本。
- 爬虫 Agent：在当前网页读取基础上增加 URL 队列、去重和抓取范围限制。
- 新工具插件：继承 `Tool` 基类实现 `execute`，在 `main.py` 注册并挂到 `presets.yaml` 即可，循环代码不用改。
