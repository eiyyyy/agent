# OpenAI 兼容协议的最小 Agent Harness（TUI + 网页工具）

本项目借鉴 DeepSeek Harness（dsh）的「一切皆插件」思路，用 Python 实现一个最小可运行版本：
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
| 模型适配器 | `llm/client.py` | OpenAI 兼容协议，可接 DeepSeek 或兼容服务 |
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
│   ├── web_image_search.py  # web-image-search 图片搜索插件
│   └── web_fetch.py         # web-fetch 工具插件
├── llm/
│   └── client.py            # OpenAI 兼容协议客户端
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

# 可选：兼容 OpenAI 协议的 API 地址，默认 https://api.deepseek.com
export LLM_BASE_URL="https://api.deepseek.com"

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
cd /root/agent/my-harness
.venv/bin/python main.py
```

当前启动使用 `presets.yaml` 的 `default: standard`；配置中还提供不挂载任何联网工具的 `offline` 预设，
切换时可将 `default` 修改为 `offline`，或在代码中按预设名装配。

注意：仓库根目录 `/root/agent/main.py` 是另一份 core 示例入口，不是这个 TUI Harness；
请从 `my-harness/` 目录启动。若旧会话曾让模型误以为没有图片搜索能力，启动后执行 `/clear`，
或先设置新的会话文件（例如 `export AGENT_SESSION_FILE=/tmp/agent-image-test.jsonl`）再重启。

### 5. 会话命令与网页读取限制

- `/help`：查看命令说明。
- `/history`：查看最近 20 条用户与 Agent 对话。
- `/clear`：清空当前对话和配置的 JSONL 会话文件；此操作不可恢复。
- `Ctrl+C`：取消当前请求或退出程序。
- 要求照片、图片或表情包时，`web-image-search` 返回搜索源实际给出的图片直链和来源页；Agent 最终直接展示工具结果，不让模型补造 URL。终端使用 Markdown 超链接绑定完整地址，不重复输出可能被终端自动折行的裸长 URL。
- 图片结果会按用户原始请求的主体词匹配标题、来源和链接；不匹配的通用相似图片会被过滤，找不到匹配项时只给搜索页，不返回无关直链。搜索词应保留用户给出的具体名称，避免把特定角色或梗图泛化成普通类别。
- 返回前会用 HTTP Range 请求检查图片直链是否可访问、媒体类型是否为图片，并过滤失败结果；网站仍可能要求登录/来源页或在浏览器中实施防盗链，因此检查通过也不等于任意客户端都可打开。
- 若图片搜索源都暂时不可用，工具会返回 Bing 图片搜索页作为备用；这是搜索页而非已验证的图片直链。
- `web-fetch` 可提取公开网页正文及其中的图片链接，也可检查图片直链是否可访问并读取媒体类型；它不会进行视觉识别。
- `web-fetch` 支持传入 `max_chars`（实际限制为 1000–50000，默认 12000）控制正文长度；超过读取上限时会截断并注明。
- 抓取 `space.bilibili.com/<数字UID>` 时，工具会改用 Bilibili 官方关系统计接口读取粉丝数等公开统计，便于获取实时数据。
- `web-fetch` 仅接受 HTTP(S)，拒绝解析到本机/内网地址的主机及指向这些地址的重定向。
- 网页/图片读取默认超时 12 秒、最多读取 512 KiB；`WEB_FETCH_TIMEOUT` 可设为 1–60 秒。

## 四、验收清单（对照参考例图）

- [ ] 启动后显示标题与命令行：`/help 帮助 · /history 历史 · /clear 清空 · Ctrl+C 取消或退出`
- [ ] 输入一个需要联网的问题回车
- [ ] 轨迹区出现黄色 `web-search`、`web-image-search` 或 `web-fetch` 调用行
- [ ] 随后出现绿色工具完成行，失败时显示红色错误说明
- [ ] 工具结果回填后，模型输出带依据的最终回答
- [ ] 底部状态栏显示模型名 · 就绪 · 待处理 0

## 五、8 GB 服务器运行说明

- 本项目是命令行应用，不需要额外安装 Web 框架；按 `requirements.txt` 安装依赖即可。
- 搜索结果最多 8 条；multi 模式并发查询 DDGS 多引擎及已配置的 Tavily，
  按 URL 去重并使用多来源排名融合，标注来源和可用的发布时间；每条融合摘要最多 1200 字符。
  这些限制用于控制模型上下文长度和调用成本。单个搜索源失败时仍返回其他来源结果和失败提示。
- 对“热梗、热搜、最近、最新、今天、本周”等查询，工具会自动切换到新闻主题并默认限定最近一周；
  也可显式传入 `topic=news` 和 `time_range=day|week|month|year`。Tavily 新闻查询使用 advanced 搜索，
  DDGS 使用对应的时间过滤。中文查询会使用中文地区/语言设置。若要融合两个搜索源，请配置
  `TAVILY_API_KEY`；否则仍使用 DDGS 多引擎。
- 粉丝数、价格、排名、播放量等动态数值默认强制搜索最近 24 小时，并排除明确超过 24 小时的结果；
  未标发布时间的内容会被标注，不能单独当作当前准确数据。若没有新且可核实的来源，助手应说明无法确认。
- 当前数值类问题不会把旧会话中的历史搜索结果提供给模型；抓取 Bilibili 数字 UID 主页时，
  `web-fetch` 改读其官方关系统计接口，避免主页反爬导致无法获取当前粉丝数。
- 热梗的可检索时效取决于搜索源的收录速度；该功能搜索公开网页和新闻索引，不保证覆盖每个平台的实时趋势榜。
- LLM 客户端已设 30 秒超时；接口异常在 TUI 内打印，不会退出程序。
- Tavily 是可选搜索源，配置 `TAVILY_API_KEY` 后会与 DDGS 多引擎结果融合；不配置时仍可使用 DDGS 多引擎搜索。

## 六、可继续扩展（对应 dsh 的更多机制）

- 多预设切换：TUI 里加 `/preset offline` 命令，热切换工具集。
- 流式输出：逐步渲染模型生成的文本。
- 爬虫 Agent：在当前网页读取基础上增加 URL 队列、去重和抓取范围限制。
- 新工具插件：继承 `Tool` 基类实现 `execute`，在 `main.py` 注册并挂到 `presets.yaml` 即可，循环代码不用改。
