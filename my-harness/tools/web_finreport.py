# -*- coding: utf-8 -*-
"""上市公司财报定位与取数（通用能力，不写死任何公司/答案）。

思路：很多港股/美股公司把「投资者关系」站放在 ir.<主域名>，并用统一的
IR 建站平台（如 realxen）托管年报/中报 PDF。本工具按以下通用链路取数：
  搜索公司 → 猜 ir.<主域名> → 从 IR 页/JS chunk 找报告 widget →
  从 widget 的 window.Config 动态读出 apiUrl/apiToken →
  依次尝试常见报告列表接口路径拿 PDF 列表 →
  下载 PDF 用 pdftotext 抽文本 → 按目标指标返回上下文片段。
所有域名、接口、token、PDF 链接都是运行时发现的，不针对具体公司硬编码。
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from urllib.parse import urljoin, urlsplit

from core.tool_base import Tool
from tools import fetcher

MAX_PDF_BYTES = 40 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024

# 搜索结果里这些域名不是公司官网，跳过。
_NON_OFFICIAL = (
    "baike.baidu", "zhihu", "news.qq", "sina.com", "qcc.com", "aiqicha",
    "wikipedia", "bing.com", "baidu.com", "sohu.com", "163.com", "csdn",
    "bilibili", "douyin", "weibo", "eastmoney", "hexun", "stockstar",
    "liepin", "zhaopin", "51job", "boss.com", "maimai", "tianyancha",
    "qixin.com", "ifeng", "thepaper", "jiemian", "yicai", "caixin",
    "xueqiu", "futunn", "10jqka", "cninfo", "hkexnews", "36kr",
    "huxiu", "so.com",
)


# 财报常见字的简繁对照（双向），让“上市开支”也能命中繁体报告“上市開支”。
_S2T = {
    "开": "開", "损": "損", "净": "淨", "润": "潤", "营": "營", "业": "業",
    "亏": "虧", "债": "債", "价": "價", "费": "費", "总": "總", "额": "額",
    "万": "萬", "亿": "億", "币": "幣", "负": "負", "变": "變", "动": "動",
    "经": "經", "调": "調", "间": "間", "项": "項", "报": "報", "发": "發",
    "资": "資", "现": "現", "量": "量", "综": "綜", "简": "簡", "财": "財",
    "务": "務", "产": "產", "权": "權", "余": "餘", "拨": "撥", "备": "備",
    "储": "儲", "积": "積", "累": "累", "折": "折", "旧": "舊", "摊": "攤",
    "销": "銷", "税": "稅", "递": "遞", "延": "延", "所": "所", "得": "得",
    "股": "股", "东": "東", "应": "應", "占": "佔", "联": "聯", "合": "合",
    "约": "約", "当": "當", "期": "期", "内": "內", "全": "全", "面": "面",
    "收": "收", "益": "益", "其": "其", "他": "他", "公": "公", "允": "允",
    "腾": "騰", "讯": "訊", "团": "團", "际": "際", "东": "東", "软": "軟",
    "药": "藥", "银": "銀", "联": "聯", "网": "網", "数": "數", "据": "據",
    "电": "電", "视": "視", "车": "車", "研": "研", "发": "發", "产": "產",
}

_IR_KEYWORDS = (
    "investor", "投资者", "投資者", "財務", "财务", "報告", "报告",
    "年報", "年报", "filings", "annual", "interim", "業績", "业绩",
    "公告", "relations", "投资", "投資",
)
_T2S = {v: k for k, v in _S2T.items()}


def _metric_variants(metric: str) -> list[str]:
    if not metric:
        return []
    trad = "".join(_S2T.get(c, c) for c in metric)
    simp = "".join(_T2S.get(c, c) for c in metric)
    out = []
    for v in (metric, trad, simp):
        if v and v not in out:
            out.append(v)
    return out


# _deadline_state：每个线程独立的硬截止（秒级时间戳），避免并发互相覆盖
_deadline_state = threading.local()


def _expired() -> bool:
    d = getattr(_deadline_state, "deadline", None)
    return d is not None and time.time() >= d


def _budget(limit: float) -> float:
    d = getattr(_deadline_state, "deadline", None)
    if d is None:
        return float(limit)
    return max(0.5, min(float(limit), d - time.time()))


def _run_bounded(fn, timeout: float):
    """守护线程里执行外部调用，超时立即返回，避免搜索工具拖垮财报预算。"""
    box = [None]

    def runner():
        try:
            box[0] = fn()
        except Exception:
            box[0] = None

    worker = threading.Thread(target=runner, daemon=True)
    worker.start()
    worker.join(max(0.5, timeout))
    return None if worker.is_alive() else box[0]


def _http(
    url: str,
    timeout: int = 25,
    headers: dict | None = None,
    max_bytes: int = MAX_JSON_BYTES,
) -> bytes:
    if _expired():
        raise TimeoutError("finreport deadline exceeded")
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError("仅支持 HTTP(S) 财报地址")
    result = fetcher.fetch(
        url,
        timeout=max(1, int(round(_budget(timeout)))),
        extra_headers=headers,
        max_bytes=max_bytes,
        retries=0,
        use_cache=False,
        max_attempts=1,
    )
    if not result.ok:
        raise RuntimeError(result.error or f"HTTP {result.status}")
    return result.raw


def _registrable(host: str) -> str:
    host = host.lower().split(":")[0]
    parts = host.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _company_tokens(company: str) -> list[str]:
    """公司名归一化后的识别词：去公司后缀，生成简繁变体与英文词。"""
    base = re.sub(
        r"(?:集团|集團|股份|控股|有限公司|有限责任公司|公司|科技|技术|技術|集团股份)+$",
        "",
        company.strip(),
    ).strip()
    raw_tokens = []
    if base and len(base) >= 2:
        raw_tokens.append(base)
    if base and base != company and len(company) >= 2:
        raw_tokens.append(company)
    latin = [w for w in re.findall(r"[A-Za-z]{2,}", company)
             if w.lower() not in {
                 "group", "holdings", "holding", "inc", "ltd", "limited",
                 "corporation", "company", "co", "tech", "technology",
             }]
    raw_tokens.extend(latin)
    out: list[str] = []
    for token in raw_tokens:
        for variant in (token, "".join(_S2T.get(c, c) for c in token)):
            low = variant.strip().lower()
            if len(low) >= 2 and low not in out:
                out.append(low)
    return out


def _page_matches_company(text: str, company: str) -> bool:
    low = (text or "").lower()
    tokens = _company_tokens(company)
    if not tokens:
        return company.strip().lower() in low
    return any(token in low for token in tokens)


def _find_ir_sites(company: str) -> list[str]:
    """搜索官方投资者关系页并验证：页面必须同时包含 IR 特征与公司识别词。"""
    from tools.web_search import WebSearchTool
    tool = WebSearchTool()
    direct: list[str] = []
    domains: list[str] = []
    queries = (
        f"{company} investor relations",
        f"{company} 投资者关系",
        f"{company} annual report",
    )
    for q in queries:
        if _expired():
            break
        try:
            left = _budget(6.0)
            if left < 1.5:
                break
            out = _run_bounded(
                lambda query=q: tool.execute({"query": query, "max_results": 6}),
                min(6.0, left),
            )
        except Exception:
            continue
        if not isinstance(out, str):
            continue
        for url in re.findall(r"https?://[^\s\"'<>]+", out):
            url = url.rstrip(").,;，。；")
            host = urlsplit(url).netloc.lower()
            if any(b in host for b in _NON_OFFICIAL):
                continue
            low_url = url.lower()
            host_or_path = low_url
            if any(k in host_or_path for k in (
                "ir.", "investor", "relations", "financial", "filings",
                "投资者", "投資者", "财务", "財務", "年报", "年報", "报告", "報告",
            )):
                if url not in direct:
                    direct.append(url)
            reg = _registrable(host)
            if reg and reg not in domains:
                domains.append(reg)
        if len(direct) >= 3 and len(domains) >= 3:
            break
    candidates: list[str] = []
    for url in direct:
        if url not in candidates:
            candidates.append(url)
    for reg in domains[:4]:
        for ir in (f"https://ir.{reg}/", f"https://investor.{reg}/"):
            if ir not in candidates:
                candidates.append(ir)
    probes = candidates[:6]
    verdicts: dict[int, bool] = {}

    def probe(idx: int, url: str) -> None:
        try:
            r = fetcher.fetch(
                url,
                timeout=5,
                retries=0,
                use_cache=False,
                max_attempts=1,
            )
            if not r.ok:
                return
            txt = fetcher.decode_body(r.raw)
            low = txt.lower()
            verdicts[idx] = _page_matches_company(txt, company) and any(
                k in low for k in _IR_KEYWORDS
            )
        except Exception:
            return

    workers = [
        threading.Thread(target=probe, args=(idx, url), daemon=True)
        for idx, url in enumerate(probes)
    ]
    for worker in workers:
        worker.start()
    end = min(time.time() + 8.0, getattr(_deadline_state, "deadline", None) or 1e18)
    for worker in workers:
        left = end - time.time()
        if left <= 0:
            break
        worker.join(left)
    return [probes[i] for i in sorted(verdicts) if verdicts[i]][:2]


def _has_api_config(html: str) -> bool:
    return bool(
        re.search(r'apiUrl"?\s*[:=]\s*"([^"]+)"', html or "")
        and re.search(r'apiToken"?\s*[:=]\s*"([^"]+)"', html or "")
    )


def _find_report_widget(ir_url: str) -> str | None:
    """从 IR 站及其报告页 JS chunk 里发现报告 widget 地址。"""
    if _expired():
        return None
    r = fetcher.fetch(
        ir_url,
        timeout=max(1, int(round(_budget(18)))),
        retries=0,
        use_cache=False,
        max_attempts=1,
    )
    if not r.ok:
        return None
    html = fetcher.decode_body(r.raw)
    pat = re.compile(r"https://ir-tool[^\"'\\ ]+/report/(?:index|widget)\.html")
    generic_widget = re.compile(
        r"https?://[^\"'\\\s<>]+/(?:report|widget|filings?)[^\"'\\\s<>]*\.html"
    )
    m = pat.search(html) or generic_widget.search(html)
    if m:
        return m.group(0)
    if _has_api_config(html):
        return ir_url
    # 报告页 chunk
    base = ir_url.rstrip("/")
    chunks = re.findall(r'src="([^"]+static/chunks/pages/[^"]+\.js)"', html)
    report_pages = [c for c in chunks if "report" in c or "filings" in c]
    for c in (report_pages or chunks)[:6]:
        if _expired():
            return None
        cu = c if c.startswith("http") else base + "/" + c.lstrip("/")
        rc = fetcher.fetch(
            cu,
            timeout=max(1, int(round(_budget(15)))),
            retries=0,
            use_cache=False,
            max_attempts=1,
        )
        if rc.ok:
            chunk_text = fetcher.decode_body(rc.raw)
            mm = pat.search(chunk_text) or generic_widget.search(chunk_text)
            if mm:
                return mm.group(0)
            if _has_api_config(chunk_text):
                return cu
    # 直接试报告页
    for path in ("/corporate-filings/annual-interim-reports", "/financial-reports", "/reports"):
        if _expired():
            return None
        rp = fetcher.fetch(
            base + path,
            timeout=max(1, int(round(_budget(15)))),
            retries=0,
            use_cache=False,
            max_attempts=1,
        )
        if rp.ok:
            page_text = fetcher.decode_body(rp.raw)
            mm = pat.search(page_text) or generic_widget.search(page_text)
            if mm:
                return mm.group(0)
            if _has_api_config(page_text):
                return base + path
    return None


def _widget_api(widget_url: str) -> tuple[str, str] | None:
    if _expired():
        return None
    r = fetcher.fetch(
        widget_url,
        timeout=max(1, int(round(_budget(18)))),
        retries=0,
        use_cache=False,
        max_attempts=1,
    )
    if not r.ok:
        return None
    html = fetcher.decode_body(r.raw)
    api = re.search(r'apiUrl"?\s*[:=]\s*"([^"]+)"', html)
    tok = re.search(r'apiToken"?\s*[:=]\s*"([^"]+)"', html)
    if api and tok:
        return api.group(1).replace("\\/", "/"), tok.group(1)
    return None


def _report_list(api_url: str, token: str, rtype: str) -> list[dict]:
    base = api_url.rstrip("/")
    paths = (
        "/client/financial_report/list/" + rtype,
        "/financial_report/list/" + rtype,
        "/api/financial_report/list/" + rtype,
        "/client/report/list/" + rtype,
        "/api/report/list/" + rtype,
        "/" + rtype,
    )
    seen = set()
    for path in paths:
        if _expired():
            break
        url = base + path
        if url in seen:
            continue
        seen.add(url)
        try:
            raw = _http(
                url,
                timeout=min(15, max(3, int(_budget(15)))),
                headers={
                    "token": token,
                    "lang": "zh-cn",
                    "Accept": "application/json",
                },
            )
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            continue
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            return items
    return []


def _pdf_text(url: str) -> str:
    data = _http(url, timeout=60, max_bytes=MAX_PDF_BYTES)
    if len(data) > MAX_PDF_BYTES:
        raise RuntimeError("PDF 超过 40 MiB 上限，未解析")
    proc = subprocess.run(
        ["pdftotext", "-layout", "-", "-"], input=data,
        capture_output=True, timeout=max(3, int(_budget(20))),
    )
    return proc.stdout.decode("utf-8", "replace")


class FinReportTool(Tool):
    """定位上市公司官方年报/中报 PDF 并按指标取数（通用 IR 站链路）。"""

    name = "web-finreport"
    description = (
        "查上市公司官方财报（年报/中期报告）里的具体财务数字。"
        "自动定位公司投资者关系站、下载官方报告 PDF 并抽取文本，"
        "按目标指标（如“上市开支”“收入”“净利润”）返回原文片段。"
        "适用于“某公司某年中期业绩的某项开支/收入是多少”这类问题。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "company": {"type": "string", "description": "公司名或股票简称。"},
            "period": {"type": "string", "description": "报告期间，如“2026中期”“2025年报”；含“中期/interim”取中报，否则取年报。"},
            "metric": {"type": "string", "description": "要查的指标关键词，如“上市开支”“营业收入”。"},
        },
        "required": ["company"],
    }

    def is_error_result(self, result: str) -> bool:
        return result.startswith(("财报定位失败", "未找到", "财报读取失败"))

    def execute(self, args: dict) -> str:
        company = str(args.get("company") or "").strip()
        if not company:
            return "财报定位失败：缺少公司名。"
        previous = getattr(_deadline_state, "deadline", None)
        deadline = args.get("deadline") or (time.time() + 35.0)
        _deadline_state.deadline = deadline
        try:
            return self._execute(args, company)
        finally:
            _deadline_state.deadline = previous

    def _execute(self, args: dict, company: str) -> str:
        period = str(args.get("period") or "")
        metric = str(args.get("metric") or "").strip()
        rtype = "interim" if re.search(r"中期|interim|半年|中报", period, re.I) else "annual"
        year_m = re.search(r"20\d{2}", period)
        year = int(year_m.group(0)) if year_m else None
        try:
            ir_sites = _find_ir_sites(company)
            if not ir_sites:
                return f"未找到 {company} 的可达投资者关系站。"
            widget = None
            api = None
            for ir in ir_sites:
                if _expired():
                    break
                candidate = _find_report_widget(ir)
                if not candidate:
                    continue
                candidate_api = _widget_api(candidate)
                if candidate_api:
                    widget, api = candidate, candidate_api
                    break
            if not widget:
                if _expired():
                    return "财报读取失败：超时（未定位到报告入口）。"
                return f"未找到 {company} 投资者关系站的报告 widget。"
            api_url, token = api
            items = _report_list(api_url, token, rtype)
            if not items:
                return f"未找到 {company} 的{('中期' if rtype=='interim' else '年度')}报告列表。"
            pick = items[0]
            if year:
                matched = [
                    it
                    for it in items
                    if str(it.get("year") or it.get("reportYear") or "") == str(year)
                ]
                if matched:
                    pick = matched[0]
                elif any(str(it.get("year") or it.get("reportYear") or "") for it in items):
                    return f"未找到 {company} {year} 年的对应报告。"
            pdf_url = pick.get("file") or pick.get("url")
            if not str(pdf_url or "").strip():
                return "财报定位失败：报告条目缺少 PDF 链接。"
            pdf_url = str(pdf_url).strip()
            if pdf_url.startswith("//"):
                pdf_url = "https:" + pdf_url
            elif not pdf_url.lower().startswith(("http://", "https://")):
                pdf_url = urljoin(api_url, pdf_url)
            if _expired():
                return "财报读取失败：超时（已定位到报告，未及下载）。"
            text = _pdf_text(pdf_url)
            if not text.strip():
                return f"财报读取失败：PDF 无法抽取文本（{pdf_url}）。"
            head = (
                f"来源：{pick.get('title') or rtype}（{pick.get('publishDate') or ''}）\n"
                f"PDF：{pdf_url}\n"
            )
            if metric:
                variants = _metric_variants(metric)
                pat = re.compile("|".join(re.escape(v) for v in variants))
                snippets = []
                seen = set()
                for m in pat.finditer(text):
                    i = m.start()
                    seg = re.sub(r"\s+", " ", text[max(0, i - 80):i + 160]).strip()
                    if seg not in seen:
                        seen.add(seg)
                        snippets.append("… " + seg + " …")
                    if len(snippets) >= 6:
                        break
                if snippets:
                    return head + f"指标「{metric}」相关原文：\n" + "\n".join(snippets)
                return head + f"（全文未直接命中「{metric}」，以下为报告开头）\n" + text[:4000]
            return head + text[:6000]
        except Exception as exc:
            return f"财报定位失败：{type(exc).__name__}: {exc}"

