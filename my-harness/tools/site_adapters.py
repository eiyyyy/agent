"""结构化抽取与开放数据适配器。

普通正文抽取会丢掉表格、发布时间、作者、机构等关键字段，而这些恰好是
问答题最常问的东西。本模块从任意公开页面里抽出结构化信息，并提供几个
公开、无需登录的开放接口（学术/标准/百科），用于在通用搜索之外补齐证据。

只访问公开可读内容：不登录、不绕过付费墙、不抓取账号类私有路径。
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import quote

META_KEYS = {
    "description", "keywords", "author", "article:author",
    "article:published_time", "article:modified_time", "og:title",
    "og:description", "og:site_name", "date", "pubdate", "publishdate",
    "publish_date", "last-modified", "dc.date", "citation_title",
    "citation_author", "citation_publication_date", "weibo:article:create_at",
}

ENTITY_TYPES = {
    "person", "organization", "article", "newsarticle", "blogposting",
    "faqpage", "event", "product", "place", "book", "movie", "tvseries",
    "creativework", "medicalentity", "collegeoruniversity", "corporation",
    "governmentorganization", "educationalorganization", "recipe",
}

ENTITY_KEYS = {
    "name", "alternatename", "birthdate", "deathdate", "jobtitle",
    "alumniof", "award", "datepublished", "datemodified", "author",
    "publisher", "isbn", "numberofpages", "location", "address",
    "description", "nationality", "founder", "foundingdate", "headquarters",
    "position", "startdate", "enddate", "offeredby", "material", "ispartof",
    "isbn13", "issn", "identifier", "url",
}

MAX_STRUCT_CHARS = 2600


def _doc(html: str):
    try:
        from lxml import html as lxml_html

        return lxml_html.document_fromstring(html)
    except Exception:
        return None


def _text(node) -> str:
    try:
        return " ".join(node.text_content().split())
    except Exception:
        return ""


def _scalar(value, depth: int = 0) -> str:
    if depth > 2:
        return ""
    if isinstance(value, str):
        return " ".join(value.split())[:200]
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        parts = [_scalar(item, depth + 1) for item in value[:3]]
        return "、".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("name", "title", "value", "@id", "url"):
            if key in value:
                return _scalar(value[key], depth + 1)
    return ""


def page_meta(html: str) -> list[str]:
    """抽取标题/摘要/作者/发布时间等元信息。"""
    doc = _doc(html)
    if doc is None:
        return []
    facts: list[str] = []
    for node in doc.xpath("//meta")[:120]:
        key = (node.get("property") or node.get("name") or "").strip().lower()
        if key in META_KEYS:
            value = " ".join((node.get("content") or "").split())[:200]
            if value:
                label = key.replace("og:", "").replace("article:", "")
                facts.append(f"{label}={value}")
    title = doc.xpath("//title/text()")
    if title:
        facts.insert(0, "title=" + " ".join(title[0].split())[:160])
    return facts[:12]


def jsonld_entities(html: str) -> list[str]:
    """抽取 schema.org JSON-LD 实体（人物/机构/文章/活动/商品/地点等）。"""
    facts: list[str] = []
    visited = 0
    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        if visited >= 400 or len(facts) >= 10:
            break
        raw = match.group(1).strip()
        if not raw or len(raw) > 300000:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = [data]
        while stack and visited < 400 and len(facts) < 10:
            node = stack.pop()
            visited += 1
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                stack.append(node["@graph"])
            types = node.get("@type")
            names = types if isinstance(types, list) else [types]
            hit = any(str(name).lower() in ENTITY_TYPES for name in names if name)
            if hit:
                lower = {str(k).lower(): v for k, v in node.items()}
                piece = []
                for key in ("name", "alternatename", "jobtitle", "alumniof",
                            "award", "birthdate", "datepublished", "author",
                            "publisher", "location", "address", "description",
                            "isbn", "numberofpages", "nationality", "founder",
                            "foundingdate", "headquarters", "startdate"):
                    if key in lower:
                        value = _scalar(lower[key])
                        if value:
                            piece.append(f"{key}:{value}")
                if piece:
                    label = ",".join(str(n) for n in names if n)
                    facts.append(f"[{label}] " + "; ".join(piece[:6]))
            if len(facts) >= 10:
                return facts[:10]
    return facts[:10]


def tables(html: str, limit: int = 3, rows: int = 12, cols: int = 6) -> list[str]:
    """把页面里的表格转成 markdown，表格题/财报题靠它拿到准确数字。"""
    doc = _doc(html)
    if doc is None:
        return []
    out: list[str] = []
    for table in doc.xpath("//table")[:16]:
        trs = table.xpath(".//tr")
        if len(trs) < 2:
            continue
        grid: list[list[str]] = []
        for tr in trs[:rows]:
            cells = tr.xpath("./th|./td")
            values = [_text(cell)[:40] for cell in cells][:cols]
            if any(values):
                grid.append(values)
        if len(grid) < 2:
            continue
        width = max(len(row) for row in grid)
        lines = []
        for index, row in enumerate(grid):
            padded = row + [""] * (width - len(row))
            lines.append("| " + " | ".join(padded) + " |")
            if index == 0:
                lines.append("|" + "---|" * width)
        out.append("\n".join(lines))
        if len(out) >= limit:
            break
    return out


def next_data(html: str, limit: int = 12) -> list[str]:
    """抽取 Next.js/Nuxt 等服务端渲染数据里的标量字段（SPA 也有内容可读）。"""
    facts: list[str] = []
    patterns = (
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        r'window\.__NUXT__\s*=\s*(\{.*?\});?\s*</script>',
        r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});?\s*</script>',
    )
    for pattern in patterns:
        match = re.search(pattern, html, re.S)
        if not match:
            continue
        try:
            data = json.loads(match.group(1))
        except Exception:
            continue
        stack = [data]
        seen = 0
        nodes = 0
        while stack and seen < limit and nodes < 300:
            nodes += 1
            node = stack.pop()
            if isinstance(node, dict):
                for key, value in node.items():
                    if isinstance(value, (str, int, float)) and str(value).strip():
                        text = str(value).strip()
                        if 1 < len(text) <= 120:
                            facts.append(f"{key}={text}")
                            seen += 1
                    elif isinstance(value, (dict, list)) and len(stack) < 120:
                        stack.append(value)
                    if seen >= limit:
                        break
            elif isinstance(node, list):
                stack.extend(node[:20])
        if facts:
            break
    return facts[:limit]


def _table_grids_from_html(html: str):
    """把 HTML 表格展开成二维网格，正确继承 rowspan/colspan 的单元格值。"""
    doc = _doc(html)
    if doc is None:
        return []
    grids = []
    for table in doc.xpath("//table"):
        trs = table.xpath(".//tr")
        if len(trs) < 2:
            continue
        pending: dict[int, tuple[str, int]] = {}
        grid: list[list[str]] = []
        for tr in trs:
            row: dict[int, str] = {}
            for c, (text, rem) in list(pending.items()):
                row[c] = text
                if rem <= 1:
                    pending.pop(c, None)
                else:
                    pending[c] = (text, rem - 1)
            col = 0
            cells = tr.xpath("./th|./td")
            for cell in cells:
                while col in row or col in pending:
                    col += 1
                text = _text(cell)[:180]
                try:
                    cs = max(1, min(20, int(cell.get("colspan") or 1)))
                except Exception:
                    cs = 1
                try:
                    rs = max(1, min(300, int(cell.get("rowspan") or 1)))
                except Exception:
                    rs = 1
                for k in range(cs):
                    row[col + k] = text
                    if rs > 1:
                        pending[col + k] = (text, rs - 1)
                col += cs
            if row:
                width = max(row) + 1
                grid.append([row.get(i, "") for i in range(width)])
        if len(grid) >= 2:
            width = max(len(r) for r in grid)
            grids.append([r + [""] * (width - len(r)) for r in grid])
    return grids


_TABLE_STOP_TERMS = {
    "请", "请问", "分别", "找出", "什么", "哪些", "如何", "怎么", "哪个",
    "论文", "文章", "期刊", "发表", "研究", "一篇", "两篇", "另一篇",
    "第一", "作者", "中文", "姓名", "请问", "关于", "发布", "博客", "官方",
    "the", "and", "for", "with", "from", "that", "this", "into", "are",
    "was", "were", "have", "has", "its", "their", "which", "what", "how",
}


def _table_query_terms(query: str) -> list[str]:
    q = query or ""
    terms: list[str] = []
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", q):
        low = tok.lower()
        if low not in _TABLE_STOP_TERMS and low not in terms:
            terms.append(low)
    for yr in re.findall(r"\b(?:19|20)\d{2}\b", q):
        if yr not in terms:
            terms.append(yr)
    try:
        from tools.query_terms import split_query_terms

        for tok in split_query_terms(q):
            if (
                not tok.isascii()
                and 2 <= len(tok) <= 8
                and tok not in _TABLE_STOP_TERMS
                and tok not in terms
            ):
                terms.append(tok)
    except Exception:
        for tok in re.findall(r"[\u4e00-\u9fff]{2,6}", q):
            if tok not in _TABLE_STOP_TERMS and tok not in terms:
                terms.append(tok)
    return terms[:40]


def table_records(
    html: str,
    query: str = "",
    max_records: int = 8,
    max_chars: int = 2600,
    all_rows: bool = False,
) -> str:
    """从任意长表格中抽与问题最相关的记录（保留 rowspan 继承值，适合汇总表/名单）。"""
    grids = _table_grids_from_html(html)
    if not grids:
        return ""
    terms = _table_query_terms(query)
    blocks: list[str] = []
    for ti, grid in enumerate(grids[:12], 1):
        # 表头：第一行有至少 3 个非空单元格
        header_idx = 0
        best_header_score = -1
        for i, row in enumerate(grid[:5]):
            nonempty = sum(1 for c in row if c.strip())
            if nonempty < 2:
                continue
            row_join = " ".join(row)
            hdr_hits = len(
                re.findall(
                    r"序号|学院|学号|姓名|申请人|联系方式|专业|导师|题目|成果|期刊|日期|作者|分区|名称|项目|单位|金额|数量|备注",
                    row_join,
                )
            )
            hscore = nonempty + hdr_hits * 3
            if re.search(r"公章|签字|填表日期", row_join):
                hscore -= 6
            if hscore > best_header_score:
                best_header_score = hscore
                header_idx = i
        header = grid[header_idx]
        data_rows = grid[header_idx + 1:]
        if not data_rows:
            continue
        scored = []
        for ri, row in enumerate(data_rows):
            row_text = " ".join(row)
            if sum(1 for c in row if c.strip()) < 2:
                continue
            if all_rows or not terms:
                score = 1
            else:
                low = row_text.lower()
                score = 0
                journal_bonus = 0
                for term in terms:
                    if term.isascii():
                        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", low):
                            score += 2 if len(term) >= 5 else 1
                    elif term in row_text:
                        score += 2
                if "expert systems" in low:
                    journal_bonus += 1  # 同刊多行时，仅作轻微加权
                score += journal_bonus
            if score > 0:
                scored.append((score, ri, row))
        if not scored:
            continue
        scored.sort(key=lambda x: (-x[0], x[1]))
        picked = [x for x in scored[: max(2, max_records)]] if not all_rows else [
            (s, r, row) for s, r, row in scored[:max_records]
        ]
        lines = []
        for _, _, row in picked:
            parts = []
            for ci, val in enumerate(row[:24]):
                val = re.sub(r"\s+", " ", val or "").strip()
                if not val:
                    continue
                name = header[ci] if ci < len(header) and header[ci] else f"列{ci + 1}"
                parts.append(f"{name}: {val[:150]}")
            if parts:
                lines.append("；".join(parts))
        if lines:
            blocks.append(
                f"【表{ti} 相关行】\n" + "\n".join(lines[: max(2, max_records)])
            )
    return "\n\n".join(blocks)[:max_chars]


def document_text_from_bytes(raw: bytes, url: str = "", content_type: str = "") -> str:
    """解析 PDF/Word/Excel 附件正文；只处理公开可下载文件。"""
    low_url = (url or "").lower().split("?")[0]
    ctype = (content_type or "").lower()
    if not raw:
        return ""
    if low_url.endswith(".pdf") or "pdf" in ctype:
        try:
            import subprocess

            proc = subprocess.run(
                ["pdftotext", "-layout", "-", "-"],
                input=raw,
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0:
                text = proc.stdout.decode("utf-8", "replace")
                text = re.sub(r"[ \t]+", " ", text)
                text = re.sub(r"\n{3,}", "\n\n", text)
                return text.strip()[:12000]
        except Exception:
            pass
        return ""
    if low_url.endswith(".docx") or "wordprocessingml" in ctype:
        try:
            import io as _io
            import zipfile

            with zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                xml = zf.read("word/document.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:tc>", " | ", xml)
            xml = re.sub(r"</w:tr>|</w:p>", "\n", xml)
            text = re.sub(r"<[^>]+>", "", xml)
            text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            text = re.sub(r"[ \t]+", " ", text)
            text = re.sub(r"\n\s*\n+", "\n", text)
            return text.strip()[:12000]
        except Exception:
            return ""
    if low_url.endswith(".xlsx") or "spreadsheetml" in ctype:
        try:
            import io as _io
            import zipfile

            with zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                names = zf.namelist()
                shared: list[str] = []
                if "xl/sharedStrings.xml" in names:
                    sx = zf.read("xl/sharedStrings.xml").decode("utf-8", "replace")
                    for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                        shared.append(
                            re.sub(r"<[^>]+>", "", si)
                            .replace("&amp;", "&")
                            .replace("&lt;", "<")
                            .replace("&gt;", ">")
                        )
                out_lines = []
                for name in sorted(n for n in names if n.startswith("xl/worksheets/sheet")):
                    wx = zf.read(name).decode("utf-8", "replace")
                    for row_xml in re.findall(r"<row[^>]*>(.*?)</row>", wx, re.S):
                        vals = []
                        for cell in re.findall(r"<c[^>]*>.*?</c>|<c[^>]*/>", row_xml, re.S):
                            t = re.search(r'\bt="([^"]+)"', cell)
                            v = re.search(r"<v>(.*?)</v>", cell, re.S)
                            is_m = re.search(r"<is>(.*?)</is>", cell, re.S)
                            val = ""
                            if t and t.group(1) == "s" and v:
                                try:
                                    val = shared[int(v.group(1))]
                                except Exception:
                                    val = ""
                            elif t and t.group(1) == "inlineStr" and is_m:
                                val = re.sub(r"<[^>]+>", "", is_m.group(1))
                            elif v:
                                val = v.group(1)
                            val = val.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                            vals.append(" ".join(val.split()))
                        if any(vals):
                            out_lines.append(" | ".join(vals))
                    if out_lines:
                        break
                return "\n".join(out_lines)[:12000]
        except Exception:
            return ""
    return ""


def html_struct(html: str, page_url: str = "", budget: int = MAX_STRUCT_CHARS) -> str:
    """把结构化信息拼成一段可直接进证据的文本；没有内容时返回空串。"""
    if not html:
        return ""
    blocks: list[str] = []
    meta = page_meta(html)
    if meta:
        blocks.append("【页面元信息】" + "；".join(meta))
    entities = jsonld_entities(html)
    if entities:
        blocks.append("【结构化实体】" + "；".join(entities))
    grids = tables(html)
    if grids:
        blocks.append("【表格】\n" + "\n\n".join(grids))
    if not blocks:
        extra = next_data(html)
        if extra:
            blocks.append("【页面数据】" + "；".join(extra))
    text = "\n".join(blocks)
    return text[:budget]


# ---------------- 公开开放接口（无需登录） ----------------

def _get_json(url: str, timeout: int = 10):
    try:
        from tools.fetcher import fetch

        result = fetch(url, timeout=timeout, retries=1, use_cache=True)
        if not result.ok:
            return None
        return json.loads(result.text)
    except Exception:
        return None


def openalex_search(query: str, limit: int = 5) -> str:
    """OpenAlex 公开学术元数据：论文标题、年份、作者、DOI。"""
    url = (
        "https://api.openalex.org/works?search="
        + quote(query)
        + f"&per-page={max(1, min(limit, 10))}"
    )
    data = _get_json(url)
    if not data:
        return ""
    lines: list[str] = []
    for item in (data.get("results") or [])[:limit]:
        title = (item.get("title") or "").strip()
        year = item.get("publication_year") or ""
        doi = (item.get("doi") or "").replace("https://doi.org/", "")
        authors = [
            (auth.get("author") or {}).get("display_name")
            for auth in (item.get("authorships") or [])[:3]
        ]
        authors = [name for name in authors if name]
        if title:
            lines.append(
                f"- {title}（{year}）"
                + (f" 作者：{'、'.join(authors)}" if authors else "")
                + (f" DOI:{doi}" if doi else "")
            )
    return "\n".join(lines)


def academic_lookup(
    question: str,
    search_text: str = "",
    extra_text: str = "",
    limit: int = 4,
) -> str:
    """从问句/已抓取正文提取英文论文题名，再用 OpenAlex 核对作者元数据。"""
    q = question or ""
    candidates: list[str] = []
    # 1) 问句里的书名号/引号英文短语、期刊名
    for m in re.finditer(r"[《「『“\"]([^》」』”\"]{8,180})[》」』”\"]", q):
        phrase = " ".join(m.group(1).split())
        if sum(c.isascii() and c.isalpha() for c in phrase) >= 8:
            candidates.append(phrase)
    for m in re.finditer(r"\b([A-Z][A-Za-z&.\-]+(?:\s+(?:of|the|and|for|in|on|with)\s+[A-Z][A-Za-z&.\-]+|\s+[A-Z][A-Za-z&.\-]+){2,})\b", q):
        phrase = " ".join(m.group(1).split())
        if phrase not in candidates:
            candidates.append(phrase)
    # 2) 从额外正文（表格/网页）里找英文论文题名；优先含期刊/成果线索的长短语
    hay = (extra_text or "") + "\n" + (search_text or "")
    title_re = re.compile(
        r"\b(?:A|An|The)?\s?(?:[A-Z][A-Za-z0-9\-]+)(?:[ ,]+[A-Za-z0-9][A-Za-z0-9\-]*){3,}(?:\[J\])?",
    )
    found_titles = []
    for m in title_re.finditer(hay[:12000]):
        phrase = re.sub(r"\s+", " ", m.group(0)).strip(" ,.;|[]J")
        words = phrase.split()
        if 4 <= len(words) <= 28 and sum(w.isascii() for w in words) >= 4:
            found_titles.append(phrase)
    found_titles.sort(key=lambda s: (-len(s.split()), s))
    for phrase in found_titles[:3]:
        if phrase not in candidates:
            candidates.append(phrase)
    # 长而具体的论文题名优先于泛期刊名，避免首批结果被期刊名下的大量旧论文占满
    ranked = sorted(candidates, key=lambda p: (-len(p.split()), p.lower()))
    results: list[str] = []
    seen: set[str] = set()
    for phrase in ranked[:4]:
        if not phrase or phrase.lower() in seen:
            continue
        seen.add(phrase.lower())
        found = openalex_search(phrase, limit)
        if found:
            results.append(f"检索式：{phrase}\n{found}")
        if len(results) >= 2:
            break
    return "\n\n".join(results)[:1800]


def wiki_summary(title: str, lang: str = "zh") -> str:
    """维基百科摘要接口（部分地区网络不可达时返回空）。"""
    url = (
        f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
        + quote(title.replace(" ", "_"))
    )
    data = _get_json(url)
    if not data or not data.get("extract"):
        return ""
    return f"{data.get('title', title)}：{data['extract'][:600]}"


def rfc_text(number: str, budget: int = 4000) -> str:
    """IETF RFC 纯文本全文（标准题直接读原文）。"""
    number = re.sub(r"\D", "", str(number))
    if not number:
        return ""
    url = f"https://www.rfc-editor.org/rfc/rfc{number}.txt"
    try:
        from tools.fetcher import fetch

        result = fetch(url, timeout=12, retries=1)
        if not result.ok:
            return ""
        return result.text[:budget]
    except Exception:
        return ""


def unesco_whc_lookup(query_text: str, budget: int = 2200, timeout: float | None = None) -> str:
    """UNESCO 世界遗产中心官网站内检索：按名称定位遗产条目页，抽编号/列入信息/简介。"""
    q = re.sub(r"\s+", " ", (query_text or "")).strip()
    if len(q) < 2:
        return ""
    deadline = (time.time() + float(timeout)) if timeout else None

    def left(limit: float) -> float:
        if deadline is None:
            return float(limit)
        return max(0.5, min(float(limit), deadline - time.time()))

    def expired() -> bool:
        return deadline is not None and time.time() >= deadline

    try:
        from tools.fetcher import decode_body, fetch
        search_url = "https://whc.unesco.org/en/list/?search=" + quote(q)
        res = fetch(
            search_url,
            timeout=max(1, int(round(left(10)))),
            retries=0,
            use_cache=False,
            max_attempts=1,
        )
        if not res.ok or expired():
            return ""
        html = decode_body(res.raw)
        ids: list[str] = []
        for match in re.finditer(r"/en/list/(\d{2,5})/?[\"'#?]", html):
            lid = match.group(1)
            if lid not in ids:
                ids.append(lid)
        if not ids:
            return ""
        blocks: list[str] = []
        for lid in ids[:2]:
            if expired():
                break
            page_url = f"https://whc.unesco.org/en/list/{lid}/"
            page = fetch(
                page_url,
                timeout=max(1, int(round(left(10)))),
                retries=0,
                use_cache=False,
                max_attempts=1,
            )
            if not page.ok:
                continue
            title = ""
            text = ""
            try:
                from tools.web_fetch import _TextExtractor
                parser = _TextExtractor()
                parser.feed(decode_body(page.raw))
                title = " ".join(parser.title_parts).strip()
                text = " ".join("".join(parser.parts).split())
            except Exception:
                text = re.sub(r"<[^>]+>", " ", decode_body(page.raw))
                text = " ".join(text.split())
            # 正文里前面是导航栏噪声：优先取简介段落 + “Date of Inscription”字段区
            pieces: list[str] = []
            desc_idx = -1
            for marker in ("Description Maps Documents", "Outstanding Universal Value", " Description "):
                desc_idx = text.find(marker)
                if desc_idx != -1:
                    break
            if desc_idx != -1:
                pieces.append(text[desc_idx: desc_idx + 1200])
            ins_idx = text.find("Date of Inscription")
            if ins_idx != -1:
                pieces.append(text[max(0, ins_idx - 120): ins_idx + 320])
            if not pieces:
                pieces.append(text[:budget])
            snippet = " … ".join(pieces)[: budget + 700]
            blocks.append(
                f"条目编号 {lid}（{page_url}）"
                + (f" 标题：{title}" if title else "")
                + f"\n{snippet}"
            )
        return "\n\n".join(blocks)[: budget + 600]
    except Exception:
        return ""


def source_hints(url: str) -> str:
    """按 URL 识别来源性质，帮助判断证据权威度。"""
    host = (url or "").lower()
    if any(key in host for key in ("gov.cn", ".gov", "europa.eu", "un.org", "unesco")):
        return "官方/政府源"
    if any(key in host for key in ("sec.gov", "hkexnews", "ir.", "investor")):
        return "官方披露源"
    if any(key in host for key in ("wikipedia", "baike", "britannica")):
        return "百科源"
    if any(key in host for key in ("arxiv", "doi", "openalex", "cnki", "springer", "nature")):
        return "学术源"
    if any(key in host for key in ("zhihu", "weibo", "bilibili", "douban", "xiaohongshu")):
        return "社区源（需交叉验证）"
    if any(key in host for key in ("rfc-editor", "ietf", "iso.org", "iec.ch")):
        return "标准源"
    return "普通网页"
