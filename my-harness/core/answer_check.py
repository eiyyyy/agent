"""通用答案校验与抽取：判断答案是否真正回答了问题，并从证据里抽可核实答案。

与 question_profile 配合使用：profile 说明"这题要填哪些槽位"，
本模块负责 1) 证据里哪些槽位还缺（驱动补查）、2) 模型答案是否合格、
3) 模型没给出可用答案时，直接从证据里抽出一段有依据的答案。
纯规则实现，不联网、不调模型。
"""

from __future__ import annotations

import re

from core.question_profile import CJK, QuestionProfile

URL_RE = re.compile(r"^\s*(?:https?://|www\.)\S*\s*$")
REFUSAL_RE = re.compile(
    r"无法确定|不能确定|无法判断|无法核实|未能找到|未找到|没有找到|"
    r"证据不足|无法回答|未提及|未披露|抱歉|无法确认|未能确认|未给出|无法查证|未涉及|无法获取"
)

# 宽松匹配：用于判断"答案里是否包含该类型的值"
ANSWER_VALUE_PATTERNS: dict[str, str] = {
    "date": r"(?:19|20)\d{2}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}",
    "year": r"(?:19|20)\d{2}\s*年?",
    "code": r"(?<![\d.,])\d{1,6}(?![\d.,]|\s*年)",
    "count": r"\d[\d,\.]*\s*(?:万|亿|个|人|次|条|种|项|名)?",
    "money": r"\d[\d,\.]*\s*(?:美元|美金|元|港元|欧元|千|百万|万|亿|USD)?",
    "person": rf"[{CJK}]{{2,4}}",
    "org": rf"[{CJK}A-Za-z]{{2,20}}",
    "place": rf"[{CJK}]{{2,10}}",
    "attribute": rf"[{CJK}A-Za-z0-9]{{2,20}}",
    "list": rf"[；;、,，]|[{CJK}]{{2,}}",
    "definition": rf"[{CJK}]{{4,}}",
    "reason": rf"[{CJK}]{{6,}}",
    "text": rf"[{CJK}A-Za-z0-9]{{2,}}",
}

# 严格匹配：用于判断"证据里是否已经找到该槽位的值"（避免误判已满足）
EVIDENCE_VALUE_PATTERNS: dict[str, str] = {
    "date": r"(?:19|20)\d{2}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}",
    "year": r"(?:19|20)\d{2}\s*年",
    "code": r"(?:编号|序号|代码|文号|No\.?)\s*[:：是为]?\s*\d{1,8}|\d{1,8}\s*(?:号|项)",
    "count": r"(?:共|共计|累计|总计|总数|数量|回答数|回答总数|问题数|文章数|粉丝数|关注数|获赞数|播放量|阅读数)[^0-9]{0,10}\d[\d,\.]*(?:\s*(?:万|亿|个|人|次|条|种|项|名|篇|部|场))?|\d[\d,\.]*\s*(?:万|亿)?\s*(?:个|人|次|条|种|项|名|篇|部|场)",
    "money": r"\d[\d,\.]*\s*(?:美元|美金|港元|元|千|百万|万|亿|USD|thousand|million)",
    "person": rf"(?:提出者|作者|发明人|创始人|董事长|总裁|主席|负责人|导演|主演)"
              rf"\s*[:：是为]?\s*([{CJK}]{{2,4}})",
    "org": rf"(?:公司|机构|组织|大学|学校|单位|银行|博物馆)\s*[:：是为]?\s*([{CJK}A-Za-z]{{2,20}})",
    "place": rf"(?:位于|地处|所在地|地点)\s*[:：是为]?\s*([{CJK}]{{2,12}})",
    "attribute": rf"(?:学历|学位|专业|毕业|职位|职务|年龄|出生|籍贯|人口|面积|高度|长度)"
                 rf"\s*[:：是为]?\s*([{CJK}A-Za-z0-9]{{2,24}})",
    "list": rf"[；;、]",
    "definition": rf"(?:是指|指的是|定义为|意思是)[^。]{{4,}}",
    "reason": rf"(?:因为|由于|原因)[^。]{{4,}}",
    "text": rf"[{CJK}]{{4,}}",
}

SENT_SPLIT_RE = re.compile(r"[。！？!?\n]+")
NOISE_RE = re.compile(
    r"^(?:标题|URL|正文|图片链接|来源|网页|发布|摘要)\s*[：:]|"
    r"^https?://|^\s*-\s*[^\s]{1,20}$"
)
SECTION_RE = re.compile(r"^(附件文字|网页正文|核心实体检索|结构化开放数据|官方财报原文|百科实体链|搜索结果|补充检索)\s*[：:]\s*$")


