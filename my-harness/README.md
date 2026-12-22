# OpenAI 兼容协议的最小 Agent Harness（TUI + 网页工具）

<p align="center">
  <img src="./assets/agent-cat-logo.svg" alt="Agent Harness 猫咪图标" width="220">
</p>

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
git clone https://github.com/eiyyyy/agent.git purrforge
cd purrforge/my-harness
```

### 2. 建虚拟环境并装依赖
```bash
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
# 仅用 Bing 网页搜索结果（不依赖 ddgs/Tavily，适合 ddgs 不可达的网络）：
# export SEARCH_BACKEND="bing"
# 基准模式：Bing +（配置了 Key 时的）Tavily，跳过 ddgs：
# export SEARCH_BACKEND="bench"

# 可选：指定 DDGS 单一后端；默认 multi 模式使用 DDGS 的 all 聚合
# export DDG_BACKEND="brave"
# 可选：搜索请求超时秒数，默认 12，范围 1–60
# export SEARCH_TIMEOUT="12"

# 可选：会话 JSONL 文件（默认 Harness 目录下的 .agent-session.jsonl）
# export AGENT_SESSION_FILE="/path/to/session.jsonl"

# 可选：限制一次用户请求中模型与工具之间的往返轮数（默认 8）
# export AGENT_MAX_ROUNDS="8"
```

### 4. 启动
```bash
.venv/bin/python main.py
```

`main.py` 也支持由 Harness Bench 直接执行。它会使用项目虚拟环境、接收运行器提供的模型地址/密钥/提示词，并按要求输出答案与 trace；无需启动交互式 TUI：
```bash
harness-bench run --data-id websearch-bench@v2 -- "$PWD/main.py"
```
基准模式默认走高召回流程：对提示里的附件图片做 OCR；规则清洗 + 模型规划检索式；
执行多轮搜索（第一轮后根据结果补查缺失实体，最多两轮）；搜索结果按“每条结果”
截断并轮转保留，避免 Tavily 单页正文挤掉后续结果和链接；并发读取结果页正文并
抽取相关片段；把“附件文字 + 网页正文 + 搜索结果”交给模型作答；开启 `verify` 时再调用一次
事实核查模型。问学历时还会从“某某提出”中提取人名，自动补查其毕业院校。
搜索走 `search_backend: bench`（跳过 ddgs；配置了 `TAVILY_API_KEY` 时优先 Tavily，
否则用 Bing）。输出使用运行器支持的 `<hb_result>` 包裹，trace 是绝对路径的
`.jsonl` 文件，记录 `seq`（从 0 开始）、`turn`、`time`（Unix 毫秒）、`role`、
`content`/`name`/`arguments`/`result` 等协议字段。

高召回会明显增加 token 和耗时；如遇超时，可在 `presets.yaml` 调小
`plan_query_count`、`followup_query_count`、`fetch_pages`、`page_chars`、
`max_evidence_chars`，或把 `plan_queries`/`followup_queries`/`verify` 设为 `false`。
答案阶段会把“千美元/百万美元”等按问题要求换算成完整美元数字（例如问题问
“多少美元”时，2,400 千美元 → 2,400,000 美元），并优先采用已完成时态的落地
通报、完整古籍/作品名。

基准参数不再写死在代码里，而是放在 `presets.yaml` 的 `benchmark` 段：
`search_backend`、`search_timeout`、`llm_timeout`、`max_tokens`、
`max_search_chars`、`max_results`、`max_snippet_chars`、`max_queries`、
`plan_queries`、`plan_query_count`、`followup_queries`、`followup_query_count`、
`fetch_pages`、`fetch_page_max_chars`、`page_chars`、`max_evidence_chars`、
`verify`、`system_prompt` / `verify_prompt`，以及问句清理用的 `query.zh_prefixes` / `query.zh_suffixes` /
`query.en_wh_words` / `query.en_verbs`。也可以用 `BENCH_*` 环境变量临时覆盖，
例如 `BENCH_MAX_TOKENS=300`、`BENCH_MAX_RESULTS=4`。正常 TUI 搜索不受这些限制。

搜索相关的关键词与词典站列表放在 `keywords.yaml`（动态数据词、历史词、热梗词、
梗词扩展、Bing 词典过滤站），改数据不需要改 Python。

当前启动使用 `presets.yaml` 的 `default: standard`；配置中还提供不挂载任何联网工具的 `offline` 预设，
切换时可将 `default` 修改为 `offline`，或在代码中按预设名装配。

注意：仓库根目录 `../main.py` 是另一份 core 示例入口，不是这个 TUI Harness；
请从 `my-harness/` 目录启动。若要清空旧对话，可启动后执行 `/clear`，
或先设置新的会话文件（例如 `export AGENT_SESSION_FILE=/tmp/agent-image-test.jsonl`）再重启。

### 5. 会话命令与网页读取限制

- 项目图标是与顶栏 `🐱` 符号同为黄猫表情风格的原创 SVG（`assets/agent-cat-logo.svg`）；VS Code TUI 通过 iTerm inline image 协议显示猫咪大图，并将信息框排列在图标右侧；窄终端会改为上下排列，小猫符号始终作为回退。工作区已启用 `terminal.integrated.enableImages`；若图片未显示，可在当前 VS Code 窗口的设置中启用该选项并新开终端。用户输入提示不带角色称呼；一次请求中的工具调用、耗时和错误会合并到一个“工具过程”面板，面板同时显示工具中文名称和原始标识（如 `网页搜索 (web-search)`、`网页读取 (web-fetch)`）；图片搜索内部校验图片直链和来源页时也会显示 `web-fetch`。处理期间显示思考/工具状态，底部就绪行显示模型与已挂载工具数。
- `/help`：查看命令说明。
- `/history`：查看最近 20 条用户与 Agent 对话。
- `/clear`：清空当前对话和配置的 JSONL 会话文件；此操作不可恢复。
- `Ctrl+C`：取消当前请求或退出程序。
- 明确请求照片、图片或表情包时，会直接触发一次全新的 `web-image-search`，避免旧会话使模型跳过搜索；图片搜索会使用 DDGS 支持的全部图片后端，并返回实际检索到的图片直链和来源页。Agent 最终直接展示工具结果，不让模型补造 URL。终端使用 Markdown 超链接绑定完整地址，不重复输出可能被终端自动折行的裸长 URL。
- 每次请求都会把当前系统时间（日期、星期、时区）注入系统提示；日期、星期或当前时间问题应直接按该时间回答，不能根据搜索结果里的时间戳推断。这样可避免模型把网页的旧发布时间误当成“今天”。
- 图片结果会同时检查图片直链和来源页面。来源页自动读取失败（例如需要登录、被反爬拦截或没有可读正文）时，输出会省略该来源链接并明确标注，避免用户点开一个空页面；只有图片直链和来源页都不可用的结果才会被过滤。
- 图片结果会按主体词在标题中的精确命中、用户请求的图片类型及来源信息计算相关度，并从高到低排序；不匹配的通用相似图片会被过滤，找不到匹配项时只给搜索页，不返回无关直链。搜索词应保留用户给出的具体名称，避免把特定角色或梗图泛化成普通类别。
- 中文搜索会使用 jieba 将自然语言拆成关键词，并同时保留原始查询；图片结果按拆分出的主体词精确筛选。图片直链会尝试用 HTTP Range 检查，若站点拒绝自动访问则保留搜索源的原始直链并标明未验证；若确认链接不是图片或指向非公开地址则过滤。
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
- 搜索结果最多 8 条；中文查询会保留原始句子并额外进行分词关键词检索，multi 模式并发查询 DDGS 多引擎及已配置的 Tavily，
  按 URL 去重、优先排列标题和摘要命中更多查询词的结果，并融合多来源排名；标注来源和可用的发布时间，每条融合摘要最多 1200 字符。
  这些限制用于控制模型上下文长度和调用成本。单个搜索源失败时仍返回其他来源结果和失败提示。
- 对“网络用语、热梗、热搜、最近、最新、今天、本周”等查询，工具会自动切换到新闻主题并默认限定最近一周；
  也可显式传入 `topic=news` 和 `time_range=day|week|month|year`。Tavily 新闻查询使用 advanced 搜索，
  DDGS 使用新闻检索接口和对应的时间过滤；超出所选时间范围且已标注日期的结果会被剔除，未标注日期的结果会明确标记。中文查询会使用中文地区/语言设置。若要融合两个搜索源，请配置
  `TAVILY_API_KEY`；否则仍使用 DDGS 多引擎。
- 疑似网络梗会保留原始问题；若 `keywords.yaml` 配置了该词的关联语境，会额外补充最多两条搜索变体（默认不预置具体实体）。
  各路结果会标出原词/关联语境；这类问题不向模型注入旧会话中的否认结论。回答优先核对近期、可追溯的多个来源，
  标明发布时间，区分来源观点与已证实用法；证据过旧、冲突或不足时明确说明不确定，不把搜索不到解释成梗不存在。
- 粉丝数、价格、排名、播放量等动态数值默认强制搜索最近 24 小时，并排除明确超过 24 小时的结果；
  未标发布时间的内容会被标注，不能单独当作当前准确数据。若没有新且可核实的来源，助手应说明无法确认。
- 当前数值类问题不会把旧会话中的历史搜索结果提供给模型；抓取 Bilibili 数字 UID 主页时，
  `web-fetch` 改读其官方关系统计接口，避免主页反爬导致无法获取当前粉丝数。
- 热梗的可检索时效取决于搜索源的收录速度；该功能搜索公开网页和新闻索引，不保证覆盖每个平台的实时趋势榜。
- LLM 客户端已设 30 秒超时；接口异常在 TUI 内打印，不会退出程序。
- Tavily 是可选搜索源，配置 `TAVILY_API_KEY` 后会与 DDGS 多引擎结果融合；不配置时仍可使用 DDGS 多引擎搜索。
  若 ddgs 在当前网络整体不可达，`multi` 模式会自动改用 Bing 网页搜索；也可直接设置
  `SEARCH_BACKEND="bing"` 只走 Bing。Bing 后端同时尝试 RSS 与 HTML 两种结果页，并过滤词典/翻译类噪声结果。

## 六、可继续扩展（对应 dsh 的更多机制）

- 多预设切换：TUI 里加 `/preset offline` 命令，热切换工具集。
- 流式输出：逐步渲染模型生成的文本。
- 爬虫 Agent：在当前网页读取基础上增加 URL 队列、去重和抓取范围限制。
- 新工具插件：继承 `Tool` 基类实现 `execute`，在 `main.py` 注册并挂到 `presets.yaml` 即可，循环代码不用改。
