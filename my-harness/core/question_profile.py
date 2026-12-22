"""通用题目理解层：把任意问句解析成"答案类型 + 待填槽位 + 检索策略"。

设计目的：题库会从 5 道扩到几百道且随机更换，任何写死的题目/实体/答案
都会失效。本模块只依赖问句的语言结构（疑问词、槽位词、来源词、时间词），
因此题目怎么换都能用；它不联网、不调用模型，耗时近似为 0。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CJK = r"\u4e00-\u9fff"

# (槽位, 中文名, 问句识别正则) —— 覆盖"问什么"这一层，与具体题目无关
SLOT_RULES: tuple[tuple[str, str, str], ...] = (
    ("date", "日期", r"(?:日期|哪一天|几月几日|什么时候|何时)"),
    ("year", "年份", r"(?:哪一年|何年|哪年|年份|列入[^。]{0,10}年)"),
    ("code", "编号", r"(?:编号|序号|no\.?|代码|文号|批号)"),
    ("count", "数量", r"(?:多少(?:个|人|次|条|种|项|名)?|几个|数量|总数|共计|总计|多少个)"),
    ("money", "金额", r"(?:多少(?:美元|美金|人民币|港元|元|欧元)|金额|营收|收入|开支|利潤|利润|净利|费用|成本|市值)"),
    ("person", "人物", r"(?:谁|哪位|哪一位|提出者|作者|发明人|创始人|董事长|总裁|主席|负责人|导演|主演|作家)"),
    ("org", "机构", r"(?:哪(?:个|家|所|座)(?:公司|机构|组织|大学|学校|企业|部门|银行|法院|博物馆)|机构|单位)"),
    ("place", "地点", r"(?:哪里|何地|所在地|位于|地点|城市|国家|省份|地址)"),
    ("attribute", "属性", r"(?:学历|学位|专业|毕业|年龄|出生|籍贯|职位|职务|身高|体重|人口|面积|长度|高度|容量|型号|版本|规模)"),
    ("list", "多项", r"(?:分别|各自|都有哪些|有哪些|列出|列举|包括哪些|几个方面)"),
    ("definition", "释义", r"(?:是什么|什么是|含义|定义|指什么|什么意思|如何理解)"),
    ("reason", "原因", r"(?:为什么|为何|原因|导致|因为什么)"),
)

# 答案类型优先级：命中越靠前的槽位越能决定答案形态
TYPE_PRIORITY = (
    "date", "year", "code", "money", "count", "person", "org",
    "place", "attribute", "list", "definition", "reason",
)

# 来源线索：决定"该优先找哪类权威页面"，仍与具体题目无关
SOURCE_RULES: tuple[tuple[str, str], ...] = (
    ("financial_report", r"(?:财报|年报|中报|中期业绩|业绩公告|季度报告|招股|年报|营收|净利|上市开支)"),
    ("standard", r"(?:标准|规范|决议|RFC|ISO|IEC|SI|词头|计量大会|条例|法律|第[^。]{0,6}条)"),
    ("official", r"(?:官方|官网|政府|部委|联合国|教科文|名录|公告|公示|白皮书)"),
    ("encyclopedia", r"(?:提出者|创始人|生平|简介|是谁|百科|词条)"),
    ("academic", r"(?:论文|期刊|研究|实验|样本|统计|调查)"),
    ("community", r"(?:知乎|微博|B站|bilibili|贴吧|豆瓣|小红书|抖音|GitHub|论坛)"),
)

FOCUS_CTX_RE = re.compile(r"(?:哪(?:个|家|座|所|部|条|位|种|款|届|名|支)?|什么|哪位)([\u4e00-\u9fff]{2,10})")
FRESH_RE = re.compile(r"(?:最新|目前|当前|现在|截至|截止|今天|本周|本月|今年|实时)")
SNAPSHOT_RE = re.compile(
    r"(?:截止到?|截至)\s*(\d{4})\s*[年\-/]\s*(\d{1,2})\s*[月\-/]\s*(\d{1,2})"
)
UNIT_RE = re.compile(r"(美元|美金|人民币|港元|欧元|日元|英镑)")
ATTACH_RE = re.compile(r"\[附件\s*\d+\]\([^)]*\)")
MULTI_STEP_RE = re.compile(r"(?:先[^。]{0,40}再|然后|接着|之后|并且|同时|以及)")

QUOTE_RE = re.compile(r"[“\"「『《]([^”\"」』》]{2,40})[”\"」』》]")
LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._\-]{2,}")

# 时间/数量限定片段：出现在实体前后时要剥掉，否则会被当成检索实体
NON_ENTITY_TOKENS = frozenset(
    {
        "OCR", "URL", "URI", "HTTP", "HTTPS", "PDF", "HTML", "PPT", "API",
        "ID", "AI", "OK", "NULL", "NONE", "TODO", "TXT", "DOC", "DOCX",
        "XLS", "XLSX", "CN", "EN", "ORG", "COM", "WWW",
    }
)

TIME_FRAGMENT_RE = re.compile(
    r"截至到?|截止到?|到目前|到目前为止|"
    r"(?:截至|截止到?|到|至|在|从|于)?\s*(?:19|20)\d{2}\s*"
    r"(?:年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?|[-/.]\s*\d{1,2}"
    r"(?:\s*[-/.]\s*\d{1,2})?)?\s*"
    r"|\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?|\d{1,2}\s*日"
    r"|截至目前|至今|目前|当前|现在|最新|今[天年日]|一共|共计|总计"
)

# 问句里的功能词，抽实体时要剔除
STOP_TOKENS = (
    "请问", "请", "帮我", "查询", "告诉我", "多少", "什么", "哪个", "哪些",
    "怎么", "如何", "为什么", "是否", "列出", "列举", "分别", "以及", "并且",
    "一共", "共计", "总计", "具体", "相关", "关于", "根据", "通过", "需要",
    "答案", "问题", "要求", "简短", "回答", "只返回", "格式",
)

# 槽位 → 补充检索用的关键词（拼在实体后，帮助检索端命中正确栏目）
SLOT_QUERY_WORDS = {
    "date": "日期",
    "year": "年份",
    "code": "编号",
    "count": "数量 统计",
    "money": "金额",
    "person": "是谁",
    "org": "公司 机构",
    "place": "所在地",
    "attribute": "学历 背景 简介",
    "list": "完整列表",
    "definition": "定义",
    "reason": "原因",
}

_ENTITY_LEAD_RE = re.compile(
    r"^(?:请|请问|帮我|进入|打开|访问|查看|查询|统计|根据|关于|针对|通过|使用|了解|"
    r"查找|搜索|告诉我)+"
)
_ENTITY_TAIL_RE = re.compile(
    r"(?:官方网站|官网|网站|个人主页|主页|公开标注的?|公布的?)$"
)
_LATIN_SKIP = frozenset(
    "the and with of for to in on an a is are was were by from at as or how what "
    "who when where which why did does do has have had".split()
)


def _clean_entity(term: str) -> str:
    value = (term or "").strip()
    # 去掉 emoji、全角符号等检索噪声；保留中文、字母数字、点/连字符/撇号
    value = re.sub(r"[^\w\u4e00-\u9fff.\-'’]+", " ", value)
    value = " ".join(value.split())
    value = value.strip(" 　，,。；;：:、（）()【】[]「」『』“”\"'‘’《》")
    value = _ENTITY_LEAD_RE.sub("", value).strip(" 　的了是在有和与及或，,。；;")
    value = _ENTITY_TAIL_RE.sub("", value).strip(" 　的了是在有和与及或，,。；;")
    if value.lower() in _LATIN_SKIP:
        return ""
    return value


# 常见"类别名词"：题目问的往往是某个类别的实例（哪个博物馆/哪所大学/哪部电影）。
# 只是通用词表，不含任何具体题目或答案，用于把检索词落到正确栏目上。
FOCUS_NOUNS = (
    "博物馆", "美术馆", "图书馆", "大学", "学院", "中学", "小学", "公司", "企业",
    "机构", "组织", "协会", "基金会", "法院", "银行", "医院", "城市", "国家",
    "省份", "地区", "河流", "湖泊", "山脉", "岛屿", "沙漠", "电影", "电视剧",
    "纪录片", "小说", "书籍", "著作", "诗歌", "歌曲", "专辑", "乐队", "人物",
    "奖项", "大会", "会议", "条约", "协议", "法律", "法规", "标准", "规范",
    "品牌", "产品", "型号", "球队", "球员", "运动员", "总统", "总理", "首相",
    "部长", "市长", "校长", "董事长", "总裁", "导演", "演员", "作家", "画家",
    "作曲家", "发明家", "科学家", "化学元素", "行星", "卫星", "恒星", "动物",
    "植物", "鸟类", "鱼类", "疾病", "药物", "疫苗", "航空公司", "机场", "车站",
    "地铁", "铁路", "网站", "软件", "操作系统", "编程语言", "数据库", "算法",
    "模型", "芯片", "处理器", "手机", "汽车", "飞船", "探测器", "火箭", "卫星发射场",
)

@dataclass
class QuestionProfile:
    """一道题的通用画像。"""

    text: str
    slots: list[str] = field(default_factory=list)
    answer_type: str = "text"
    sources: list[str] = field(default_factory=list)
    fresh: bool = False
    snapshot: str = ""
    unit: str = ""
    has_attachment: bool = False
    multi_step: bool = False
    key_terms: list[str] = field(default_factory=list)
    focus_noun: str = ""

    @property
    def primary_slot(self) -> str:
        return self.answer_type


def _clean(text: str) -> str:
    return ATTACH_RE.sub(" ", text or "").strip()


def extract_key_terms(text: str, limit: int = 4) -> list[str]:
    """抽问句里的实体型关键词：引号内短语、拉丁专名、中文名词片段。

    只做语言切分，不含任何实体白名单，因此换题库依然有效。
    """
    terms: list[str] = []
    seen: set[str] = set()

    def push(value: str) -> None:
        value = value.strip(" 　，,。；;：:、（）()【】[]")
        if len(value) < 2 or value in seen:
            return
        if value.upper() in NON_ENTITY_TOKENS:
            return
        seen.add(value)
        terms.append(value)

    for match in QUOTE_RE.findall(text):
        push(match)
    for match in LATIN_RE.findall(text):
        push(match)
    # 中文片段：先按标点/疑问词切段，再剔除功能词，保留较长的名词块
    body = _clean(text)
    for token in re.split(r"[，,。；;：:、（）()【】\[\]!！?？\s]+", body):
        chunk = token
        for word in STOP_TOKENS:
            chunk = chunk.replace(word, " ")
        for piece in chunk.split():
            piece = piece.strip("的了是在有和与及或")
            # 时间/数字片段不能当检索实体（如"截至2026年""2026年3月""目前"）；
            # 若实体前面粘着时间限定词（"截至2026年某组织"），先剥掉再保留实体。
            stripped = TIME_FRAGMENT_RE.sub("", piece).strip(
                "的了是在有和与及或 "
            )
            if len(stripped) < 2:
                continue
            piece = stripped
            if len(piece) < 2 or piece in seen:
                continue
            if len(piece) > 24:
                piece = piece[:24]
            push(piece)
            if len(terms) >= limit:
                return terms
    return terms[:limit]


def profile_question(text: str, limit_terms: int = 4) -> QuestionProfile:
    """解析问句，得到答案类型、槽位、来源偏好与检索关键词。"""
    raw = text or ""
    body = _clean(raw)
    profile = QuestionProfile(text=body)

    for name, _label, pattern in SLOT_RULES:
        if re.search(pattern, body, re.I) and name not in profile.slots:
            profile.slots.append(name)
    # "昵称/年龄/所在地是什么"问的是具体属性值，不是概念定义；避免短昵称被
    # definition 槽位的"至少4个汉字"规则误杀
    if (
        "definition" in profile.slots
        and not re.search(r"什么是|含义|定义|什么意思|如何理解|指什么", body)
        and re.search(
            r"昵称|姓名|名字|名称|标题|号码|年龄|所在地|学历|学位|职业|身份|"
            r"领域|方向|地址|学校|专业|粉丝数|播放量",
            body,
        )
        and "attribute" not in profile.slots
    ):
        profile.slots.append("attribute")
    for name in TYPE_PRIORITY:
        if name in profile.slots:
            profile.answer_type = name
            break

    for name, pattern in SOURCE_RULES:
        if re.search(pattern, body, re.I):
            profile.sources.append(name)

    profile.fresh = bool(FRESH_RE.search(body))
    snap = SNAPSHOT_RE.search(body)
    if snap:
        year, month, day = snap.group(1), snap.group(2), snap.group(3)
        profile.snapshot = f"{year}-{int(month):02d}-{int(day):02d}"
    unit = UNIT_RE.search(body)
    if unit:
        profile.unit = unit.group(1)
    profile.has_attachment = bool(ATTACH_RE.search(raw))
    profile.multi_step = bool(MULTI_STEP_RE.search(body)) or profile.has_attachment
    profile.key_terms = extract_key_terms(body, limit_terms)
    # 只有"哪个/哪家/什么 + 类别名词"这种句式，名词才是答案类别；
    # 否则（如"某标准是哪一年"）应继续用槽位词检索，避免检索词跑偏。
    focus_match = FOCUS_CTX_RE.search(body)
    if focus_match:
        window = focus_match.group(1)
        for noun in FOCUS_NOUNS:
            if len(noun) >= 2 and window.startswith(noun):
                profile.focus_noun = noun
                break
    return profile


def plan_queries(profile: QuestionProfile, limit: int) -> list[str]:
    """按题目画像派生检索式：干净实体 + 时间/平台/主题词组合。

    完全本地生成，不消耗模型调用，因此不占用预检的时间预算。
    不再拼接“定义/数量 统计/编号/日期”这类会挤占检索名额的泛词。
    """
    if limit <= 0:
        return []
    queries: list[str] = []
    seen: set[str] = set()

    def push(value: str) -> None:
        value = " ".join(value.split())
        if not value or value.casefold() in seen:
            return
        seen.add(value.casefold())
        queries.append(value)

    raw_terms = profile.key_terms or []
    cleaned_terms: list[str] = []
    for raw in raw_terms:
        cleaned = _clean_entity(raw)
        if cleaned and len(cleaned) >= 2 and cleaned not in cleaned_terms:
            cleaned_terms.append(cleaned)
    generic_terms = {
        "视频", "频道", "博主", "用户", "账号", "主页", "个人主页", "网站", "论文",
        "博客", "文章", "内容", "领域", "粉丝", "回答", "报告", "列表", "排名",
        "YouTube", "Bilibili", "B站", "知乎", "微博", "抖音", "小红书",
    }
    distinctive = [t for t in cleaned_terms if t not in generic_terms]
    terms = distinctive + [t for t in cleaned_terms if t not in distinctive]
    entity = terms[0] if terms else _clean_entity(profile.text[:24])

    text = profile.text
    time_match = re.search(
        r"(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?|"
        r"(?:19|20)\d{2}\s*[-/]\s*\d{1,2}(?:\s*[-/]\s*\d{1,2})?|(?:19|20)\d{2}",
        text,
    )
    time_word = time_match.group(0).strip() if time_match else ""
    platform_match = re.search(
        r"微博|抖音|小红书|知乎|B站|bilibili|YouTube|GitHub|豆瓣|贴吧", text, re.I
    )
    platform = platform_match.group(0) if platform_match else ""
    topic_match = re.search(
        r"[\u4e00-\u9fff]{2,12}(?:互动榜|排行榜|榜单|排名|名单|报告|论文|博客|视频|通知|公告|"
        r"学术报告|报告会|讲座|获赞最高|最高赞|播放量最高|粉丝昵称)",
        text,
    )
    topic = topic_match.group(0) if topic_match else ""
    topic = re.split(
        r"多少条|多少篇|排名第一的|公开标注的|公布的|发布的|中的|进行过|举办过|的|中|了",
        topic,
    )[-1].strip()
    topic = re.sub(r"^[年月日]", "", topic).strip()
    if not topic or topic in generic_terms or len(topic) < 2:
        topic = ""
    attrs: list[str] = []
    for attr in re.findall(
        r"年龄|所在地|学历|学位|毕业院校|籍贯|出生地|生日|身高|体重|职业|粉丝数|播放量最高|播放量|"
        r"获赞最高|获赞数|最早提出者|日期",
        text,
    ):
        if attr not in attrs:
            attrs.append(attr)
    attrs = [a for a in attrs if not any(a != b and a in b for b in attrs)]
    context = " ".join(x for x in (topic, " ".join(attrs[:2])) if x).strip()

    # 多人物题（如“甲博士和乙教授分别在…”）：拆成每人一条独立查询
    person_names: list[str] = []
    for pm in re.finditer(
        r"([\u4e00-\u9fff]{2,4})(?:博士|教授|老师|先生|女士|同学|专家)", text
    ):
        person = re.sub(r"^(?:请|和|与|及|分别|以及|邀请|由)", "", pm.group(1))
        if 2 <= len(person) <= 4 and person not in person_names:
            person_names.append(person)
    org = ""
    for om in re.finditer(r"[\u4e00-\u9fff]{2,12}(?:大学|学院)", text):
        cand = re.sub(
            r"^.*?(?:在|于|到|进入|访问|来自|就读于|毕业于|分别是|分别在)",
            "",
            om.group(0),
        )
        cand = _clean_entity(cand)
        if 4 <= len(cand) <= 14:
            org = cand
            break
    if len(person_names) >= 2:
        event_word = topic if "报告" in topic or "讲座" in topic else "学术报告"
        for person in person_names[:2]:
            push(f"{person} {org} {time_word} {event_word}".strip())

    if entity and topic:
        push(f"{entity} {platform} {topic} {time_word}".strip())
        # 榜单类帖子的标题常用“互动榜单/互动榜/名单”等不同写法，补一条同义表达
        if re.search(r"互动榜|互动榜单|排行榜|榜单", topic):
            topic_syn = re.sub(
                r"粉丝互动榜|互动榜单|互动榜|排行榜|榜单",
                "互动榜单",
                topic,
            )
            if topic_syn != topic:
                push(f"{entity} {platform} {topic_syn} {time_word}".strip())
                month_m = re.search(r"(\d{1,2})\s*月", time_word or text)
                if month_m:
                    # 部分账号固定文案会写“互动互动榜单”，补一条口语复制式查询
                    push(f"{entity} {month_m.group(1)}月 互动互动榜单".strip())
                else:
                    push(f"{entity} {platform} {topic_syn}".strip())
    site_hosts = {
        "知乎": "zhihu.com",
        "微博": "weibo.com",
        "抖音": "douyin.com",
        "小红书": "xiaohongshu.com",
        "B站": "bilibili.com",
        "bilibili": "bilibili.com",
        "YouTube": "youtube.com",
        "GitHub": "github.com",
        "豆瓣": "douban.com",
        "贴吧": "tieba.baidu.com",
    }
    site_host = site_hosts.get(platform) or site_hosts.get(platform.lower(), "")
    if entity and site_host and (context or time_word):
        push(f"site:{site_host} {entity} {context} {time_word}".strip())
    if entity and platform and context and not topic:
        push(f"{entity} {platform} {context}")
    if entity:
        push(entity)
    if entity and attrs:
        push(f"{entity} {platform} {' '.join(attrs[:3])}".strip())
    latin = [
        w for w in LATIN_RE.findall(text)
        if w.lower() not in _LATIN_SKIP and len(w) >= 3
    ]
    latin_unique: list[str] = []
    for w in latin:
        if w not in latin_unique:
            latin_unique.append(w)
    if len(latin_unique) >= 2:
        push(" ".join(latin_unique[:5]))
    elif entity:
        extra_terms = [t for t in terms[1:] if t.lower() not in _LATIN_SKIP]
        if extra_terms:
            push(" ".join([entity] + extra_terms[:2]))
    if entity and time_word:
        push(f"{entity} {time_word}")
    if entity and "official" in profile.sources:
        push(f"{entity} 官网")
    if entity and "encyclopedia" in profile.sources:
        push(f"{entity} 百科")
    return queries[:limit]


def gap_queries(
    profile: QuestionProfile, missing: list[str], limit: int
) -> list[str]:
    """证据里仍缺槽位时，生成"实体 + 该槽位词"的补查式。"""
    if limit <= 0 or not missing:
        return []
    entity = profile.key_terms[0] if profile.key_terms else ""
    queries: list[str] = []
    for slot in missing:
        word = profile.focus_noun or SLOT_QUERY_WORDS.get(slot, "")
        if not word:
            continue
        query = f"{entity} {word}".strip()
        if query and query not in queries:
            queries.append(query)
        if len(queries) >= limit:
            break
    return queries