def is_url(text: str) -> bool:
    return bool(URL_RE.match(text or ""))


def is_refusal(text: str) -> bool:
    return bool(REFUSAL_RE.search(text or ""))


def _clean_line(line: str) -> str:
    return line.strip(" 　·-*•>#" ).strip()


def answer_missing_slots(answer: str, profile: QuestionProfile) -> list[str]:
    """答案里缺失的槽位；空列表表示答案把该答的都答到了。"""
    if not answer or is_url(answer) or is_refusal(answer):
        return list(profile.slots) or [profile.answer_type]
    missing: list[str] = []
    for slot in profile.slots or [profile.answer_type]:
        pattern = ANSWER_VALUE_PATTERNS.get(slot, ANSWER_VALUE_PATTERNS["text"])
        if not re.search(pattern, answer, re.I):
            missing.append(slot)
    return missing


def answer_ok(answer: str, profile: QuestionProfile) -> tuple[bool, list[str]]:
    """合格 = 非空、非纯链接、非拒答、且覆盖主要槽位。"""
    if not answer or not answer.strip():
        return False, list(profile.slots) or [profile.answer_type]
    if is_url(answer.strip()):
        return False, list(profile.slots) or [profile.answer_type]
    # 检索说明/分节标题（如“社交平台定向检索（账号：…，平台：微博）：”）不是答案
    if re.match(
        r"^\s*(?:社交平台定向检索|定向检索|搜索结果|公开主页属性线索|公开主页属性结论)"
        r"[^。！？\n]{0,100}[:：]?\s*$",
        answer.strip(),
    ):
        return False, list(profile.slots) or [profile.answer_type]
    # 问比例/百分比/占比时，答案必须带百分比形式，避免被新闻里的年份数字骗过
    q_text = getattr(profile, "text", "") or ""
    if re.search(r"比例|百分比|占比", q_text) and not re.search(
        r"%|百分之|percent", answer, re.I
    ):
        return False, list(profile.slots) or [profile.answer_type]
    missing = answer_missing_slots(answer, profile)
    # 主槽位缺失即不合格；次要槽位缺失允许但会提示
    if profile.answer_type in missing:
        return False, missing
    return not is_refusal(answer), missing


def evidence_missing_slots(evidence: str, profile: QuestionProfile) -> list[str]:
    """证据里仍找不到值的槽位，用来决定是否需要补查。"""
    if not evidence:
        return list(profile.slots) or [profile.answer_type]
    missing: list[str] = []
    for slot in profile.slots or [profile.answer_type]:
        pattern = EVIDENCE_VALUE_PATTERNS.get(slot)
        if not pattern:
            continue
        if not re.search(pattern, evidence, re.I):
            missing.append(slot)
    return missing


def _score_sentence(sentence: str, profile: QuestionProfile) -> float:
    score = 0.0
    for term in profile.key_terms:
        if term and term.lower() in sentence.lower():
            score += 2.0
    primary = EVIDENCE_VALUE_PATTERNS.get(profile.answer_type)
    if primary and re.search(primary, sentence, re.I):
        score += 3.0
    for slot in profile.slots:
        pattern = EVIDENCE_VALUE_PATTERNS.get(slot)
        if pattern and re.search(pattern, sentence, re.I):
            score += 1.0
    if re.search(r"官方|年报|中期报告|公告|百科|词条|决议|标准", sentence):
        score += 0.5
    return score


