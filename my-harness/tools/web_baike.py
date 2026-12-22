# -*- coding: utf-8 -*-
"""百度百科实体链：把口语/梗词解析成百科词条，再沿“提出者→学历”跳转取数。

设计原则（通用、不写死具体实体）：
- 用百度百科开放接口 `BaikeLemmaCardApi` 做“词条消歧/归并”（口语词 → 规范词条）。
- 开放接口摘要里常不含“提出者”，再用移动端 UA 抓 wap 版全文，从正文里按通用句式
  提取“提出者”，并顺带读出正文里内链的规范词条名。
- 再对提出者做一次开放接口解析，抽取学历/院校等背景字段。
- 对动宾短语，尝试去掉动词前缀或补“理论”生成候选词条名。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from urllib.request import Request

from core.tool_base import Tool
from tools import fetcher

_API = "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi"
_APPID = "379020"
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 Mobile/15E148"
)

# 非人物：提取“提出者”时，命中这些词要跳过，避免把“理论/观点”当成人名。
_PROPOSER_STOP = {
    "理论", "观点", "说法", "概念", "流行语", "热词", "网络", "视频", "内容",
    "文章", "研究", "论文", "报告", "话题", "三件套", "风潮", "趋势", "梗",
    "它的", "他的", "她的", "它的", "其", "该", "此", "这位", "一位", "这个",
    "那个", "它", "他", "她", "网友", "网民", "大家", "年轻人", "博主", "作者",
}

# “提出者”的通用句式，按优先级依次尝试。
_PROPOSER_PATTERNS = (
    re.compile(
        r"(?:博主|UP主|up主|主播|作者|达人|自媒体人|网红|网民|网友)?"
        r"([一-鿿]{2,6})\s*(?:发布视频|发布|发视频|首次提出|首先提出|首创|提出)"
    ),
    re.compile(r"(?:由|被)?\s*([一-鿿]{2,6})\s*(?:首先|首次|最早)?\s*提出"),
    re.compile(
        r"提出者[^。；\n]{0,40}?(?:博主|UP主|up主|主播|作者|达人|网红|教父)"
        r"\s*([一-鿿]{2,6})"
    ),
    re.compile(r"(?:博主|UP主|up主|主播|作者|达人|网红)\s*([一-鿿]{2,6})\s*(?:提出|首创|发布)"),
)

# “学历/院校”的通用句式。
_EDUCATION_PATTERNS = (
    re.compile(
        r"(?:留美|留学美国|赴美留学|留学|出国留学|海外留学|海归)"
        r"[^，。；\n]{0,20}"
    ),
    re.compile(r"(本科|硕士|博士|博士后|研究生|大专|中专|高中|初中)"),
    re.compile(r"毕业于?[^，。；]{0,25}(?:大学|学院|学校|中学)"),
    re.compile(r"([一-鿿A-Za-z·]{2,20}(?:大学|学院))"),
    re.compile(r"高材生"),
)

# 正文里的内链：<a href="/item/<词条名>[/<id>]">锚文本</a>，用锚文本反查规范词条名。
_LINK_RE = re.compile(r'href="/item/([^/"#?]+)(?:/\d+)?"[^>]*>([^<]{1,20})</a>')

# 常见动词前缀：口语动宾短语去掉动词再补“理论”试试。
_VERB_PREFIXES = set(
    "喝练睡吃玩做跳跑走看听写读说唱打踢游洗刷扫买卖穿戴拿放送收开关推拉提抬抱背摸抓挠拍切炒煮蒸学养"
)

# 词条 desc 里含这些字样，说明它更像“理论/梗”词条而不是普通词。
_THEORY_DESC_TERMS = ("理论", "梗", "流行语", "热词", "流行", "网络")


def _http_get(url: str, *, mobile: bool = False, retries: int = 1,
              referer: str = "https://baike.baidu.com/") -> str:
    """带浏览器指纹、同域限速与缓存的 GET；返回解码后的原始文本。

    走 tools.fetcher：UA 档位按站点自动选择，403/429 会换指纹并遵守
    Retry-After 退避；同一 URL 10 分钟内命中缓存，避免连续请求把 IP 打进黑名单。
    """
    result = fetcher.fetch(
        url,
        timeout=6,
        mobile=mobile,
        retries=retries,
        throttle=1.2,
        referer=referer,
        max_attempts=2,
    )
    if not result.ok:
        return ""
    if result.is_html or result.is_json or result.is_pdf:
        return fetcher.decode_body(result.raw)
    return result.text


def resolve(keyword: str) -> dict:
    """用开放接口把关键词归并到规范词条；返回 {} 表示没找到。"""
    url = (
        _API
        + "?scope=103&format=json&appid="
        + _APPID
        + "&none_enc=1&bk_key="
        + urllib.parse.quote(keyword)
    )
    raw = _http_get(url)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def noun_form_variants(term: str) -> list[str]:
    """给一个口语词生成候选词条名（保留原词、去动词前缀+理论、补理论等）。"""
    term = term.strip()
    if not term:
        return []
    variants = [term]
    if len(term) >= 3 and term[0] in _VERB_PREFIXES:
        variants.append(term[1:] + "理论")
        variants.append(term[1:])
    variants.append(term + "理论")
    variants.append(term + "梗")
    seen: list[str] = []
    for item in variants:
        if item and item not in seen:
            seen.append(item)
    return seen


def _theory_rank(data: dict) -> int:
    """越小越优先：标题带“理论”的规范词条最优；空壳短词条降权，
    避免浅层口语词条抢走规范词条。"""
    desc = str(data.get("desc") or "")
    title = str(data.get("title") or "")
    abstract = str(data.get("abstract") or "")
    stub = len(abstract) < 40
    if "理论" in title:
        return 0
    if any(t in desc for t in _THEORY_DESC_TERMS):
        return 2 if stub else 1
    if any(t in title for t in _THEORY_DESC_TERMS):
        return 3 if stub else 2
    return 4


def _strip_html(raw: str) -> tuple[str, dict[str, str]]:
    """去掉脚本/样式/标签，返回 (正文, 锚文本→规范词条名)。"""
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", raw)
    links: dict[str, str] = {}
    for lemma, anchor in _LINK_RE.findall(text):
        anchor = anchor.strip()
        lemma = urllib.parse.unquote(lemma)
        if anchor and anchor not in links:
            links[anchor] = lemma
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text, links


def _clean_proposer_name(name: str) -> bool:
    """人名合法性过滤：去掉代词/虚词/量词尾巴，避免“它的/这位”误判。"""
    if not name or len(name) < 2 or name in _PROPOSER_STOP:
        return False
    if name[-1] in "的是了位个们这那其":
        return False
    if any(name.endswith(w) for w in ("理论", "观点", "说法", "概念", "博主", "作者")):
        return False
    return True


def extract_proposer(text: str, links: dict[str, str] | None = None) -> str | None:
    """从词条正文/搜索摘要里提取提出者；命中内链时返回规范词条名。

    优先采信“提出者是…博主 X”这类明确句式，其次才是泛化的“X 提出”。
    对代词/虚词候选（它的、这位…）一律跳过。"""
    links = links or {}
    fallback: str | None = None
    for pattern in _PROPOSER_PATTERNS:
        for match in pattern.finditer(text):
            name = match.group(1)
            if not _clean_proposer_name(name):
                continue
            resolved = links.get(name, name)
            # 含“提出者”字样的明确句式优先级最高，直接返回。
            if "提出者" in match.group(0):
                return resolved
            if fallback is None:
                fallback = resolved
    return fallback


def extract_education(text: str) -> str | None:
    """从词条正文里提取学历/院校片段。"""
    for pattern in _EDUCATION_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(0).strip("，。； ")
    return None


def _lemma_text(data: dict) -> str:
    """把开放接口的摘要与卡片字段拼成一段可检索文本。"""
    parts = []
    title = data.get("title") or data.get("key")
    if title:
        parts.append(title)
    desc = data.get("desc")
    if desc:
        parts.append(desc)
    abstract = data.get("abstract")
    if abstract:
        parts.append(abstract)
    for item in data.get("card") or []:
        name = item.get("name")
        value = item.get("value") or item.get("format") or []
        value = value[0] if isinstance(value, list) and value else value
        if name and value:
            parts.append(f"{name}：{value}")
    return " ".join(parts)


def _search_proposer_evidence(term: str) -> str:
    """百度百科全文被反爬拦截（403）时的通用兜底：用搜索引擎检索
    “<词条> 提出者/博主/学历”，把命中的摘要原文返回，供实体链继续跳转。
    不写死任何实体，依赖搜索后端的相关性排序。"""
    try:
        from tools.web_search import WebSearchTool
    except Exception:
        return ""
    tool = WebSearchTool()
    chunks: list[str] = []
    for q in (f'"{term}" 提出者 博主', f'"{term}" 提出者 学历 简介'):
        try:
            out = tool.execute({"query": q, "max_results": 4})
        except Exception:
            continue
        if out and not out.startswith(("搜索失败", "搜索关键词为空", "搜索配置错误")):
            chunks.append(out)
        if len(chunks) >= 2:
            break
    return "\n".join(chunks)


_PROFILE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:"
    r"douyin\.com/user/[A-Za-z0-9_\-]+|"
    r"xiaohongshu\.com/user/profile/[0-9a-fA-F]{16,32}|"
    r"space\.bilibili\.com/\d+|"
    r"weibo\.com/(?:u|profile)/\d+|"
    r"m\.weibo\.cn/api/container/getIndex\?[^\s)\"'）]+"
    r")"
)


def _profile_notes(text: str, limit: int = 2) -> tuple[str, str | None]:
    """从搜索结果里发现抖音/小红书/B站/微博主页链接 -> 定向抓主页简介。"""
    urls: list[str] = []
    for m in _PROFILE_URL_RE.finditer(text or ""):
        u = m.group(0).rstrip("）)。，,")
        if not u.startswith("http"):
            u = "https://" + u
        if u not in urls:
            urls.append(u)
    if not urls:
        return "", None
    try:
        from tools.web_fetch import WebFetchTool
        tool = WebFetchTool()
    except Exception:
        return "", None
    notes: list[str] = []
    edu = None
    for u in urls[:limit]:
        try:
            res = tool.execute({"url": u, "max_chars": 3000})
        except Exception:
            continue
        if not res or res.startswith(("网页读取失败", "无法读取", "无效 URL", "不支持")):
            continue
        notes.append(res[:900])
        e = extract_education(res)
        if e and not edu:
            edu = e
    return "\n\n".join(notes), edu


def _person_background(name: str) -> tuple[str | None, str | None, str]:
    """人物背景兜底：百科搜索 + 抖音/小红书/B站/微博主页简介定向抓取（不写死人物）。
    返回 (规范词条名, 学历片段, 佐证文本)。"""
    try:
        from tools.web_search import WebSearchTool
    except Exception:
        return None, None, ""
    tool = WebSearchTool()
    ev_parts: list[str] = []
    try:
        ev = tool.execute({"query": f'"{name}" 学历 毕业院校 简介', "max_results": 5})
    except Exception:
        ev = ""
    if ev and not ev.startswith(("搜索失败", "搜索关键词为空", "搜索配置错误")):
        ev_parts.append(ev)
    canon = None
    for ev in ev_parts:
        m = re.search(r"([^\n]{2,20}?)_百度百科", ev)
        if m:
            cand = m.group(1).strip("- •·")
            if name in cand or cand in name or len(cand) >= 2:
                data = resolve(cand)
                if data and (data.get("title") or data.get("key")):
                    canon = data.get("title") or data.get("key")
                    edu = extract_education(_lemma_text(data))
                    if edu:
                        return canon, edu, "\n".join(ev_parts)
    profile_note, profile_edu = _profile_notes("\n".join(ev_parts))
    if not profile_note:
        # 首轮没有平台主页链接：补一轮面向短视频/种草平台的检索
        try:
            ev2 = tool.execute(
                {"query": f"{name} 抖音 小红书 B站 个人主页", "max_results": 5}
            )
        except Exception:
            ev2 = ""
        if ev2 and not ev2.startswith(("搜索失败", "搜索关键词为空", "搜索配置错误")):
            note2, edu2 = _profile_notes(ev2)
            if note2:
                profile_note, profile_edu = note2, profile_edu or edu2
                ev_parts.append(ev2)
    merged = "\n".join(ev_parts)
    if profile_note:
        merged = merged + "\n个人主页简介：\n" + profile_note
    if profile_edu:
        return canon, profile_edu, merged
    edu = None
    for ev in ev_parts:
        for block in re.split(r"\n- ", ev):
            if name in block:
                edu = extract_education(block)
                if edu:
                    break
        if edu:
            break
    return canon, edu, merged


def baike_chain(keyword: str, *, max_hops: int = 2) -> str:
    """多跳实体链：词条 → 提出者 → 提出者词条 → 学历。返回给模型看的文本。"""
    lines: list[str] = []
    seen: set[str] = set()

    # 第一跳：在候选词条名里挑一个最像“理论/梗”的消歧结果。
    candidates = []
    for variant in noun_form_variants(keyword):
        data = resolve(variant)
        if data and (data.get("title") or data.get("key")):
            candidates.append((_theory_rank(data), variant, data))
    if not candidates:
        return f"- 未在百科中找到「{keyword}」的规范词条。"
    candidates.sort(key=lambda item: (item[0], len(item[1])))
    _, _, data = candidates[0]

    current = data.get("title") or data.get("key") or keyword
    for hop in range(max_hops + 1):
        if current in seen:
            break
        seen.add(current)
        text = _lemma_text(data)
        lines.append(
            f"- 词条「{current}」（{data.get('desc') or '百科词条'}）：{text[:260]}"
        )

        if hop == 0:
            # 第一跳：先试开放接口摘要，找不到“提出者”再抓全文。
            proposer = extract_proposer(text)
            full_text = ""
            full_links: dict[str, str] = {}
            if proposer is None:
                raw = _http_get(
                    "https://baike.baidu.com/item/"
                    + urllib.parse.quote(current),
                    mobile=True,
                )
                if raw:
                    full_text, full_links = _strip_html(raw)
                    proposer = extract_proposer(full_text, full_links)
            if proposer is None:
                # 全文被反爬拦截或无提出者字段：用搜索摘要兜底（通用）。
                search_ev = _search_proposer_evidence(current)
                if search_ev:
                    lines.append("- 搜索佐证：\n" + search_ev[:900])
                    proposer = extract_proposer(search_ev)
            if proposer:
                lines.append(f"- 提出者：{proposer}")
                current = proposer
                data = resolve(proposer)
                if data and (data.get("title") or data.get("key")):
                    current = data.get("title") or data.get("key")
                    continue
                # resolve 不到提出者词条：搜索其百科规范名与学历（通用兜底）。
                canon, edu, ev = _person_background(proposer)
                if canon:
                    lines.append(f"- 提出者词条：{canon}")
                if edu:
                    lines.append(f"- 学历/背景：{edu}")
                if ev:
                    lines.append("- 人物佐证：\n" + ev[:700])
                break
            # 没有提出者信息，再看同页是否直接给出学历。
            if full_text:
                edu = extract_education(full_text)
                if edu:
                    lines.append(f"- 学历/背景：{edu}")
            break

        # 后续跳：在人物词条里找学历。
        edu = extract_education(text)
        if not edu:
            raw = _http_get(
                "https://baike.baidu.com/item/" + urllib.parse.quote(current),
                mobile=True,
            )
            if raw:
                full_text, _ = _strip_html(raw)
                edu = extract_education(full_text)
        if edu:
            lines.append(f"- 学历/背景：{edu}")
        break

    return "\n".join(lines)


class BaikeTool(Tool):
    """按关键词解析百度百科词条，并沿实体关系链（提出者→学历）取数。"""

    name = "web-baike"
    description = (
        "解析百度百科词条，把口语/网络词归并到规范词条，并可沿实体关系链"
        "（如某观点/作品的提出者、某人的学历背景）多跳取数。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "keyword": {
                "type": "string",
                "description": "要解析的词条或口语关键词（填写题目中的原词即可）。",
            }
        },
        "required": ["keyword"],
    }

    def execute(self, args: dict) -> str:
        keyword = str(args.get("keyword") or "").strip()
        if not keyword:
            return "参数 keyword 不能为空。"
        result = baike_chain(keyword)
        return result or "未在百科中找到相关信息。"