def extract_answer(profile: QuestionProfile, evidence: str, max_len: int = 220) -> str:
    """从证据里挑出最能回答该题的一句，作为可核实的答案。

    只在模型不可用或答案不合格时启用；永远不返回裸链接。
    """
    if not evidence:
        return ""
    best, best_score = "", -1.0
    section = ""
    for raw_line in evidence.splitlines():
        line = raw_line.rstrip()
        head = SECTION_RE.match(line.strip())
        if head:
            section = head.group(1)
            continue
        for piece in SENT_SPLIT_RE.split(line):
            text = _clean_line(piece)
            if len(text) < 6 or NOISE_RE.search(text):
                continue
            if is_url(text) or is_refusal(text):
                continue
            score = _score_sentence(text, profile)
            if section in {"官方财报原文", "百科实体链", "附件文字"}:
                score += 1.5
            if score > best_score:
                best, best_score = text, score
    if not best or best_score < 3:
        # 没有命中任何槽位值或题目关键词的句子只是噪音（如 OCR 残片），
        # 不拿它替换模型回答。
        return ""
    if len(best) > max_len:
        # 截断时优先保留含答案值的片段
        pattern = EVIDENCE_VALUE_PATTERNS.get(profile.answer_type)
        if pattern:
            match = re.search(pattern, best, re.I)
            if match:
                start = max(0, match.start() - max_len // 3)
                best = best[start:start + max_len]
    return best.strip(" ，,；;：:")


def build_answer_prompt(profile: QuestionProfile, missing: list[str]) -> str:
    """把缺口变成给模型的明确约束，减少"答一部分"的情况。"""
    if not missing:
        return ""
    names = {
        "date": "日期（YYYY-MM-DD）", "year": "年份", "code": "编号",
        "count": "具体数量", "money": "金额（注明币种并换算到题目要求的单位）",
        "person": "人物姓名", "org": "机构全称", "place": "地点",
        "attribute": "对应属性值", "list": "各项分别列出",
        "definition": "定义要点", "reason": "原因要点",
    }
    wanted = "、".join(names.get(slot, slot) for slot in missing)
    return (
        f"证据中仍缺少：{wanted}。请只依据证据回答，"
        "确实没有就明确说明缺失，不要编造，不要只给链接。"
    )

# 证据分节 → 权威度权重（官方原文 > 结构化数据 > 搜索摘要）
SECTION_WEIGHT = {
    "官方财报原文": 3.0,
    "结构化开放数据": 2.5,
    "结构化实体": 2.5,
    "百科实体链": 2.0,
    "附件文字": 2.0,
    "补充检索": 1.2,
    "网页正文": 1.0,
    "核心实体检索": 1.0,
    "搜索结果": 0.6,
}


def value_candidates(
    profile: QuestionProfile,
    evidence: str,
    limit: int = 5,
    with_conflict: bool = False,
) -> list[str]:
    """统计证据里各候选值出现的加权次数，给模型一个"以证据为准"的锚点。

    同一个数值在官方原文里出现、只在搜索摘要里没出现，就该优先采用前者。
    """
    pattern = EVIDENCE_VALUE_PATTERNS.get(profile.answer_type)
    if not pattern or not evidence:
        return []
    scores: dict[str, float] = {}
    counts: dict[str, int] = {}
    section = ""
    year_like = re.compile(r"^(?:19|20)\d{2}(?:\s*年)?$")
    count_units = re.compile(r"个|人|次|条|种|项|名|篇|部|场|万|亿")
    money_units = re.compile(r"美元|美金|港元|元|USD|thousand|million|billion|千|百万|万|亿", re.I)
    for raw_line in evidence.splitlines():
        head = SECTION_RE.match(raw_line.strip())
        if head:
            section = head.group(1)
            continue
        weight = SECTION_WEIGHT.get(section, 0.8)
        for match in re.finditer(pattern, raw_line, re.I):
            raw_value = match.group(0)
            value = " ".join(raw_value.split())
            if profile.answer_type == "count":
                value = re.sub(
                    r"^(?:共|共计|累计|总计|总数|数量|回答数|回答总数|问题数|"
                    r"文章数|粉丝数|关注数|获赞数|播放量|阅读数)[^0-9]{0,10}",
                    "",
                    value,
                ).strip()
            if len(value) < 1:
                continue
            context = raw_line[max(0, match.start() - 20): match.end() + 20]
            # 数量/金额题里裸年份、日期片段经常只是发布时间或页码，不能当候选值
            if profile.answer_type in {"count", "money"}:
                numeric = re.sub(r"[^\d]", "", value.split()[0] if value else "")
                if year_like.match(value) or (
                    len(numeric) == 4 and numeric[:2] in {"19", "20"}
                ):
                    cue = count_units if profile.answer_type == "count" else money_units
                    if not cue.search(context):
                        continue
            score = weight
            terms = [t for t in (getattr(profile, "key_terms", None) or []) if len(t) >= 2]
            if any(t in context for t in terms):
                score += 0.8
            scores[value] = scores.get(value, 0.0) + score
            counts[value] = counts.get(value, 0) + 1
    if not scores:
        return []
    ranked = sorted(scores.items(), key=lambda item: (-item[1], -counts[item[0]]))
    lines: list[str] = []
    for value, score in ranked[:limit]:
        lines.append(f"{value}（出现 {counts[value]} 次，权重 {score:.1f}）")
    if (
        with_conflict
        and len(ranked) >= 2
        and ranked[1][1] >= ranked[0][1] * 0.6
    ):
        lines.append(
            "（注意：证据中存在相互矛盾或含义不同的候选值，请结合问题所问的"
            "指标、单位和上下文选择，不要只按出现次数或裸数字判断）"
        )
    return lines


_COUNT_UNIT_RE = re.compile(
    r"(?:多少|几)\s*(条|篇|个|项|名|人|次|份|则|页|所|台|部|家|座|位|种|门|场)"
)
_REFUSAL_ONLY_RE = re.compile(
    r"无法确定|不能确定|无法判断|无法核实|未能确认|未找到|没有找到|"
    r"未检索到|无法查证|无法确认|信息不足|证据不足"
)


def _looks_multi_part_question(question: str) -> bool:
    q = question or ""
    if len(re.findall(r"[？?]", q)) >= 2:
        return True
    return bool(
        re.search(
            r"分别|再查|再看|以及|各自|哪两|哪几|哪几个|几项|两个问题|"
            r"三项|两点|各是什么|各是多少",
            q,
        )
    )


def normalize_answer_format(
    question: str, answer: str, answer_type: str = ""
) -> str:
    """规范最终答案的外壳与计数写法，不改变答案内容本身。

    - 去掉“根据证据：/综上所述，/答案是：”等引导语和来源括注；
    - 纯拒绝回答统一成“无法确定”，多子问中的部分拒绝保持原样；
    - 多子问的短答案统一用中文分号分隔；
    - 计数题去掉“共/约/左右”等模糊词，并在裸数字后补问题中的量词。
    """
    text = (answer or "").strip()
    if not text:
        return text
    text = re.sub(
        r"^(?:好的[，,。!\s]*)?(?:根据(?:以上|上述|所给|现有|检索到的?|提供的?)?"
        r"(?:证据|资料|材料|内容|信息|结果|网页)[，,：:]\s*)+",
        "",
        text,
    )
    text = re.sub(r"^(?:综上所述|综上|由此可见|因此|所以|由此)[，,：:]?\s*", "", text)
    text = re.sub(
        r"^(?:最终答案|参考答案|答案|回答|结论|答)(?:是|为)?\s*[：:,，]?\s*",
        "",
        text,
    )
    text = re.sub(
        r"[（(【\[]\s*(?:来源|信息来源|数据来源|证据|根据|网页|链接|引用|参考)"
        r"[^）)】\]]{0,90}[）)】\]]?",
        "",
        text,
    )
    text = re.sub(r"\s{2,}", " ", text).strip(" \t\r\n；;，,。")
    if len(text) >= 2 and (
        (text[0] == text[-1] and text[0] in "\"'“”‘’")
        or (text[0] == "“" and text[-1] == "”")
    ):
        inner = text[1:-1].strip()
        if inner:
            text = inner

    segments = [s.strip(" \t；;") for s in re.split(r"[；;\n]+", text) if s.strip()]
    if segments and all(_REFUSAL_ONLY_RE.search(s) for s in segments):
        return "无法确定"

    if _looks_multi_part_question(question):
        parts = [s.strip() for s in re.split(r"[；;\n]+", text) if s.strip()]
        if len(parts) >= 2:
            parts = [
                "无法确定"
                if len(s) <= 32 and _REFUSAL_ONLY_RE.search(s)
                else s
                for s in parts
            ]
            text = "；".join(parts)
        # 只对短值型答案把中文逗号提升为分号，避免误改解释性长句
        if (
            len(text) <= 80
            and "，" in text
            and all(len(s) <= 28 for s in re.split(r"[，,；;]", text))
        ):
            text = text.replace("，", "；")

    unit_match = _COUNT_UNIT_RE.search(question or "")
    if answer_type == "count" or unit_match:
        text = re.sub(r"^(?:大约|大概|约|共计|总计|共|总共)\s*", "", text).strip()
        text = re.sub(r"\s*(?:左右|多|余)$", "", text).strip()
        text = re.sub(
            r"(\d)\s+(条|篇|个|项|名|人|次|份|则|页|所|台|部|家|座|位|种|门|场)",
            r"\1\2",
            text,
        )
        unit = unit_match.group(1) if unit_match else ""
        if unit and re.fullmatch(r"[0-9][0-9,]*", text):
            text = text + unit
    return text.strip(" \t\r\n；;，,。")
