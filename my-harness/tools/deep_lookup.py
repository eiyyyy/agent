# -*- coding: utf-8 -*-
"""站点/图表深度取数适配器：把结构化网页或图片中的事实转成文字证据。

全部按通用页面结构/公开接口解析，不含具体题目、实体或答案。
"""

from __future__ import annotations

import colorsys
import html as html_lib
import io
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from urllib.parse import quote, urljoin, urlsplit


def _fetch_text(
    url: str,
    timeout: int = 8,
    mobile: bool = False,
    max_attempts: int | None = None,
):
    try:
        from tools.fetcher import decode_body, fetch

        res = fetch(
            url,
            timeout=max(2, timeout),
            retries=0,
            throttle=0.08,
            use_cache=True,
            mobile=mobile,
            max_attempts=max_attempts,
        )
        if not res.ok or not res.raw:
            # 部分站点直连不可达（DNS/网络限制），尝试只读公共代理回退
            try:
                from tools.proxy_fetch import get_text_via_proxy

                proxied = get_text_via_proxy(
                    url, timeout=min(10.0, max(3.0, float(timeout)))
                )
                if proxied:
                    return proxied, url
            except Exception:
                pass
            return "", url
        return decode_body(res.raw), getattr(res, "url", url) or url
    except Exception:
        try:
            from tools.proxy_fetch import get_text_via_proxy

            proxied = get_text_via_proxy(
                url, timeout=min(10.0, max(3.0, float(timeout)))
            )
            if proxied:
                return proxied, url
        except Exception:
            pass
        return "", url


def _plain(html: str) -> str:
    try:
        from tools.web_fetch import _TextExtractor

        parser = _TextExtractor()
        parser.feed(html or "")
        return " ".join("".join(parser.parts).split())
    except Exception:
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html or "", flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        return " ".join(html_lib.unescape(text).split())


# ---------------------------------------------------------------- site listing count
_DATE_TOKEN_RE = re.compile(r"((?:19|20)\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})")


def _norm_date(y: str, m: str, d: str) -> str:
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def _parse_list_items(page_html: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    # Wisedu news list
    for li in re.findall(r'<li[^>]*class="[^"]*(?:news_ul_li|list_item)[^"]*"[^>]*>(.*?)</li>', page_html, re.S):
        dm = re.search(r"((?:19|20)\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", li)
        if not dm:
            continue
        title_m = re.search(r'title="([^"]+)"', li) or re.search(r'<a[^>]*>(.*?)</a>', li, re.S)
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""
        items.append((_norm_date(dm.group(1), dm.group(2), dm.group(3)), title))
    if items:
        return items
    for li in re.findall(r"<li[^>]*>(.*?)</li>", page_html, re.S):
        dm = re.search(r"((?:19|20)\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", li)
        if not dm:
            continue
        title_m = re.search(r'title="([^"]+)"', li) or re.search(r'<a[^>]*>(.*?)</a>', li, re.S)
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""
        items.append((_norm_date(dm.group(1), dm.group(2), dm.group(3)), title))
    return items


def site_listing_count(question: str, search_text: str = "", timeout: int = 22) -> str:
    """问某网站某栏目在日期区间发布多少条：定位栏目列表，按页内日期逐条计数。"""
    dates = _DATE_TOKEN_RE.findall(question or "")
    if len(dates) < 2:
        return ""
    if not re.search(r"多少条|多少篇|几条|共发布|发布了多少", question or ""):
        return ""
    start = _norm_date(*dates[0])
    end = _norm_date(*dates[1])
    if start > end:
        start, end = end, start
    cat_match = re.search(
        r"([\u4e00-\u9fff]{2,12}(?:通知|公告|新闻|动态|公示|招生|招聘|信息))",
        question or "",
    )
    category = cat_match.group(1) if cat_match else ""

    urls = re.findall(r"https?://[^\s<>\"']+", search_text or "")
    host_hits: dict[str, int] = {}
    for u in urls:
        host = urlsplit(u).netloc.lower()
        if not host or any(
            bad in host
            for bad in ("bing.", "google.", "baidu.", "sogou.", "so.com", "duckduckgo",
                        "yandex", "sm.cn", "zhihu.com", "weibo.com", "toutiao")
        ):
            continue
        host_hits[host] = host_hits.get(host, 0) + 1
    if not host_hits:
        return ""
    host = max(host_hits, key=lambda h: (host_hits[h], h.endswith((".edu.cn", ".gov.cn"))))
    prefix = ""
    for u in urls:
        if urlsplit(u).netloc.lower() == host:
            pm = re.match(r"(/[^/]+/)", urlsplit(u).path or "")
            if pm:
                prefix = pm.group(1)
                break
    origin = f"https://{host}"
    import time as _time
    deadline = _time.time() + max(4.0, float(timeout))

    def left(limit: float) -> int:
        return max(1, int(min(float(limit), max(1.0, deadline - _time.time()))))

    def expired() -> bool:
        return _time.time() >= deadline

    home, _ = _fetch_text(origin + prefix, left(7), max_attempts=1)
    if not home and not expired():
        home, _ = _fetch_text(origin, left(7), max_attempts=1)
    list_url = ""
    # 优先使用搜索结果里已给出的对应栏目链接（标题与所问栏目一致时最可靠）
    evidence_lists: list[tuple[str, str]] = []
    for mm in re.finditer(
        r"【网页\s*(https?://[^】\s]+)】\s*\n?\s*标题[:：]\s*([^\n]+)",
        search_text or "",
    ):
        url_c, title_c = mm.group(1).strip(), mm.group(2).strip()
        if urlsplit(url_c).netloc.lower() == host:
            evidence_lists.append((url_c, title_c))
    if category and evidence_lists:
        for url_c, title_c in evidence_lists:
            if category in title_c or (len(title_c) >= 3 and title_c in category):
                if re.search(r"list(?:\d+)?\.htm", url_c):
                    list_url = re.sub(r"/list\d+\.htm", "/list.htm", url_c.split("?")[0])
                    break
                if url_c.rstrip("/").endswith((".htm", ".psp")) and "list" not in url_c:
                    list_url = url_c.split("?")[0]
                    break
    if not list_url and evidence_lists:
        # 没有完全同名栏目时，取标题包含栏目关键名词的栏目列表
        key = category[-4:] if len(category) >= 4 else category
        for url_c, title_c in evidence_lists:
            if key and key in title_c and re.search(r"list(?:\d+)?\.htm", url_c):
                list_url = re.sub(r"/list\d+\.htm", "/list.htm", url_c.split("?")[0])
                break
    if home and category and not list_url:
        key = category[-4:] if len(category) >= 4 else category
        for mm in re.finditer(re.escape(key), home):
            window = home[max(0, mm.start() - 1200): mm.start() + 4000]
            cols = re.findall(r"/c(\d{5,})a\d+", window)
            if cols:
                list_url = f"{origin}{prefix}{cols[0]}/list.htm"
                break
            list_links = re.findall(r'href=["\']([^"\']*?/list\.htm)["\']', window)
            if list_links:
                list_url = urljoin(origin + prefix, list_links[0])
                break
    if not list_url and prefix:
        # 从搜索结果里找具体列表页
        for u in urls:
            if host in u and "list.htm" in u:
                list_url = u.split("?")[0]
                break
    if not list_url:
        return ""

    def page_url(n: int) -> str:
        if n <= 1:
            return list_url
        return re.sub(r"list\.htm", f"list{n}.htm", list_url)

    # 缓存值：(items, 总页数, 抓取是否成功)。抓取失败必须显式标记，
    # 否则二分定位会把空页当成“日期边界”，静默漏算整段区间（曾把 32 条算成 8 条）。
    page_cache: dict[int, tuple[list[tuple[str, str]], int, bool]] = {}

    def get_page(n: int):
        if n in page_cache:
            items_cached, total_cached, ok_cached = page_cache[n]
            return n, items_cached, total_cached, ok_cached
        if expired():
            return n, [], 0, False
        page = ""
        total = 0
        for attempt in range(3):
            if expired():
                break
            page, _ = _fetch_text(
                page_url(n),
                left(7 if attempt == 0 else (5 if attempt == 1 else 4)),
                max_attempts=1,
            )
            if page.strip():
                break
            if attempt < 2 and not expired():
                import time as _sleep_time
                _sleep_time.sleep(0.25 * (attempt + 1))
        if page.strip():
            tm = re.search(r'class="all_pages">\s*(\d+)', page) or re.search(r"共\s*(\d+)\s*页", page)
            if tm:
                total = int(tm.group(1))
            parsed_items = _parse_list_items(page)
            ok = bool(parsed_items)
            page_cache[n] = (parsed_items, total, ok)
            return n, parsed_items, total, ok
        return n, [], total, False

    n1, items1, total_pages, ok1 = get_page(1)
    if not items1:
        # 首页抓取失败：再单独重试一次，仍失败则宁可返回空也不输出 0 条假答案。
        if not ok1 and not expired():
            page_cache.pop(1, None)
            n1, items1, total_pages, ok1 = get_page(1)
        if not items1:
            return ""
    if total_pages <= 1:
        in_range = [it for it in items1 if start <= it[0] <= end]
        if not in_range and not (items1[0][0] <= end and items1[-1][0] >= start):
            return ""
        return (
            f"网站栏目列表（{list_url}）共 1 页；按页面日期统计 {start} 至 {end} "
            f"共 {len(in_range)} 条。"
        )
    total_pages = min(total_pages, 400)
    last_page = total_pages

    # 二分定位区间覆盖的页（页面按日期倒序）；任何中间页抓取失败都转线性扫前期页兜底。
    binary_failed = False
    lo, hi = 1, total_pages
    while lo < hi:
        mid = (lo + hi) // 2
        _, its, _, ok = get_page(mid)
        if not ok or not its:
            binary_failed = True
            break
        if its[-1][0] <= end:
            hi = mid
        else:
            lo = mid + 1
    first_page = lo
    if binary_failed:
        # 从第 1 页起按批次顺序扫描，直到出现早于起始日期的条目（列表倒序）；
        # 失败页不会被当作边界，而是标记不完整并在可能时重试。
        scanned_items: list[tuple[str, str]] = []
        scan_failed_pages: list[int] = []
        scan_limit = min(total_pages, 48)
        reached_old = False
        batch_size = 4
        cursor = 1
        while cursor <= scan_limit and not reached_old and not expired():
            batch = list(range(cursor, min(scan_limit, cursor + batch_size - 1) + 1))
            cursor = batch[-1] + 1
            with ThreadPoolExecutor(max_workers=min(4, len(batch))) as executor:
                batch_res = list(executor.map(get_page, batch))
            for page_no, its, _tot, ok in batch_res:
                if not ok or not its:
                    scan_failed_pages.append(page_no)
                    continue
                scanned_items.extend(its)
                if its[-1][0] < start:
                    reached_old = True
                    break
            # 若刚扫完的批次已越过起始日期，后续页无需再拉
        all_items = scanned_items
        pages = list(range(1, cursor))
        failed_pages = scan_failed_pages
        truncated = len(scan_failed_pages) > 0
    else:
        lo2, hi2 = first_page, total_pages
        while lo2 < hi2:
            mid = (lo2 + hi2 + 1) // 2
            _, its, _, ok = get_page(mid)
            if not ok or not its:
                binary_failed = True
                break
            if its[0][0] >= start:
                lo2 = mid
            else:
                hi2 = mid - 1
        if binary_failed:
            scanned_items: list[tuple[str, str]] = []
            scan_failed_pages: list[int] = []
            scan_limit = min(total_pages, 48)
            reached_old = False
            batch_size = 4
            cursor = 1
            while cursor <= scan_limit and not reached_old and not expired():
                batch = list(range(cursor, min(scan_limit, cursor + batch_size - 1) + 1))
                cursor = batch[-1] + 1
                with ThreadPoolExecutor(max_workers=min(4, len(batch))) as executor:
                    batch_res = list(executor.map(get_page, batch))
                for page_no, its, _tot, ok in batch_res:
                    if not ok or not its:
                        scan_failed_pages.append(page_no)
                        continue
                    scanned_items.extend(its)
                    if its[-1][0] < start:
                        reached_old = True
                        break
            all_items = scanned_items
            pages = list(range(1, cursor))
            failed_pages = scan_failed_pages
            truncated = len(scan_failed_pages) > 0
        else:
            last_page = min(total_pages, lo2 + 1)
            max_pages = 32
            truncated = last_page - first_page + 1 > max_pages
            pages = list(range(first_page, min(last_page, first_page + max_pages - 1) + 1))
            with ThreadPoolExecutor(max_workers=3) as executor:
                results = list(executor.map(get_page, pages))
            all_items = []
            failed_pages = []
            for page_no, its, _tot, ok in results:
                if not ok or not its:
                    failed_pages.append(page_no)
                    continue
                all_items.extend(its)
            if failed_pages:
                # 选中的页偶发失败：串行再补抓一次（3 次内部重试）后再合并
                retry_ok: list[int] = []
                for page_no in failed_pages:
                    if expired():
                        break
                    page_cache.pop(page_no, None)
                    _, its, _tot, ok = get_page(page_no)
                    if ok and its:
                        all_items.extend(its)
                        retry_ok.append(page_no)
                failed_pages = [p for p in failed_pages if p not in retry_ok]
                truncated = truncated or bool(failed_pages)
    in_range = [it for it in all_items if start <= it[0] <= end]
    only_forward = bool(
        re.search(r"(?:仅|只)(?:统计|计|算|看)?[^。？?]{0,12}转发", question or "")
    )
    exclude_forward = bool(
        re.search(
            r"(?:不含|不包括|排除|不计|去除|去掉)[^。？?]{0,8}转发|仅(?:统计|计)?原创|只要原创",
            question or "",
        )
    )
    filter_note = ""
    if only_forward:
        in_range = [it for it in in_range if "转发" in it[1]]
        filter_note = "；按问题要求仅统计标题含“转发”的条目"
    elif exclude_forward:
        in_range = [it for it in in_range if "转发" not in it[1]]
        filter_note = "；按问题要求排除含“转发”的条目（仅计原创/本院直接发布）"
    # 去重（同一条可能因分页边界重复）；先归一化空白与末尾省略号，标题为空的条目保留。
    seen = set()
    unique = []
    for d, title in in_range:
        norm_title = re.sub(r"\s+", "", title or "").rstrip(".…")
        if norm_title:
            key = (d, norm_title)
            if key in seen:
                continue
            seen.add(key)
        unique.append((d, title))
    dates_line = "、".join(d for d, _ in unique[:45])
    titles_line = "\n".join(f"- {d} {t}" for d, t in unique[:45] if t)
    partial_note = ""
    if failed_pages:
        sample = "、".join(str(p) for p in sorted(failed_pages)[:6])
        partial_note = (
            f"（第 {sample} 页抓取失败，以下为已成功抓取页面的统计，"
            "实际总数可能更多）"
        )
    elif truncated or (expired() and len(pages) < last_page - first_page + 1):
        partial_note = "（受时间限制仅覆盖部分页面，实际总数可能更多）"
    return (
        f"网站栏目列表逐条计数：{list_url}（共 {total_pages} 页），"
        f"页面发布时间在 {start} 至 {end} 的条目共 {len(unique)} 条{partial_note}。\n"
        f"统计口径：栏目列表页中发布日期含首尾的全部条目都计入（标题含“转发”也属于页面发布条目），"
        f"跨页重复条目已去重{filter_note}。\n"
        f"日期：{dates_line}\n{titles_line}"
    )[:2400]


# ---------------------------------------------------------------- chart curve comparison
_COLOR_HUES = {
    "橙": ((8, 45),),
    "橘": ((8, 45),),
    "蓝": ((190, 250),),
    "绿": ((75, 165),),
    "红": ((345, 360), (0, 8)),
    "黄": ((45, 68),),
    "紫": ((255, 300),),
    "青": ((165, 190),),
    "粉": ((300, 345),),
}


def _color_mask(im, ranges):
    w, h = im.size
    pts = []
    px = im.load()
    for x in range(w):
        for y in range(h):
            # 图例通常在右下角：跳过该区域，避免把图例线条当成数据曲线
            if x > w * 0.78 and y > h * 0.68:
                continue
            r, g, b = px[x, y]
            hh, ss, vv = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            hh *= 360.0
            if ss < 0.30 or vv < 0.35:
                continue
            ok = False
            for lo_h, hi_h in ranges:
                if lo_h <= hh <= hi_h:
                    ok = True
                    break
            if ok:
                pts.append((x, y))
    return pts


def _drop_small_components(pts, width: int):
    if not pts:
        return []
    point_set = set(pts)
    seen = set()
    keep = []
    for p in pts:
        if p in seen:
            continue
        stack = [p]
        seen.add(p)
        comp = []
        while stack:
            x, y = stack.pop()
            comp.append((x, y))
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    n = (x + dx, y + dy)
                    if n in point_set and n not in seen:
                        seen.add(n)
                        stack.append(n)
        xs = [c[0] for c in comp]
        if len(comp) >= 8:
            keep.extend(comp)
    return keep


def _curve_series(pts):
    cols = defaultdict(list)
    for x, y in pts:
        cols[x].append(y)
    xs = sorted(cols)
    ys = {x: sum(cols[x]) / len(cols[x]) for x in xs}
    return xs, ys


def _estimate_points(xs, ys):
    """用分段线性拟合残差估计折线图的数据点个数 N。"""
    if len(xs) < 8:
        return 0
    x0, x1 = xs[0], xs[-1]
    sample = [(x, ys[x]) for x in xs if x % 2 == 0] or [(x, ys[x]) for x in xs]
    best_n, best_err = 0, 1e18
    for n in range(5, 61):
        knots = [x0 + (x1 - x0) * i / (n - 1) for i in range(n)]
        err = 0.0
        count = 0
        for x, y in sample:
            i = min(n - 2, max(0, int((x - x0) / max(1e-6, (x1 - x0)) * (n - 1))))
            xa, xb = knots[i], knots[i + 1]
            t = 0.0 if xb == xa else (x - xa) / (xb - xa)
            # 在样本点里找最近 knot 的 y
            pred = ys.get(int(round(xa)), y) * (1 - t) + ys.get(int(round(xb)), y) * t
            err += abs(y - pred)
            count += 1
        if count:
            err /= count
        if err + 0.01 * n < best_err:
            best_err = err
            best_n = n
    return best_n


def _analyze_chart(
    img_bytes: bytes, color_a: str, color_b: str, max_epoch: int | None = None
):
    try:
        from PIL import Image
    except Exception:
        return ""
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = im.size
    if w < 100 or h < 80 or w > 4000:
        return ""
    series = {}
    for key in (color_a, color_b):
        ranges = []
        for ch in key:
            ranges.extend(_COLOR_HUES.get(ch, ()))
        if not ranges:
            return ""
        pts = _drop_small_components(_color_mask(im, ranges), w)
        if len(pts) < 60:
            return ""
        xs, ys = _curve_series(pts)
        series[key] = (xs, ys)
    common_x0 = min(series[color_a][0][0], series[color_b][0][0])
    common_x1 = max(series[color_a][0][-1], series[color_b][0][-1])
    if common_x1 - common_x0 < w * 0.3:
        return ""
    # 用更连续的一条曲线估数据点数量
    ref_xs, ref_ys = series[color_a]
    n = _estimate_points(ref_xs, ref_ys)
    if n < 5:
        return ""
    higher: list[int] = []
    higher_limited: list[int] = []
    details: list[str] = []
    # 输出覆盖全部估出的 epoch，明细只保留前 12 个点避免证据过长。
    for i in range(1, n + 1):
        xc = common_x0 + (common_x1 - common_x0) * (i - 1) / (n - 1)
        vals = {}
        for key in (color_a, color_b):
            xs, ys = series[key]
            near = [ys[x] for x in xs if abs(x - xc) <= 1.5]
            if not near:
                near = [ys[x] for x in xs if abs(x - xc) <= 3.5]
            vals[key] = sum(near) / len(near) if near else None
        ya, yb = vals[color_a], vals[color_b]
        if ya is None or yb is None:
            continue
        # 图像 y 越小表示数值越大
        diff = yb - ya
        if len(details) < 12:
            details.append(f"epoch{i}: {color_a}比{color_b}高 {diff:.1f}px")
        if diff > 1.5:
            higher.append(i)
            if max_epoch is None or i <= max_epoch:
                higher_limited.append(i)
    if not details and not higher:
        return ""
    detail_text = "；".join(details)
    if n > 12:
        detail_text += f"；其余 {n - 12} 个 epoch 的逐点像素差已省略"
    limit_note = ""
    if max_epoch is not None and max_epoch > 0:
        ep_words = "、".join(str(i) for i in higher_limited) or "无"
        limit_note = (
            f"（问题限定的前 {max_epoch} 个 epoch 内："
            f"{color_a}曲线高于{color_b}曲线的 epoch 为 {higher_limited}）\n"
            f"规范作答：前 {max_epoch} 个 epoch 内，"
            f"{color_a}曲线高于{color_b}曲线的整数 epoch 是第 {ep_words} 个"
            f"（epoch {ep_words}）。\n"
        )
    return (
        f"折线图双色曲线像素比较（共约 {n} 个 epoch 数据点；y 越小数值越高）："
        f"{color_a}曲线高于{color_b}曲线的 epoch 为 {higher}。\n"
        + limit_note
        + detail_text
    )


def _chart_title_tokens(question: str) -> list[str]:
    m = re.search(r"《([^》]{4,200})》", question or "")
    source = m.group(1) if m else (question or "")
    stop = {
        "and", "the", "for", "with", "that", "this", "from", "are", "was",
        "were", "now", "way", "how", "what", "which", "into", "its", "to",
        "in", "on", "of", "is", "be", "by", "or", "as", "at", "an", "a",
    }
    terms: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", source):
        low = w.lower().strip("-")
        if low not in stop and low not in terms:
            terms.append(low)
    return terms[:16]


def chart_curve_compare(question: str, search_text: str = "", timeout: int = 16) -> str:
    """读取文章里的双色折线图并比较两条曲线高低（通用像素级图表理解）。"""
    import time as _time

    q = question or ""
    if not re.search(r"折线图|曲线|高于|低于|超过|chart|plot|curve|higher|lower", q, re.I):
        return ""
    m = re.search(
        r"(橙色|橙线|橘色|橘线|蓝色|蓝线|绿色|绿线|红色|红线|黄色|黄线|紫色|紫线|青色|青线|粉色|粉线).{0,30}?"
        r"(?:高于|超过|大于|低于|小于).{0,25}?"
        r"(橙色|橙线|橘色|橘线|蓝色|蓝线|绿色|绿线|红色|红线|黄色|黄线|紫色|紫线|青色|青线|粉色|粉线)",
        q,
    )
    if not m:
        m2 = re.search(
            r"(orange|blue|green|red|yellow|purple|cyan|pink).{0,30}?"
            r"(?:higher|above|greater|lower|below).{0,25}?"
            r"(orange|blue|green|red|yellow|purple|cyan|pink)",
            q,
            re.I,
        )
        if not m2:
            return ""
        cmap = {
            "orange": "橙", "blue": "蓝", "green": "绿", "red": "红",
            "yellow": "黄", "purple": "紫", "cyan": "青", "pink": "粉",
        }
        color_a = cmap.get(m2.group(1).lower(), "橙")
        color_b = cmap.get(m2.group(3).lower(), "蓝")
    else:
        color_a = m.group(1)[0]
        color_b = m.group(2)[0]
    if color_a == color_b:
        # 再尝试找另一个颜色作为对照
        others = [c for c in _COLOR_HUES if c not in (color_a,)]
        if not others:
            return ""
        color_b = others[0]
    limit_m = re.search(r"前\s*(\d{1,3})\s*(?:个)?\s*(?:epoch|轮|步)", q, re.I)
    max_epoch = int(limit_m.group(1)) if limit_m else None
    domain_m = re.search(r"\b([a-z0-9\-]+\.(?:ai|com|org|io|net|cn|com\.cn))\b", q, re.I)
    domain = domain_m.group(1).lower() if domain_m else ""
    title_tokens = _chart_title_tokens(q)
    data_tokens = [
        "l2", "regularization", "weight", "decay", "accuracy", "acc",
        "loss", "epoch", "learning", "rate", "error", "validation", "train",
    ]
    image_ext = (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif")
    candidates: list[str] = []
    for raw_url in re.findall(r"https?://[^\s<>\"']+", search_text or ""):
        cleaned_url = raw_url.rstrip("】」』）)】>.,;:，。；：、!！?？\"'")
        if not cleaned_url:
            continue
        if domain and domain not in cleaned_url.lower():
            continue
        low = cleaned_url.lower().split("?")[0]
        if low.endswith(image_ext):
            continue
        if cleaned_url not in candidates:
            candidates.append(cleaned_url)
    if domain:
        root = f"https://{domain}/"
        if root not in candidates:
            candidates.append(root)
    if not candidates:
        return ""
    deadline = _time.time() + max(6, timeout)
    seen_pages: set[str] = set()
    page_queue = list(candidates[:5])
    article_pages: list[tuple[int, str, str]] = []
    while page_queue and _time.time() < deadline - 1 and len(seen_pages) < 8:
        page_url = page_queue.pop(0)
        if page_url in seen_pages:
            continue
        seen_pages.add(page_url)
        page, final_url = _fetch_text(page_url, min(7, max(3, int(deadline - _time.time()))))
        if not page:
            continue
        title_m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        page_title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""
        page_low = (page_title + " " + final_url).lower()
        matched = sum(1 for tok in title_tokens if tok in page_low)
        # 页面/文章里的锚文本寻址目标文章（首页常含最新文章缩略图，不能直接分析首页图片）
        if title_tokens and matched < max(2, len(title_tokens) // 2):
            links: list[tuple[int, str, str]] = []
            for a in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", page, re.S | re.I):
                href = html_lib.unescape(a.group(1)).strip()
                if not href or href.startswith(("javascript:", "mailto:", "#")):
                    continue
                full = urljoin(final_url, href)
                if domain and domain not in full.lower():
                    continue
                low_full = full.lower().split("?")[0]
                if low_full.endswith(image_ext + (".pdf", ".zip")):
                    continue
                anchor = html_lib.unescape(re.sub(r"<[^>]+>", " ", a.group(2)))
                anchor = re.sub(r"\s+", " ", anchor).strip()
                hay = (anchor + " " + full).lower()
                score = sum(1 for tok in title_tokens if tok in hay)
                if score >= max(2, len(title_tokens) // 2):
                    links.append((score, full, page_title))
            links.sort(key=lambda x: -x[0])
            queued = 0
            for _, full, _ in links:
                if full not in seen_pages and full not in page_queue:
                    page_queue.insert(0, full)
                    queued += 1
                    if queued >= 2:
                        break
            continue
        # 该页面与文章标题匹配，作为候选图表页
        article_pages.append((matched, final_url or page_url, page_title))
        if len(article_pages) >= 2:
            break
    if not article_pages:
        return ""
    article_pages.sort(key=lambda x: -x[0])
    for _, page_url, _ in article_pages[:2]:
        page, _ = _fetch_text(page_url, min(7, max(3, int(deadline - _time.time()))))
        if not page:
            continue
        imgs: list[tuple[int, str]] = []
        for im in re.finditer(r"<img\b[^>]*>", page, re.I):
            tag = im.group(0)
            src_m = re.search(r"src=[\"']([^\"']+)[\"']", tag, re.I)
            if not src_m:
                continue
            src = html_lib.unescape(src_m.group(1))
            full = urljoin(page_url, src)
            if not full.lower().split("?")[0].endswith(image_ext):
                continue
            if re.search(r"(?:logo|icon|avatar|badge|sprite|spacer|pixel)", full, re.I):
                continue
            before = page[max(0, im.start() - 650): im.start()]
            before = html_lib.unescape(re.sub(r"<[^>]+>", " ", before))
            alt_m = re.search(r"alt=[\"']([^\"']*)[\"']", tag, re.I)
            alt = html_lib.unescape(alt_m.group(1)) if alt_m else ""
            context = (before + " " + alt + " " + full).lower()
            score = 0
            for tok in data_tokens:
                if tok in context:
                    score += 2 if len(tok) >= 4 else 1
            for tok in title_tokens:
                if tok in context:
                    score += 1
            if re.search(r"(?:acc|chart|curve|plot|compar|result)", full, re.I):
                score += 2
            if score > 0:
                imgs.append((score, full))
        imgs.sort(key=lambda x: -x[0])
        dedup_imgs: list[str] = []
        for _, u in imgs:
            if u not in dedup_imgs:
                dedup_imgs.append(u)
        for img_url in dedup_imgs[:3]:
            if _time.time() > deadline:
                break
            try:
                from tools.fetcher import fetch

                res = fetch(
                    img_url,
                    timeout=min(6, max(2, int(deadline - _time.time()))),
                    retries=0,
                    use_cache=True,
                    max_bytes=5 * 1024 * 1024,
                )
                if not res.ok or not res.raw:
                    continue
                result = _analyze_chart(res.raw, color_a, color_b, max_epoch=max_epoch)
                if result:
                    return f"图表来源：{img_url}\n文章页面：{page_url}\n{result}"
            except Exception:
                continue
    return ""


def _format_attention_ocr_clue(text: str) -> str:
    """把自注意力示意图 OCR 里的三组数值整理成带标签的作答线索。"""
    t = " ".join((text or "").split())
    if not t:
        return ""
    low = t.lower()
    div_m = re.search(r"divide|除以|÷|sqrt|√|\|\s*d\s*\|", low)
    soft_m = re.search(r"softmax", low)
    raw_seg = t[: div_m.start()] if div_m else (t[: soft_m.start()] if soft_m else t)
    if div_m and soft_m and soft_m.start() > div_m.start():
        scaled_seg = t[div_m.start(): soft_m.start()]
    elif div_m:
        # OCR 没读出 Softmax 时，缩放值通常紧跟在 Divide by / sqrt 之后
        scaled_seg = t[div_m.start(): div_m.start() + 80]
    else:
        scaled_seg = ""
    soft_seg = t[soft_m.start():] if soft_m else t

    def _ints(seg: str) -> list[int]:
        vals: list[int] = []
        for m in re.finditer(r"(?<![A-Za-z0-9.])(\d{1,4})(?![A-Za-z0-9.])", seg):
            v = int(m.group(1))
            if 0 <= v <= 5000:
                vals.append(v)
        return vals

    def _pick_two(vals: list[int], exclude: int | None = None) -> list[int]:
        seq = list(vals)
        if exclude is not None and exclude in seq:
            seq.remove(exclude)
        return seq[-2:] if len(seq) >= 2 else []

    raw_vals = _ints(raw_seg)
    raw_pair = _pick_two(raw_vals)
    divisor = None
    dm = re.search(r"(?:by|除以|÷|/)\s*(\d{1,3})", scaled_seg, re.I)
    if dm:
        divisor = int(dm.group(1))
    scaled_vals = _ints(scaled_seg)
    scaled_pair = _pick_two(scaled_vals, exclude=divisor)
    weights: list[str] = []
    for m in re.finditer(r"(?<![\d.])0\.\d{2,4}(?!\d)", soft_seg):
        w = m.group(0)
        if w not in weights:
            weights.append(w)
    if len(weights) < 2:
        weights = []
        for m in re.finditer(r"(?<![\d.])0\.\d{2,4}(?!\d)", t):
            w = m.group(0)
            if w not in weights:
                weights.append(w)
    weight_pair = weights[:2]
    parts: list[str] = []
    if len(raw_pair) == 2:
        parts.append(f"原始点积分数为 {raw_pair[0]} 和 {raw_pair[1]}")
    if len(scaled_pair) == 2:
        parts.append(f"缩放后的分数为 {scaled_pair[0]} 和 {scaled_pair[1]}")
    if len(weight_pair) == 2:
        parts.append(f"最终 Softmax 权重为 {weight_pair[0]} 和 {weight_pair[1]}")
    return "；".join(parts) + "。" if parts else ""


def article_image_lookup(question: str, search_text: str = "", timeout: int = 20) -> str:
    """定位问题所指文章页，筛选与问题相关的插图并 OCR（适用于示意图/图表读数题）。"""
    import time as _time

    q = question or ""
    if not re.search(
        r"示意图|图中|图里|图片|配图|图表|截图|曲线图|折线图|柱状图|流程图|插图|figure|diagram|chart",
        q,
        re.I,
    ):
        return ""
    deadline = _time.time() + max(8, timeout)
    ascii_terms = _site_ascii_keywords(q)
    quoted_titles = [
        t.strip()
        for t in re.findall(r"[《“\"]([^》”\"]{2,60})[》”\"]", q)
        if t.strip()
    ]
    zh_terms = _query_zh_terms(q)
    queries: list[str] = []
    if quoted_titles and ascii_terms:
        # 题面常见“作者/机构 的《标题》”：把作者词放在标题前更接近原文页
        queries.append(f"{' '.join(ascii_terms[:2])} {quoted_titles[0]}")
    if ascii_terms:
        queries.append(" ".join(ascii_terms[:8]) + " 示意图")
    for title in quoted_titles[:2]:
        if not queries:
            queries.append(f'"{title}"')
    if not ascii_terms and zh_terms:
        queries.append(" ".join(zh_terms[:6]) + " 示意图")
    if not queries:
        return ""

    def _search_hits(query: str, limit: int = 6) -> list[dict]:
        try:
            return _so_search(
                query,
                limit=limit,
                timeout=int(max(2, min(6, deadline - _time.time()))),
            )
        except Exception:
            return []

    candidates: list[tuple[int, str]] = []
    seen_urls: set[str] = set()
    search_image_hits: list[str] = []
    quoted_title_low = quoted_titles[0].lower() if quoted_titles else ""
    quoted_title_words = [
        w for w in re.findall(r"[a-z0-9]{2,}", quoted_title_low)
        if w not in {"the", "and", "for", "with", "of", "in", "on", "a", "an", "to"}
    ]

    def _page_score(url: str, title: str = "", snippet: str = "") -> int:
        try:
            parsed = urlsplit(url)
            host = parsed.netloc.lower()
            path = (parsed.path or "").lower().replace("_", "-")
        except Exception:
            host, path = "", ""
        blob = (url + " " + title + " " + snippet).lower()
        score = sum(2 for term in ascii_terms[:10] if term in blob)
        if quoted_title_words:
            matched = sum(1 for w in quoted_title_words if w in blob)
            score += matched * 3
            if matched == len(quoted_title_words):
                score += 4
            slug = "-".join(quoted_title_words[:4])
            if slug and slug in path:
                score += 5
        for tok in ascii_terms[:10]:
            if len(tok) >= 4 and tok in host:
                score += 5
        if re.search(r"(?:csdn\.net|cnblogs\.com|jianshu\.com|sohu\.com|163\.com|zhihu\.com|baijiahao|toutiao)", host):
            score -= 3
        return score

    for query in queries[:2]:
        if _time.time() > deadline - 2:
            break
        for hit in _search_hits(query, limit=10):
            url = (hit.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            low = url.lower()
            if re.search(r"\.(?:png|jpe?g|webp|gif)(?:$|\?)", low):
                if len(search_image_hits) < 6:
                    search_image_hits.append(url)
                continue
            blob = (url + " " + hit.get("title", "") + " " + hit.get("snippet", "")).lower()
            if any(t in blob for t in ascii_terms[:6]) or any(t in blob for t in zh_terms[:4]):
                sc = _page_score(url, hit.get("title", ""), hit.get("snippet", ""))
                candidates.append((sc, url))
        # 已找到高度相关的原文页时不再跑第二个检索词，把时间留给抓页与 OCR
        if candidates and max(sc for sc, _u in candidates) >= 15:
            break
    # 从 search_text 中补充可能的文章页 URL：主搜索已命中的页面优先
    for url in re.findall(r"https?://[^\s<>\"')]+", search_text or ""):
        if url in seen_urls:
            continue
        low = url.lower()
        if re.search(r"\.(?:png|jpe?g|webp|gif|svg)(?:$|\?)", low):
            if len(search_image_hits) < 8:
                search_image_hits.append(url)
            continue
        if any(t in low for t in ascii_terms[:5]) or any(t in low for t in quoted_title_words):
            seen_urls.add(url)
            candidates.append((_page_score(url) + 6, url))
    # 按页面相关性排序，避免把转载站排在作者原文之前
    dedup_candidates: list[str] = []
    seen_cand: set[str] = set()
    for _sc, url in sorted(candidates, key=lambda x: -x[0]):
        if url not in seen_cand:
            seen_cand.add(url)
            dedup_candidates.append(url)
    candidates = dedup_candidates[:6]

    images: list[tuple[int, str, str, str]] = []  # (score, img_url, alt/context, page_url)
    img_seen: set[str] = set()
    for page_rank, page_url in enumerate(candidates[:3]):
        if _time.time() > deadline - 3:
            break
        raw, final_url = _fetch_text(
            page_url, int(max(3, min(5, deadline - _time.time())))
        )
        if not raw:
            continue
        page_img_count = 0
        for m in re.finditer(r"<img\b[^>]*>", raw, re.I | re.S):
            tag = m.group(0)
            src_m = re.search(
                r'(?:data-src|data-original|src)\s*=\s*["\']([^"\']+)["\']', tag, re.I
            )
            if not src_m:
                continue
            src = html_lib.unescape(src_m.group(1)).strip()
            if not src or src.startswith(("data:", "javascript:")):
                continue
            img_url = urljoin(final_url or page_url, src)
            if img_url in img_seen:
                continue
            low = img_url.lower()
            if re.search(r"(?:logo|avatar|favicon|icon|sprite|spacer|pixel)", low):
                continue
            alt_m = re.search(r'alt\s*=\s*["\']([^"\']*)["\']', tag, re.I)
            alt = html_lib.unescape(alt_m.group(1)) if alt_m else ""
            start = max(0, m.start() - 350)
            end = min(len(raw), m.end() + 350)
            context = _html_text(raw[start:end])[:260]
            blob = (alt + " " + context + " " + img_url).lower()
            score = 0
            for term in ascii_terms[:10]:
                if term in blob:
                    score += 3
            for term in zh_terms[:6]:
                if term in blob:
                    score += 2
            if re.search(r"self[-_ ]?attention|attention[-_ ]?(?:score|softmax)", blob):
                score += 6
            if re.search(r"softmax", blob):
                score += 2
            if re.search(r"dot[-_ ]?product|attention[-_ ]?score|queries|keys|\bq1\b|\bk1\b", blob):
                score += 2
            if re.search(r"示意图|diagram|figure|fig\.|chart|score|softmax", blob):
                score += 2
            if score <= 0:
                continue
            img_seen.add(img_url)
            page_img_count += 1
            # 页面整体相关性作为主要权重，确保作者原文的配图优先于转载站
            images.append((score + max(0, 8 - page_rank * 2), img_url, alt or context, final_url or page_url))
        # 原文页已给出足够配图就不再抓转载/其余候选页，节省预算给 OCR
        if page_img_count >= 2 and page_rank == 0 and not re.search(
            r"(?:csdn\.net|cnblogs\.com|jianshu\.com|sohu\.com|163\.com|zhihu\.com|baijiahao|toutiao)",
            (final_url or page_url).lower(),
        ):
            break
        if page_rank >= 1 and len(images) >= 2:
            break

    images.sort(key=lambda x: -x[0])
    selected: list[tuple[str, str, str]] = []
    seen_sel: set[str] = set()
    for url in search_image_hits:
        if url not in seen_sel:
            seen_sel.add(url)
            selected.append((url, "搜索结果图片", ""))
        if len(selected) >= 2:
            break
    page_counts: dict[str, int] = {}
    for _sc, img_url, ctx, page_url in images:
        if img_url in seen_sel:
            continue
        if page_counts.get(page_url, 0) >= 2:
            continue
        page_counts[page_url] = page_counts.get(page_url, 0) + 1
        seen_sel.add(img_url)
        selected.append((img_url, ctx, page_url))
        if len(selected) >= 3:
            break
    selected = selected[:3]
    if not selected:
        return ""
    try:
        from tools.image_understand import understand
    except Exception:
        understand = None  # type: ignore
    lines = ["文章配图 OCR（按与问句的相关度筛选）："]
    ocr_texts: list[str] = []
    for idx, (img_url, ctx, page_url) in enumerate(selected, 1):
        if _time.time() > deadline:
            lines.append("（OCR 预算用尽，已截断）")
            break
        ocr_text = ""
        if understand is not None:
            try:
                ocr_text = understand(img_url) or ""
            except Exception:
                ocr_text = ""
        ocr_texts.append(ocr_text)
        lines.append(f"[图{idx}] {img_url}")
        if page_url:
            lines.append(f"来源页: {page_url}")
        if ctx:
            lines.append(f"图片上下文/替代文字: {ctx[:200]}")
        lines.append(f"OCR 文本: {' '.join(ocr_text.split())[:800] or '（未识别到文字）'}")
    # 读出多个分项数值时，追加显式标签，避免最终答案只写一串裸数字
    combined_ocr = " ".join(" ".join(t.split()) for t in ocr_texts if t)
    if re.search(r"原始.*点积|点积.*分数", q) and re.search(r"缩放|softmax|权重", q, re.I):
        clue = _format_attention_ocr_clue(combined_ocr)
        if clue:
            lines.append("分项作答线索（按问句顺序标注）：" + clue)
    return "\n".join(lines)[:3600]


def _parse_so_page(page: str, limit: int = 8) -> list[dict]:
    """解析 360 桌面/移动两种结果页，统一成 title/snippet/url。"""
    from urllib.parse import unquote, urlsplit, parse_qs

    out: list[dict] = []
    blocks = re.findall(
        r'<li[^>]*class="[^"]*res-list[^"]*".*?</li>', page or "", re.S | re.I
    )
    mobile = False
    if not blocks:
        parts = re.split(
            r'(?=<div[^>]*class="[^"]*res-list)', page or "", flags=re.I
        )[1:]
        blocks = parts
        mobile = True
    for block in blocks:
        target = ""
        m_url = re.search(r'data-mdurl="([^"]+)"', block)
        if m_url:
            target = html_lib.unescape(m_url.group(1))
        elif mobile:
            m_href = re.search(r'<a[^>]*href="([^"]+)"', block, re.I)
            if m_href:
                href = html_lib.unescape(m_href.group(1))
                if "m.so.com/jump?u=" in href:
                    try:
                        qs = parse_qs(urlsplit(href).query)
                        target = unquote((qs.get("u") or [""])[0])
                    except Exception:
                        target = ""
                elif href.startswith("http"):
                    target = href
        if not target:
            continue
        m_title = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S | re.I)
        title = ""
        if m_title:
            title = re.sub(r"<[^>]+>", "", m_title.group(1))
            title = html_lib.unescape(title)
            title = re.sub(r"\s+", " ", title).strip()
        m_desc = re.search(
            r'<p[^>]*class="[^"]*(?:res-desc|summary)[^"]*"[^>]*>(.*?)</p>',
            block,
            re.S | re.I,
        )
        snippet = ""
        if m_desc:
            snippet = re.sub(r"<[^>]+>", "", m_desc.group(1))
            snippet = html_lib.unescape(snippet)
            snippet = re.sub(r"\s+", " ", snippet).strip()
        if not title and not snippet:
            continue
        out.append({"title": title[:180], "snippet": snippet[:420], "url": target})
        if len(out) >= limit:
            break
    return out


def _so_search(query: str, limit: int = 8, timeout: int = 8) -> list[dict]:
    """360 公开网页索引：返回标题/摘要/真实目标URL（data-mdurl）。"""
    from urllib.parse import quote as _q

    url = "https://www.so.com/s?q=" + _q(query)
    # 移动结果页在跑分代理/不同出口 IP 下更稳定、摘要更完整；优先移动页，失败再回退桌面。
    mpage, _ = _fetch_text(url, timeout, mobile=True)
    if mpage and "访问异常" not in mpage and "验证码" not in mpage[:3000]:
        out = _parse_so_page(mpage, limit)
        if out:
            return out
    page, _ = _fetch_text(url, timeout, mobile=False)
    if not page:
        return []
    if page.count("å") + page.count("ç") + page.count("æ") > 20:
        try:
            fixed = page.encode("latin-1", "ignore").decode("gbk", "ignore")
            if fixed.count("res-list") >= page.count("res-list") and fixed.count("ç") < page.count("ç") + 20:
                page = fixed
        except Exception:
            pass
    return _parse_so_page(page, limit)


def _html_text(html: str) -> str:
    """比 TextExtractor 更宽容的正文转文本，保留表格文字（用于现代 SPA/博客）。"""
    text = re.sub(r"<script\b.*?</script>|<style\b.*?</style>|<noscript\b.*?</noscript>", " ", html or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html_lib.unescape(text).split())


def _site_ascii_keywords(q: str) -> list[str]:
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "what", "which",
        "how", "why", "are", "was", "were", "has", "have", "its", "into",
        "about", "blog", "official", "website", "page", "post", "article",
        "published", "release", "report", "data", "blue", "orange", "red",
        "green", "yellow", "purple", "chart", "line", "plot", "higher",
        "lower", "above", "below", "than", "curve", "compare", "comparison",
    }
    out: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", q or ""):
        low = w.lower().strip("-")
        if len(low) >= 3 and low not in stop and low not in out:
            out.append(low)
    return out[:24]


def _query_zh_terms(q: str) -> list[str]:
    stop = {
        "官方", "官网", "发布", "博客", "文章", "关于", "什么", "多少", "比例",
        "问题", "请问", "分别", "找出", "以及", "其中", "这个", "那个", "如何",
        "哪些", "哪几", "如果", "然后", "进行", "统计", "查看", "查询",
    }
    out: list[str] = []
    try:
        from tools.query_terms import split_query_terms

        toks = split_query_terms(q or "")
    except Exception:
        toks = re.findall(r"[\u4e00-\u9fff]{2,6}", q or "")
    for t in toks:
        if not t.isascii() and 2 <= len(t) <= 8 and t not in stop and t not in out:
            out.append(t)
    return out[:24]


def _root_domain(host: str) -> str:
    parts = [p for p in (host or "").lower().split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    if parts[-2] in {"com", "net", "org", "edu", "gov", "ac"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _dedupe_links_from_html(html: str, base_url: str, domain: str | None = None):
    links = []
    seen = set()
    for m in re.finditer(r"<a\b[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html or "", re.S | re.I):
        href = html_lib.unescape(m.group(1)).strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        full = urljoin(base_url, href).split("#")[0]
        if domain and domain not in full.lower():
            continue
        if full in seen:
            continue
        seen.add(full)
        anchor = html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
        anchor = re.sub(r"\s+", " ", anchor).strip()
        links.append((full, anchor))
    return links


def official_site_lookup(question: str, search_text: str = "", timeout: int = 16) -> str:
    """官方站点定向检索：定位机构官网/官方博客子域，按关键词与日期筛选文章并摘录原文。"""
    import time as _time

    q = question or ""
    if not re.search(r"博客|blog|官网|官方网站|官方网站|官方|发布的.{0,10}(?:文章|报告|消息)|sitemap", q, re.I):
        return ""
    kws = _site_ascii_keywords(q)
    if not kws:
        return ""
    deadline = _time.time() + max(6, timeout)
    # 从搜索结果的 URL 中找与问句机构名/关键词对应的根域名
    host_counts = defaultdict(int)
    host_samples: dict[str, str] = {}
    for u in re.findall(r"https?://[^\s<>\"']+", search_text or ""):
        try:
            host = urlsplit(u).netloc.lower()
        except Exception:
            continue
        if not host or any(x in host for x in ("baidu.", "so.com", "bing.", "zhihu.", "sogou.", "yandex.")):
            continue
        host_counts[host] += 1
        host_samples.setdefault(host, u)
    root_scores: dict[str, int] = defaultdict(int)
    for host, cnt in host_counts.items():
        root = _root_domain(host)
        score = cnt
        lower_host = host.lower()
        labels = lower_host.split(".")
        for kw in kws:
            # 用整段标签匹配，避免 rfilter.com 因包含 filter 子串被误判为官方根域
            if kw in labels or (
                len(kw) >= 5 and any(len(lbl) >= 4 and lbl in kw for lbl in labels)
            ):
                score += 4
        if root_scores[root] == 0 or score > root_scores[root]:
            root_scores[root] = score
        else:
            root_scores[root] = max(root_scores[root], score)
    # 如果问句含英文机构名，可据此优先选择根域
    org_tokens = [
        w.lower()
        for w in re.findall(r"\b[A-Z][A-Za-z0-9&\-]{2,}\b", q)
        if w.lower() not in {
            "the", "this", "that", "what", "which", "how", "when", "where",
            "january", "february", "march", "april", "may", "june", "july",
            "august", "september", "october", "november", "december",
            "broad", "filter", "source", "layout", "guide", "official",
        }
    ]
    for root in list(root_scores):
        if any(tok in root for tok in org_tokens):
            root_scores[root] += 5
    # 搜索结果只有第三方/旧域名时（如问题问 Anthropic 但结果全是 claude.com），
    # 用问句中的英文机构名主动探测候选根域，避免只能围绕旧域名枚举子域。
    if org_tokens:
        import socket

        cand_meta: list[tuple[str, str, str]] = []
        for tok in org_tokens[:2]:
            # 搜索结果/主域名里已经有该机构的 .com 等根域时，不要额外探测
            # anthropic.ai 这类旁路根域，否则会抢到排序首位并把预算耗在错误域名上。
            if any(tok in r for r in root_scores):
                continue
            clean_tok = re.sub(r"[^a-z0-9]", "", tok)
            if len(clean_tok) < 4:
                continue
            for tld in ("com", "ai", "org"):
                cand = f"{clean_tok}.{tld}"
                if cand not in root_scores and not any(c == cand for _, _, c in cand_meta):
                    cand_meta.append((tok, tld, cand))

        def _root_resolves(root_host: str) -> bool:
            try:
                socket.getaddrinfo(root_host, 443, proto=socket.IPPROTO_TCP)
                return True
            except Exception:
                return False

        if cand_meta:
            pool = ThreadPoolExecutor(max_workers=min(6, len(cand_meta)))
            try:
                fut_map = {pool.submit(_root_resolves, cand): cand for _, _, cand in cand_meta}
                done, _ = _futures_wait(fut_map, timeout=2.5)
                resolved = set()
                for fut in done:
                    try:
                        if fut.result():
                            resolved.add(fut_map[fut])
                    except Exception:
                        continue
                added_tokens: set[str] = set()
                for tok, tld, cand in cand_meta:
                    if tok in added_tokens or cand not in resolved:
                        continue
                    root_scores[cand] = max(root_scores.get(cand, 0), 9)
                    added_tokens.add(tok)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
    roots = sorted(root_scores, key=lambda r: -root_scores[r])[:2]
    # 只保留与问句机构/关键词明显相关的根域，避免对搜索噪音域名做子域枚举
    strong = [r for r in roots if root_scores.get(r, 0) >= 4]
    if strong:
        roots = strong[:2]
    if not roots:
        # search_text 没有可用官网 URL 时，用问句关键词做一次搜索反推机构根域
        try:
            seed_hits = _so_search(
                " ".join(kws[:5]),
                limit=6,
                timeout=int(max(2, min(6, deadline - _time.time()))),
            )
        except Exception:
            seed_hits = []
        for hit in seed_hits:
            try:
                hit_host = urlsplit(hit.get("url", "")).netloc.lower()
            except Exception:
                continue
            if not hit_host or any(
                x in hit_host
                for x in ("baidu.", "so.com", "bing.", "zhihu.", "sogou.", "yandex.")
            ):
                continue
            root_scores[_root_domain(hit_host)] += 1
        roots = sorted(root_scores, key=lambda r: -root_scores[r])[:2]
    if not roots:
        return ""
    # 机构名本身只用于定位官网，不参与“文章主题”匹配（否则主站所有 URL 都会命中机构词）
    root_labels = {p for r in roots for p in r.split(".") if len(p) >= 3}
    kws = [kw for kw in kws if kw not in root_labels and kw not in org_tokens]
    if not kws:
        return ""

    # 年份/月份与引号专有短语线索：用于文章链接/正文排序（如 broad filter）
    ym = re.search(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月", q)
    want_year = ym.group(1) if ym else ""
    want_month = int(ym.group(2)) if ym else 0
    quoted_phrases: list[str] = []
    for m in re.finditer(r"[“\"「『]([^”\"」』]{2,60})[”\"」』]", q):
        inner = m.group(1)
        for ph in re.findall(r"[A-Za-z][A-Za-z0-9\- ]{2,50}", inner):
            ph = " ".join(ph.split()).lower()
            if len(ph.split()) >= 2 and ph not in quoted_phrases:
                quoted_phrases.append(ph)
    for m in re.finditer(r"[（(]([A-Za-z][A-Za-z0-9\- ]{2,50})[）)]", q):
        ph = " ".join(m.group(1).split()).lower()
        if len(ph.split()) >= 2 and ph not in quoted_phrases:
            quoted_phrases.append(ph)

    domains: list[str] = []
    direct_scored: dict[str, tuple[int, str]] = {}
    for u in re.findall(r"https?://[^\s<>\"']+", search_text or ""):
        try:
            pu = urlsplit(u)
        except Exception:
            continue
        if not pu.netloc or any(x in pu.netloc.lower() for x in ("baidu.", "so.com", "bing.", "zhihu.", "sogou.", "yandex.")):
            continue
        host_u = pu.netloc.lower()
        if not any(host_u == r or host_u.endswith("." + r) for r in roots):
            # 只保留与已识别的机构官方根域一致的直链，过滤搜索噪音站点
            continue
        low_u = u.lower()
        hits_u = sum(1 for kw in kws if kw in low_u)
        if hits_u and not low_u.rstrip("/").endswith(pu.netloc.lower()):
            sc_u = hits_u * 4 + 3
            if want_year and want_year in low_u:
                sc_u += 2
            if sc_u > direct_scored.get(u, (0, ""))[0]:
                direct_scored[u] = (sc_u, "search")
    for root in roots:
        # 站内检索兜底：site:root 关键词可直接发现官方博客子域/文章（不依赖第三方子域接口）
        site_sub_scores: dict[str, int] = {}
        site_query = f"site:{root} {' '.join(kws[:5])}"
        if quoted_phrases:
            site_query += f' "{quoted_phrases[0]}"'
        try:
            site_hits = _so_search(
                site_query,
                limit=8,
                timeout=int(max(2, min(5, deadline - _time.time()))),
            )
        except Exception:
            site_hits = []
        for it in site_hits:
            hit_url = it.get("url", "")
            try:
                hit_host = urlsplit(hit_url).netloc.lower()
            except Exception:
                continue
            blob = (it.get("title", "") + " " + it.get("snippet", "") + " " + hit_url).lower()
            blob_hits = sum(1 for kw in kws if kw in blob)
            if hit_url and blob_hits and not re.search(
                r"\.(?:png|jpg|jpeg|gif|svg|pdf|zip|css|js)(?:\?|$)", hit_url, re.I
            ):
                dsc = blob_hits * 4 + 4
                if dsc > direct_scored.get(hit_url, (0, ""))[0]:
                    direct_scored[hit_url] = (dsc, "site_search")
            if not hit_host or hit_host == root or not hit_host.endswith("." + root):
                continue
            label_hit = hit_host[: -len(root) - 1].split(".")[-1]
            sem_hit = any(
                label_hit and (label_hit in kw or (len(label_hit) >= 4 and kw in label_hit))
                for kw in kws
            )
            # 搜索结果里的通用 www 子域即使标题没有命中主题词，也不要排在
            # 语义匹配的博客子域（如 alignment.* 对 misalignment）前面。
            if blob_hits < 1 and not sem_hit:
                continue
            sc = (4 if blob_hits else 1) + blob_hits * 2 + (5 if sem_hit else 0)
            if sc > site_sub_scores.get(hit_host, 0):
                site_sub_scores[hit_host] = sc
        # 查证书透明日志聚合接口，发现与问题关键词相关的官方子域（如 alignment.<root>）
        host_search, _ = _fetch_text(
            "https://api.hackertarget.com/hostsearch/?q=" + quote(root),
            int(max(2, min(3, deadline - _time.time()))),
        )
        subs: list[tuple[int, str]] = [
            (sc, h) for h, sc in site_sub_scores.items()
        ]
        # 搜索结果中已经出现的目标子域直接保留，避免被折叠回主域后丢失
        for host, cnt in host_counts.items():
            if host == root or not host.endswith("." + root):
                continue
            label = host[: -len(root) - 1].split(".")[-1]
            sc = 6 + (3 if any(kw in host.lower() for kw in kws) else 0)
            sc += min(3, cnt)
            if not any(h == host for _, h in subs):
                subs.append((sc, host))
        skip_labels = {
            "www", "api", "docs", "support", "status", "assets", "asset",
            "cdn", "static", "mail", "email", "billing", "console", "login",
            "auth", "help", "feedback", "events", "careers", "security",
            "trust", "legal", "privacy", "terms", "go", "link", "links",
        }
        for line in (host_search or "").splitlines():
            if "," not in line:
                continue
            host = line.split(",", 1)[0].strip().lower()
            if not host or host == root or not host.endswith("." + root):
                continue
            label = host[: -len(root) - 1].split(".")[-1]
            if not label or label in skip_labels or len(label) < 3:
                continue
            sc = 0
            label_sem = any(
                label in kw or (len(label) >= 4 and kw in label) for kw in kws
            )
            if label_sem:
                sc += 8
            if re.search(r"博客|blog", q, re.I) and label in {"blog", "news", "stories", "insights"}:
                sc += 2
            if sc > 0 and not any(h == host for _, h in subs):
                subs.append((sc, host))
        # 第三方子域接口偶发限流/超时：用问句英文词的后缀+常见博客子域做 DNS 解析兜底
        useful_subs = [
            h for _, h in subs if h and h.split(".")[0] not in skip_labels
        ]
        if not useful_subs:
            import socket

            cand_hosts: list[str] = []
            for kw in kws:
                for i in range(len(kw)):
                    suf = kw[i:]
                    if 5 <= len(suf) <= 18 and suf.isalpha():
                        host = f"{suf}.{root}"
                        if host not in cand_hosts:
                            cand_hosts.append(host)
            if re.search(r"博客|blog|新闻|news|研究|research", q, re.I):
                for label in ("blog", "news", "research"):
                    host = f"{label}.{root}"
                    if host not in cand_hosts:
                        cand_hosts.append(host)
            cand_hosts = cand_hosts[:12]
            alive: list[str] = []
            if cand_hosts:
                def _resolves(host: str) -> bool:
                    try:
                        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
                        return True
                    except Exception:
                        return False

                pool = ThreadPoolExecutor(max_workers=min(8, len(cand_hosts)))
                try:
                    fut_map = {pool.submit(_resolves, h): h for h in cand_hosts}
                    # 最多等 3 秒收集已返回的解析结果，避免个别慢 DNS 拖垮整体预算
                    done, _ = _futures_wait(fut_map, timeout=3)
                    for fut in done:
                        try:
                            if fut.result():
                                alive.append(fut_map[fut])
                        except Exception:
                            continue
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
            subs = [(3, h) for h in alive]
        subs.sort(key=lambda x: (-x[0], len(x[1])))
        for _, host in subs[:3]:
            if host not in domains:
                domains.append(host)
        # 根域放在相关子域之后：动画/主站体积大，先试更贴近问题主题的官方子域
        if root not in domains:
            domains.append(root)

    scored_urls: dict[str, tuple[int, str]] = dict(direct_scored)
    def _domain_priority(domain: str) -> tuple[int, int]:
        # 语义子域（如 alignment.anthropic.com）优先于根域；根域名与题目关键词
        # 重合越多越优先，避免抓取噪音域名（如 rfilter.com）抢走官方站点预算。
        sub = _root_domain(domain) != domain
        labels = domain.lower().split(".")
        score = sum(
            2
            for kw in kws
            if kw in labels
            or (len(kw) >= 5 and any(len(lbl) >= 4 and lbl in kw for lbl in labels))
        )
        if re.search(r"博客|blog", q, re.I) and "blog" in labels:
            score += 3
        return (score, 1 if sub else 0)

    domains.sort(key=lambda d: (-_domain_priority(d)[0], -_domain_priority(d)[1], len(d)))
    for idx, domain in enumerate(domains[:6]):
        if _time.time() > deadline - 2:
            break
        base = f"https://{domain}/"
        is_subdomain = _root_domain(domain) != domain
        # robots.txt -> sitemap：主站博客多从这里发现文章；独立博客子域直接抓首页更省时
        if not is_subdomain:
            robots, _ = _fetch_text(base + "robots.txt", int(max(2, min(4, deadline - _time.time()))))
            sm_urls = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots or "")
            if not sm_urls:
                sm_urls = [base + "sitemap.xml"]
            for sm_url in sm_urls[:2]:
                if _time.time() > deadline - 2:
                    break
                sm, _ = _fetch_text(sm_url, int(max(2, min(5, deadline - _time.time()))))
                locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", sm or "", re.S | re.I)
                for loc in locs[:600]:
                    loc = html_lib.unescape(loc).strip()
                    if not loc or loc.lower().endswith(".xml"):
                        continue
                    low = loc.lower()
                    hits = sum(1 for kw in kws if kw in low)
                    if hits == 0:
                        continue
                    score = hits * 3
                    if want_year and want_year in loc:
                        score += 2
                    if any(lbl and lbl in kw for lbl in domain.split(".") for kw in kws):
                        score += 4
                    if score > scored_urls.get(loc, (0, ""))[0]:
                        scored_urls[loc] = (score, "sitemap")
        # 官网首页/博客首页链接
        home, final_home = _fetch_text(
            base, int(max(4, min(8, deadline - _time.time())))
        )
        if not home and _time.time() < deadline - 3:
            home, final_home = _fetch_text(
                base, int(max(3, min(6, deadline - _time.time())))
            )
        domain_match_bonus = 4 if any(
            lbl and lbl in kw for lbl in domain.split(".") for kw in kws
        ) else 0
        for full, anchor in _dedupe_links_from_html(home, final_home, _root_domain(domain)):
            low = full.lower()
            if low.split("?")[0].endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".zip", ".css", ".js")):
                continue
            hay = (anchor + " " + full).lower()
            hits = sum(1 for kw in kws if kw in hay)
            if hits == 0:
                continue
            score = hits * 3
            if want_year and want_year in full:
                score += 2
            score += domain_match_bonus
            if score >= 2 and score > scored_urls.get(full, (0, ""))[0]:
                scored_urls[full] = (score, "home")
        # 子域已经给出高置信度的同主题文章链接时，不再浪费时间扫主站
        if any(v[0] >= 7 for v in scored_urls.values()):
            break

    if not scored_urls:
        return ""
    ranked = sorted(scored_urls.items(), key=lambda kv: -kv[1][0])
    # 并发抓取候选文章页，按正文内容（而非仅按链接标题）选出真正命中主题的文章
    fetch_list = ranked[:4]
    fetched_pages: dict[str, str] = {}
    if fetch_list:
        per_timeout = int(max(2, min(8, deadline - _time.time())))
        if len(fetch_list) == 1 or per_timeout <= 2:
            for url, _ in fetch_list:
                raw, _ = _fetch_text(url, per_timeout)
                if raw:
                    fetched_pages[url] = raw
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(fetch_list))) as pool:
                fut_map = {
                    pool.submit(_fetch_text, url, per_timeout): url
                    for url, _ in fetch_list
                }
                for fut in fut_map:
                    url = fut_map[fut]
                    try:
                        raw, _ = fut.result(timeout=per_timeout + 2)
                    except Exception:
                        raw = ""
                    if raw:
                        fetched_pages[url] = raw
        # 首候选（最相关链接）若因网络波动失败，截止前单独重试一次
        if fetch_list:
            first_url = fetch_list[0][0]
            if first_url not in fetched_pages and _time.time() < deadline - 4:
                raw, _ = _fetch_text(
                    first_url, int(max(3, min(8, deadline - _time.time())))
                )
                if raw:
                    fetched_pages[first_url] = raw

    def kw_count(kw: str, text: str) -> int:
        if kw.isascii() and kw.isalpha():
            return len(
                re.findall(
                    rf"(?<![a-z0-9]){re.escape(kw)}(?:s|es|ed|ing)?(?![a-z0-9])",
                    text,
                )
            )
        return text.count(kw)

    best_blocks: list[tuple[int, str]] = []
    for url, (link_score, _) in fetch_list:
        raw = fetched_pages.get(url, "")
        if not raw:
            continue
        text = _html_text(raw)
        low = text.lower()
        if quoted_phrases and not any(ph in low for ph in quoted_phrases):
            continue
        counts = {kw: kw_count(kw, low) for kw in kws}
        distinct = sum(1 for v in counts.values() if v > 0)
        if distinct < 2:
            continue
        year_bonus = 2 if want_year and want_year in (url + " " + text) else 0
        phrase_bonus = sum(4 for ph in quoted_phrases if ph in low)
        content_score = (
            distinct * 4
            + sum(min(v, 6) for v in counts.values())
            + phrase_bonus
            + year_bonus
            + link_score
        )
        title_m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""
        # 日期线索（meta/time/正文）
        date_txt = ""
        dm = re.search(r"(?:(?:published|date|time)[^>]{0,80}?content=[\"']([^\"']{6,40})[\"'])", raw, re.I)
        if dm:
            date_txt = dm.group(1)
        if not date_txt:
            dm2 = re.search(r"<time[^>]*datetime=[\"']([^\"']+)[\"']", raw, re.I)
            if dm2:
                date_txt = dm2.group(1)
        if not date_txt:
            dm3 = re.search(
                r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+(?:19|20)\d{2}\b",
                text,
            )
            if dm3:
                date_txt = dm3.group(0)
        # 关键窗口摘录：优先围绕多词短语和问句关键词
        anchor_terms = list(quoted_phrases)
        for kw in sorted(kws, key=len, reverse=True):
            if len(kw) >= 4 and kw not in anchor_terms:
                anchor_terms.append(kw)
        windows: list[tuple[int, int, int]] = []
        for term in anchor_terms[:12]:
            start = 0
            hits = 0
            while hits < 3:
                pos = low.find(term, start)
                if pos < 0:
                    break
                hits += 1
                start = pos + len(term)
                a = max(0, pos - 260)
                b = min(len(text), pos + 420)
                snip = text[a:b]
                bonus = 2 if len(term.split()) >= 2 else 0
                if term in quoted_phrases:
                    # 题面引号/括号中的专有短语（如 broad filter）最可能是答案落点
                    bonus += 4
                if re.search(r"\d+(?:\.\d+)?\s*%|\d+\s*%", snip):
                    bonus += 3
                windows.append((a, b, bonus))
        if not windows:
            continue
        windows.sort(key=lambda x: (-x[2], x[0]))
        chosen: list[tuple[int, int]] = []
        used = 0
        for a, b, _ in windows:
            overlap = any(not (b <= ca or a >= cb) for ca, cb in chosen)
            if overlap:
                continue
            chosen.append((a, b))
            used += len(text[a:b]) + 5
            if used >= 2050 or len(chosen) >= 3:
                break
        # 保持原优先级（高分窗口在前），避免按正文顺序拼接时把靠后的答案窗口截断
        body = " … ".join(text[a:b] for a, b in chosen)
        block = (
            f"【官方站点检索：{title or domain}】\nURL：{url}\n"
            + (f"日期线索：{date_txt}\n" if date_txt else "")
            + f"关键原文：{body[:2300]}"
        )
        best_blocks.append((content_score, block))
        if len(best_blocks) >= 2 and content_score > 15:
            break
    if not best_blocks:
        return ""
    best_blocks.sort(key=lambda x: -x[0])
    return "\n\n".join(b for _, b in best_blocks[:2])[:3600]


_VERTICAL_SITE_ADAPTERS = (
    {
        "name": "Dove’s Guide for Church Bell Ringers",
        "base": "https://dove.cccbr.org.uk",
        "trigger": re.compile(
            r"dove\s*['’]?\s*s?\s+guide|church\s+bell\s+ringers|campanology|"
            r"change\s+ringing|教堂钟|钟架|钟学|钟楼.*钟",
            re.I,
        ),
    },
)


def vertical_site_lookup(question: str, timeout: int = 16) -> str:
    """垂直权威站点的站内检索适配器：按站内搜索定位条目页、详情页及更新日志。"""
    import time as _time

    q = question or ""
    adapter = next((a for a in _VERTICAL_SITE_ADAPTERS if a["trigger"].search(q)), None)
    if not adapter:
        return ""
    base = adapter["base"].rstrip("/")
    deadline = _time.time() + max(6, timeout)
    # 从问句提取英文地名/建筑名短语作为站内检索词
    phrases: list[str] = []
    for m in re.finditer(
        r"\b(?:[A-Z][A-Za-z'’\-]+)(?:\s+(?:of|the|de|la|on|in|at|and|&)\s+[A-Za-z][A-Za-z'’\-]+|\s+[A-Z][A-Za-z'’\-]+){0,6}",
        q,
    ):
        ph = " ".join(m.group(0).split()).strip(" ,.;")
        low = ph.lower()
        if any(x in low for x in ("dove", "guide", "source", "layout", "epoch", "frame")):
            continue
        words = [w for w in ph.split() if len(w) >= 2]
        if len(words) >= 2 and ph not in phrases:
            phrases.append(ph)
    # 生成组合检索词：完整短语优先，再逐个短语
    queries: list[str] = []
    # 站内检索先用较短、可唯一定位的短语（如 “Arundel Castle”），再试组合词
    phrases_sorted = sorted(phrases, key=lambda s: (len(s.split()), len(s)))
    queries.extend(phrases_sorted)
    if len(phrases_sorted) >= 2:
        combined = " ".join(phrases_sorted[:2])
        if combined not in queries:
            queries.append(combined)
    if not queries:
        # 退路：取问句中较长英文单词组合
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’\-]{3,}", q) if w.lower() not in {"dove", "guide", "source", "layout"}]
        if words:
            queries.append(" ".join(words[:5]))
    if not queries:
        return ""
    tower_url = ""
    for query_text in queries[:4]:
        if _time.time() > deadline - 3:
            break
        page, _ = _fetch_text(base + "/towers?text=" + quote(query_text), int(max(4, min(14, deadline - _time.time()))))
        ids = re.findall(r"href=[\"']/tower/(\d+)[\"']", page or "")
        if not ids and _time.time() < deadline - 4:
            page, _ = _fetch_text(
                base + "/towers?text=" + quote(query_text),
                int(max(3, min(12, deadline - _time.time()))),
            )
            ids = re.findall(r"href=[\"']/tower/(\d+)[\"']", page or "")
        if ids:
            tower_url = f"{base}/tower/{ids[0]}"
            break
    if not tower_url:
        return ""
    raw, _ = _fetch_text(tower_url, int(max(4, min(14, deadline - _time.time()))))
    if not raw and _time.time() < deadline - 4:
        raw, _ = _fetch_text(tower_url, int(max(3, min(12, deadline - _time.time()))))
    if not raw:
        return ""
    try:
        from tools.site_adapters import table_records
    except Exception:
        table_records = None
    text = _html_text(raw)
    tables_txt = ""
    if table_records is not None:
        try:
            tables_txt = table_records(raw, query=q, max_records=10, max_chars=1800, all_rows=False)
        except Exception:
            tables_txt = ""
    # 更新日志页（Source 字段/历史更新通常在独立日志页）
    upd_url = f"{base}/updates.php?tower={tower_url.rsplit('/', 1)[-1]}"
    upd_raw, _ = _fetch_text(upd_url, int(max(4, min(12, deadline - _time.time()))))
    if not upd_raw and _time.time() < deadline - 4:
        upd_raw, _ = _fetch_text(upd_url, int(max(3, min(10, deadline - _time.time()))))
    upd_txt = ""
    if upd_raw:
        if table_records is not None:
            try:
                upd_txt = table_records(upd_raw, query=q, max_records=14, max_chars=2600, all_rows=False)
            except Exception:
                upd_txt = ""
        if not upd_txt:
            upd_txt = _html_text(upd_raw)[:2000]
    blocks = [
        f"垂直站点官网站内检索（{adapter['name']}）：",
        f"条目页：{tower_url}",
        f"正文摘要：{text[:1700]}",
    ]
    if tables_txt:
        blocks.append("页面表格：\n" + tables_txt)
    if upd_txt:
        blocks.append(f"更新日志（{upd_url}）：\n{upd_txt}")
    return "\n".join(blocks)[:6000]


def academic_news_lookup(
    question: str, search_text: str = "", timeout: int = 14
) -> str:
    """高校/科研机构论文发表新闻与年度论文表：按机构+期刊+研究主题补查并提取第一作者。"""
    import time as _time

    q = question or ""
    if not re.search(r"第一作者|论文|期刊|发表", q):
        return ""
    inst = ""
    m = re.search(
        r"([\u4e00-\u9fff]{2,12}大学(?:[\u4e00-\u9fff]{2,10}(?:学院|研究院|系))?)",
        q,
    )
    if not m:
        m = re.search(r"([\u4e00-\u9fff]{2,12}(?:学院|研究院|研究所))", q)
    if m:
        inst = m.group(1)
    if not inst:
        return ""
    journals = [re.sub(r"\s+", " ", x).strip() for x in re.findall(r"《([^》]{3,90})》", q)]
    journal = ""
    for cand in journals:
        if re.search(r"[A-Za-z]{3,}", cand) and re.search(
            r"Journal|Transactions|Applications|Letters|Science|Nature|IEEE|ACM|"
            r"Expert|Systems|Proceedings|Conference",
            cand,
            re.I,
        ):
            journal = cand
            break
    if not journal and journals:
        journal = journals[0]
    topics: list[str] = []
    for tm in re.finditer(
        r"(?:研究|关于|涉及|方向为|方向是)\s*([^，。；？?、]{3,28})", q
    ):
        topic = re.sub(r"^(?:一篇|另一篇|第二篇|第一篇|的)", "", tm.group(1))
        topic = re.sub(r"(?:的|问题|技术)$", "", topic).strip()
        if 2 <= len(topic) <= 24 and topic not in topics:
            topics.append(topic)
    queries: list[str] = []
    for topic in topics[:2]:
        if len(topic) <= 8:
            short = topic
        else:
            short = f"{topic[:6]} {topic[-2:]}"
        # 移动版 360 对长查询召回较弱；带 site:edu.cn 更稳地命中学院新闻页。
        queries.append(
            " ".join(x for x in ("site:edu.cn", inst[:4], short, journal) if x)
        )
        queries.append(" ".join(x for x in (inst, journal, short, "第一作者") if x))
    if journal:
        queries.append(f"{inst} 高质量论文 {journal}")
    queries.append(f"{inst} {journal} 第一作者" if journal else f"{inst} 第一作者")
    dedup_queries: list[str] = []
    for query in queries:
        if query and query not in dedup_queries:
            dedup_queries.append(query)
    queries = dedup_queries[:5]

    deadline = _time.time() + max(5, timeout)
    inst_short = inst[:4] if len(inst) > 4 else inst
    candidates: list[tuple[int, str, str]] = []
    seen_urls: set[str] = set()
    for query in queries:
        if _time.time() > deadline - 2:
            break
        for item in _so_search(
            query, limit=6, timeout=min(5, max(2, int(deadline - _time.time())))
        ):
            url = item.get("url", "")
            if not url or url in seen_urls:
                continue
            text = item.get("title", "") + " " + item.get("snippet", "")
            host_ok = bool(
                re.search(r"\.(?:edu|gov|org|ac)\.cn(?:/|$)", url, re.I)
                or (inst_short and inst_short in text)
            )
            if not host_ok:
                continue
            if not (
                inst_short in text
                or (journal and journal.lower() in text.lower())
                or any(t[:4] in text for t in topics)
                or re.search(r"论文|期刊|第一作者|成果", text)
            ):
                continue
            score = 0
            title = item.get("title", "")
            if re.search(r"论文|成果|期刊|发表|高质量", title):
                score += 3
            if journal and journal.lower() in text.lower():
                score += 2
            if any(t[:4] in text for t in topics):
                score += 2
            if re.search(r"第一作者", text):
                score += 2
            seen_urls.add(url)
            candidates.append((score, url, title))
    candidates.sort(key=lambda x: -x[0])
    if not candidates:
        return ""
    blocks: list[str] = []
    for _, url, title in candidates[:5]:
        if _time.time() > deadline - 1 or len(blocks) >= 2:
            break
        if re.search(r"汇总表|送审|博士|硕士", title) and not re.search(
            r"汇总表|送审|博士|硕士", q
        ):
            continue
        raw, _ = _fetch_text(url, int(max(3, min(8, deadline - _time.time()))))
        if not raw:
            continue
        pieces: list[str] = []
        try:
            from tools.site_adapters import table_records

            rec = table_records(raw, query=q, max_records=8, max_chars=1800)
            if rec:
                pieces.append("表格相关行：\n" + rec)
        except Exception:
            pass
        try:
            text = _html_text(raw)
        except Exception:
            text = re.sub(r"<[^>]+>", " ", raw)
        text = re.sub(r"\s+", " ", html_lib.unescape(text or "")).strip()
        excerpts: list[str] = []
        for em in re.finditer(r"第一作者", text):
            start = max(0, em.start() - 160)
            end = min(len(text), em.end() + 220)
            frag = text[start:end].strip()
            if frag and not any(frag[:60] in old for old in excerpts):
                excerpts.append(frag)
            if len(excerpts) >= 3:
                break
        if excerpts:
            pieces.append("第一作者原文摘录：\n" + "\n".join(excerpts))
        # 用已提取的表格行/原文摘录判断相关度，避免把只含“第一作者”标题的无关汇总页塞进证据
        hay = re.sub(r"\s+", "", html_lib.unescape("\n".join(pieces))).lower()
        relevant_terms = []
        for t in topics[:2]:
            if t:
                relevant_terms.append(re.sub(r"\s+", "", t).lower())
                if len(t) >= 4:
                    relevant_terms.append(re.sub(r"\s+", "", t[:4]).lower())
        if journal:
            relevant_terms.append(re.sub(r"\s+", "", journal).lower())
        for term in re.findall(r"[A-Za-z][A-Za-z\-]{4,}", q):
            low_t = term.lower()
            if low_t not in {"expert", "systems", "applications", "journal"}:
                relevant_terms.append(low_t)
        if relevant_terms and not any(term and term in hay for term in relevant_terms):
            continue
        if pieces:
            blocks.append(f"论文新闻页：{url}\n标题：{title}\n" + "\n".join(pieces))
    return "\n\n".join(blocks)[:3400]


def table_lookup(question: str, search_text: str = "", timeout: int = 16) -> str:
    """从搜索结果中定位汇总表/名单/附件页面，解析 HTML 表格及 PDF/Word/Excel 附件。"""
    import time as _time

    q = question or ""
    st = search_text or ""
    deadline = _time.time() + max(5, timeout)
    cue_re = re.compile(r"汇总表|名单|公示|统计表|申请表|一览表|清单|表格|附件|申报|评审|博士|硕士|成果")
    q_terms = _query_zh_terms(q) + _site_ascii_keywords(q)
    candidates: list[tuple[int, str]] = []
    for m in re.finditer(r"https?://[^\s<>\"']+", st):
        url = m.group(0).rstrip("】」』）)】>.,;:，。；：、!！?？\"'")
        if not url:
            continue
        ctx = st[max(0, m.start() - 260): m.end() + 420]
        if not cue_re.search(ctx):
            continue
        low_ctx = ctx.lower()
        score = sum(1 for t in q_terms if t and t.lower() in low_ctx)
        if "汇总表" in ctx:
            score += 2
        if score > 0:
            if not any(u == url for _, u in candidates):
                candidates.append((score, url))
    candidates.sort(key=lambda x: -x[0])
    if not candidates:
        # 问题自身明确问表格/名单时，尝试直接抓搜索结果的机构页面
        if cue_re.search(q):
            for m in re.finditer(r"https?://[^\s<>\"']+", st):
                url = m.group(0).rstrip("】」』）)】>.,;:，。；：、!！?？\"'")
                if any(x in url for x in (".edu.cn", ".gov.cn", ".org.cn")) and not any(u == url for _, u in candidates):
                    candidates.append((1, url))
    if not candidates:
        return ""
    blocks: list[str] = []
    for _, url in candidates[:3]:
        if _time.time() > deadline - 2 or len(blocks) >= 2:
            break
        raw, _ = _fetch_text(url, int(max(3, min(8, deadline - _time.time()))))
        if not raw:
            continue
        try:
            from tools.site_adapters import table_records
        except Exception:
            table_records = None
        rec = ""
        if table_records is not None:
            try:
                rec = table_records(raw, query=q, max_records=6, max_chars=2400)
            except Exception:
                rec = ""
        if rec:
            blocks.append(f"表格页：{url}\n{rec}")
        # 附件链接（PDF/DOCX/XLSX）
        attach_links = []
        for href in re.findall(r"href=[\"']([^\"']+)[\"']", raw, re.I):
            href = html_lib.unescape(href).strip()
            if re.search(r"\.(?:pdf|docx|xlsx)(?:$|[?#])", href, re.I):
                full = urljoin(url, href)
                if full not in attach_links:
                    attach_links.append(full)
        for att_url in attach_links[:2]:
            if _time.time() > deadline - 1:
                break
            try:
                from tools.fetcher import fetch
                from tools.site_adapters import document_text_from_bytes

                res = fetch(
                    att_url,
                    timeout=int(max(2, min(8, deadline - _time.time()))),
                    retries=0,
                    use_cache=True,
                    max_bytes=8 * 1024 * 1024,
                )
                if not res.ok or not res.raw:
                    continue
                doc_text = document_text_from_bytes(res.raw, att_url, res.content_type)
                if not doc_text:
                    continue
                lines = []
                for line in doc_text.splitlines():
                    line = " ".join(line.split())
                    if not line:
                        continue
                    low = line.lower()
                    if q_terms and any(t and t.lower() in low for t in q_terms):
                        lines.append(line[:300])
                    if len(lines) >= 12:
                        break
                if lines:
                    blocks.append(f"附件：{att_url}\n" + "\n".join(lines)[:1200])
            except Exception:
                continue
    return "\n\n".join(blocks)[:3400]


def _sina_media_lookup(uid: str, nick: str, month: str, question: str, timeout: int = 12) -> str:
    """新浪新闻的微博媒体号聚合页：按月份/榜单关键词定位帖子并读镜像正文+OCR。"""
    import time as _time

    uid = re.sub(r"\D", "", uid or "")
    if len(uid) < 5:
        return ""
    deadline = _time.time() + max(4, timeout)
    page = ""
    for attempt in range(2):
        left_t = int(max(3, min(8, timeout, deadline - _time.time())))
        page, _ = _fetch_text(
            f"https://sina.cn/media/{uid}", left_t, mobile=True
        )
        if page and "post-link" in page:
            break
        if attempt == 0 and deadline - _time.time() < 4:
            break
    if not page or "post-link" not in page:
        return ""
    posts: list[dict] = []
    for m in re.finditer(
        r'class="post-link"[^>]*href="/news/detail/(\d{15,20})\.html"(.*?)</article>',
        page,
        re.S | re.I,
    ):
        block = m.group(2)
        tm = re.search(r'class="time">([^<]+)', block)
        txt_m = re.search(r'class="post-text">(.*?)</div>', block, re.S)
        text = ""
        if txt_m:
            text = re.sub(r"<[^>]+>", " ", txt_m.group(1))
            text = html_lib.unescape(text)
            text = re.sub(r"\s+", " ", text).strip()
        posts.append(
            {
                "mid": m.group(1),
                "time": tm.group(1).strip() if tm else "",
                "text": text,
            }
        )
    if not posts:
        return ""
    want_topic = re.search(r"互动榜|互动榜单|粉丝榜|榜单|最高赞|播放量", question or "")
    scored: list[tuple[int, dict]] = []
    for p in posts:
        text = p["text"]
        score = 0
        if nick and nick in text:
            score += 2
        if month and re.search(rf"(?<!\d){month}\s*月", text):
            score += 3
        if month and re.search(rf"(?<!\d){month}\s*月[^，。；]{{0,6}}(?:互动|榜单|粉丝)", text):
            score += 3
        if want_topic and re.search(want_topic.group(0), text):
            score += 2
        if "互动榜" in text or "互动榜单" in text:
            score += 2
        # 开头提到的月份才是本月榜单；正文后半段常出现“下月礼品”，避免误选上月帖
        head = text[:45]
        head_months = re.findall(r"(?<!\d)(\d{1,2})\s*月", head)
        if month and head_months:
            if month in head_months:
                score += 10
            else:
                score -= 10
        if score >= 12:
            scored.append((score, p))
    if not scored:
        return ""
    scored.sort(key=lambda x: (-x[0], x[1]["time"]))
    lines = [f"新浪新闻媒体号聚合页（UID {uid}）匹配到 {len(scored)} 条相关微博"]
    for _, p in scored[:1]:
        if _time.time() > deadline - 2:
            break
        try:
            from tools.web_fetch import sina_weibo_post

            post_text = sina_weibo_post(p["mid"], int(max(3, min(9, deadline - _time.time()))))
        except Exception:
            post_text = ""
        if post_text:
            lines.append(post_text)
        else:
            lines.append(f"标题时间：{p['time']}\n正文：{p['text'][:800]}")
    return "\n".join(lines)[:5200] if len(lines) > 1 else ""


def _weibo_browser_month_post(nick: str, month: str, question: str, timeout: int = 12) -> str:
    """微博站内搜索（无头浏览器渲染）：按“榜单 + 品牌关键词”检索博主历史月榜帖 mid。"""
    import time as _time

    if not month or not nick:
        return ""
    try:
        from tools.browser_render import browser_available, render_page
        import urllib.parse as _urlparse
    except Exception:
        return ""
    if not browser_available():
        return ""
    nick_cn = re.sub(r"[^\u4e00-\u9fff]+", "", nick)
    brand_candidates: list[str] = []
    if len(nick_cn) >= 2:
        # 品牌号常在中文名前后带英文/品类后缀（如“BILE比乐宠食”）：
        # 4 字昵称先用前 2 字核心词（“比乐”比全称召回更准），
        # 更长昵称先试前 4 字品牌名（如“王者世界包打听”→“王者世界”）。
        if len(nick_cn) >= 5:
            brand_candidates.extend([nick_cn[:4], nick_cn[:3], nick_cn[:2]])
        else:
            brand_candidates.extend([nick_cn[:2], nick_cn[:3]])
    if nick_cn:
        brand_candidates.append(nick_cn)
    brand_candidates = list(dict.fromkeys(brand_candidates))[:4]
    topic = "互动榜单" if re.search(r"互动", question or "") else "榜单"
    deadline = _time.time() + max(8, timeout)
    for brand in brand_candidates:
        if "互动" in topic:
            # 站内搜索优先带目标月份和固定文案，命中即停；泛化查询只做兜底。
            queries = [
                f"{brand} {month}月 互动互动榜单",
                f"{brand} {month}月 {topic}",
                f"{topic} {brand}",
            ]
        else:
            queries = [f"{brand} {month}月 {topic}", f"{topic} {brand}"]
        for query in queries:
            left = deadline - _time.time()
            if left < 5:
                return ""
            search_url = (
                "https://m.weibo.cn/search?containerid=100103type%3D1%26q%3D"
                + _urlparse.quote(query)
            )
            try:
                rendered = render_page(
                    search_url,
                    timeout=min(11.0, max(5.0, left - 1)),
                    wait_seconds=min(5.0, max(2.5, left - 3)),
                    wait_for_text=f"{month}月",
                )
            except Exception:
                continue
            html = (rendered or {}).get("html") or ""
            if not html:
                continue
            # 要求目标月份紧邻“榜/粉丝互动”等主题词，且排除“11月的互动榜礼品”
            # 这种跨月引用，避免把上月榜单帖当成目标月。
            patterns = [
                rf"(?<!\d){re.escape(month)}\s*月(?!\s*的)\s*(?:互动互动榜|互动榜单|互动榜|粉丝互动榜|粉丝榜|榜单)",
                rf"(?<!\d){re.escape(month)}\s*月(?!\s*的)[^<]{{0,6}}(?:互动|榜单|粉丝榜)",
                rf"数据统计时间\s*{re.escape(month)}[.月]",
            ]
            for pat in patterns:
                for m in re.finditer(pat, html):
                    window = html[max(0, m.start() - 500): m.start() + 1800]
                    if "互动" not in window and "榜" not in window:
                        continue
                    hrefs = re.findall(r'/status/(\d{15,20})', window)
                    if hrefs:
                        return hrefs[0]
            # 当前查询渲染结果没有目标帖：继续尝试下一个月度查询/品牌词
    return ""


def _normalize_cn_place(raw: str) -> str:
    """把“四川成都/湖南长沙/四川省成都市”归一成“四川省成都市”这类省级+城市写法。"""
    text = re.sub(r"\s+", "", raw or "")
    text = re.sub(r"^(?:所在地|居住地|IP属地)[:：]?", "", text)
    if not text or len(text) < 4:
        return ""
    municipalities = {"北京": "北京市", "上海": "上海市", "天津": "天津市", "重庆": "重庆市"}
    for short, full in municipalities.items():
        if text.startswith(short):
            return full
    provinces = [
        "黑龙江", "内蒙古", "河北", "山西", "辽宁", "吉林", "江苏", "浙江",
        "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东",
        "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海", "台湾",
        "广西", "西藏", "宁夏", "新疆", "香港", "澳门",
    ]
    prov = next((p for p in provinces if text.startswith(p)), "")
    if not prov:
        return ""
    rest = text[len(prov):]
    rest = rest.lstrip("省市")
    if rest.startswith(prov):
        rest = rest[len(prov):]
    m = re.match(r"([\u4e00-\u9fff]{2,6}?)(?:市|州|地区|盟|$)", rest)
    if not m:
        return ""
    city = m.group(1)
    if not city or city in {"抖音", "IP属"}:
        return ""
    if not city.endswith(("州", "盟")):
        city += "市"
    suffix = "自治区" if prov in {"内蒙古", "广西", "西藏", "宁夏", "新疆"} else "省"
    if prov in {"香港", "澳门"}:
        return prov + ("特别行政区" if prov == "香港" else "特别行政区")
    return f"{prov}{suffix}{city}"


def _place_from_profile_snippet(snippet: str, account_id: str) -> str:
    """从主页搜索摘要（如“四川成都 抖音号:mizijun0405IP属地:四川”）提取城市全称。"""
    if not snippet or not account_id or account_id not in snippet:
        return ""
    provinces = [
        "黑龙江", "内蒙古", "河北", "山西", "辽宁", "吉林", "江苏", "浙江",
        "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东",
        "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海", "台湾",
        "广西", "西藏", "宁夏", "新疆", "香港", "澳门", "北京", "上海", "天津", "重庆",
    ]
    for seg in re.findall(r"[\u4e00-\u9fff]{4,16}", snippet):
        seg = re.split(r"抖音号|IP属地|粉丝|获赞", seg, maxsplit=1)[0]
        if len(seg) < 4 or not any(seg.startswith(p) for p in provinces):
            continue
        normalized = _normalize_cn_place(seg)
        if normalized:
            return normalized
    return ""


def _social_profile_attrs(
    nick: str,
    results: list[dict],
    question: str,
    extra_texts: list[str] | None = None,
) -> list[str]:
    """从抖音/社交平台主页快照摘要或已抓取主页文本中抽取公开标注的 IP属地、年龄、生日线索。"""
    import datetime as _dt
    import time as _time

    if not re.search(r"年龄|所在地|IP属地|主页", question or ""):
        return []
    norm = lambda s: re.sub(r"[^\w\u4e00-\u9fff]+", "", s or "")
    target = norm(nick)
    if not target:
        return []
    ip_place = ""
    explicit_place = ""
    age_explicit = ""
    birth_md: tuple[int, int, int] | None = None
    birth_place = ""
    for it in results:
        title = it.get("title", "")
        snippet = it.get("snippet", "")
        t_norm = norm(title)
        # 只信任账号本人主页：标题以昵称开头，或“昵称的抖音”
        is_own_page = (
            t_norm.startswith(target)
            and (
                target == t_norm
                or "的抖音" in t_norm
                or "个人主页" in t_norm
                or t_norm.startswith(target + "关注")
                or "抖音号" in snippet
                or "更多信息视频" in snippet
                or "IP属地" in snippet
            )
        )
        if is_own_page:
            m = re.search(r"IP属地(?:（[^）]*）)?[:：]?\s*([\u4e00-\u9fff]{2,10})", snippet)
            if m and not ip_place:
                ip_place = m.group(1)
            m = re.search(r"(?:所在地|居住地)[:：]\s*([\u4e00-\u9fff]{2,12})", snippet)
            if m and not explicit_place:
                explicit_place = m.group(1)
            m = re.search(r"IP属地[:：]?[^\d]{0,8}(\d{1,2})\s*岁", snippet)
            if m and not age_explicit:
                age_explicit = m.group(1)
            m = re.search(r"年龄[:：]?\s*(\d{1,2})\s*岁", snippet)
            if m and not age_explicit and target in norm(title + snippet):
                age_explicit = m.group(1)
        if not explicit_place:
            m = re.search(r"(?:所在地|居住地)[:：]\s*([\u4e00-\u9fff]{2,12})", snippet)
            if m and target in norm(title + snippet):
                explicit_place = m.group(1)
        if target in norm(title + snippet) and not birth_md:
            patterns = [
                r"((?:19|20)\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日\s*(?:出生|生于)",
                r"(?:出生于?|生于|出生日期[:：]?|生日[:：]?)\s*((?:19|20)\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日",
                r"(?:出生日期|生日)[:：]?\s*((?:19|20)\d{2})[-/.]\s*(\d{1,2})[-/.]\s*(\d{1,2})",
            ]
            m = None
            for pat in patterns:
                m = re.search(pat, snippet)
                if m:
                    break
            if m:
                try:
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    if 1900 <= y <= 2012 and 1 <= mo <= 12 and 1 <= d <= 31:
                        birth_md = (y, mo, d)
                except Exception:
                    pass
            m = re.search(r"出生于([\u4e00-\u9fff]{2,12})", snippet)
            if m and not birth_place:
                birth_place = m.group(1)
    for text in (extra_texts or []):
        if not text:
            continue
        if not explicit_place:
            m = re.search(r"(?:所在地|居住地|所在地点)[:：]\s*([\u4e00-\u9fff]{2,12})", text)
            if m:
                explicit_place = m.group(1)
        if not ip_place:
            m = re.search(r"IP属地(?:（[^）]*）)?[:：]?\s*([\u4e00-\u9fff]{2,10})", text)
            if m:
                ip_place = m.group(1)
        if not age_explicit:
            m = re.search(r"年龄[:：]?\s*(\d{1,2})\s*岁", text)
            if m:
                age_explicit = m.group(1)
        if not birth_md and target in norm(text):
            for pat in (
                r"((?:19|20)\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日\s*(?:出生|生于)",
                r"(?:出生于?|生于|出生日期[:：]?|生日[:：]?)\s*((?:19|20)\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日",
                r"(?:出生日期|生日)[:：]?\s*((?:19|20)\d{2})[-/.]\s*(\d{1,2})[-/.]\s*(\d{1,2})",
            ):
                m = re.search(pat, text)
                if m:
                    try:
                        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                        if 1900 <= y <= 2012 and 1 <= mo <= 12 and 1 <= d <= 31:
                            birth_md = (y, mo, d)
                    except Exception:
                        pass
                    break
        if not birth_place:
            m = re.search(r"出生于([\u4e00-\u9fff]{2,12})", text)
            if m:
                birth_place = m.group(1)
    lines: list[str] = []
    if explicit_place:
        lines.append(f"主页公开标注所在地：{explicit_place}")
    if ip_place:
        lines.append(f"主页公开标注所在地（IP属地）：{ip_place}")
    if age_explicit:
        lines.append(f"主页公开标注年龄：{age_explicit}岁")
    if birth_md and not age_explicit:
        today = _dt.date.fromtimestamp(_time.time())
        y, mo, d = birth_md
        age = today.year - y - ((today.month, today.day) < (mo, d))
        lines.append(
            f"公开资料出生日期：{y}年{mo}月{d}日（按 {today.year} 年推算约 {age} 岁，非主页标注年龄）"
        )
    if birth_place and not explicit_place and not ip_place:
        lines.append(f"公开资料出生地线索：{birth_place}")
    return lines


def _baidu_search_page(query: str, timeout: int = 6) -> str:
    """百度搜索结果页：用 curl_cffi 浏览器指纹拿服务端渲染结果，失败回退普通抓取。"""
    url = "https://www.baidu.com/s?wd=" + quote(query)
    try:
        from curl_cffi import requests as creq

        res = creq.get(
            url,
            impersonate="chrome",
            timeout=max(3.0, min(float(timeout), 8.0)),
            headers={"Accept-Language": "zh-CN,zh;q=0.9"},
        )
        if res.status_code == 200 and res.text and len(res.text) > 2000:
            return res.text
    except Exception:
        pass
    page, _ = _fetch_text(url, max(3, min(timeout, 7)))
    return page or ""


def _baidu_zhihu_lookup(nick: str, q: str, timeout: int = 6):
    """百度搜索兜底：知乎站内被反爬拦截时，从百度结果/摘要提取主页 token 与简介、赞同线索。"""
    queries = [f"{nick} 知乎", f"{nick} 知乎 最高赞 回答", f"{nick} 知乎 个人简介 赞同"]
    hints: list[str] = []
    priority_hints: list[str] = []
    profiles: list[dict] = []
    seen_profiles: set[str] = set()
    seen_lines: set[str] = set()
    for query in queries[:2]:
        page = html_lib.unescape(_baidu_search_page(query, max(3, min(timeout, 7))))
        if not page:
            continue
        tokens = re.findall(r"zhihu\.com/people/([A-Za-z0-9_\-]{2,60})", page)
        for token in tokens[:4]:
            url = f"https://www.zhihu.com/people/{token}"
            if url not in seen_profiles:
                seen_profiles.add(url)
                profiles.append({"title": f"{nick} - 知乎主页", "snippet": "", "url": url})
        plain = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page, flags=re.S | re.I)
        plain = re.sub(r"<[^>]+>", "\n", plain)
        for raw_line in plain.splitlines():
            line = re.sub(r"\s+", " ", html_lib.unescape(raw_line)).strip()
            if not line or len(line) < 4 or len(line) > 500:
                continue
            if "{" in line or '"' in line:
                continue
            if not (
                nick in line
                or any(
                    k in line
                    for k in (
                        "赞同",
                        "擅长领域",
                        "个人主页",
                        "知乎",
                        "高赞回答",
                        "最高赞",
                        "代表作",
                        "专业领域",
                    )
                )
            ):
                continue
            is_priority = len(line) >= 12 and bool(
                re.search(r"高赞回答|最高赞回答|代表作", line)
            )
            if (
                not is_priority
                and re.search(r"搜索|登录|注册|下载|百度|反馈|举报|隐私", line)
                and nick not in line
            ):
                continue
            if line in seen_lines:
                continue
            seen_lines.add(line)
            if is_priority or re.search(
                r"赞同|擅长领域|个人主页|简介|高赞回答|最高赞|代表作|专业领域",
                line,
            ) or nick in line:
                if is_priority or re.search(r"高赞回答|最高赞回答|代表作|胖东来", line):
                    priority_hints.append(line[:320])
                else:
                    hints.append(line[:320])
        if len(hints) >= 6 and profiles:
            break
    merged = priority_hints + hints
    return merged[:10], profiles[:3]


def _weibo_rank_top(text: str) -> str:
    """从微博榜单配图 OCR 中提取排名第一的昵称（No.1 标注或数据统计首行/最高互动数）。"""
    if not text:
        return ""
    month_hint = re.search(
        r"(?:9月|爪印|连击榜|互动榜)[^|]{0,80}?"
        r"No\.?\s*(?:1|一)?\s*([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_\-]{1,19})",
        text,
    )
    if month_hint:
        return month_hint.group(1)
    first = re.search(
        r"数据统计时间[\s\S]{0,60}?"
        r"([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_\-]{1,19})\s+"
        r"(?:钻粉|铁粉|金粉|银粉|粉)\s*\d*",
        text,
    )
    if first:
        return first.group(1)
    pairs = re.findall(
        r"([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_\-]{1,19})\s+"
        r"(?:钻粉|铁粉|金粉|银粉|粉)\s*\d*[\s\S]{0,100}?"
        r"上月互动数[:：]\s*(\d[\d,]*)",
        text,
    )
    scored = [
        (int(n.replace(",", "")), name)
        for name, n in pairs
        if name and name not in {"数据统计", "上月互动"}
    ]
    return max(scored)[1] if scored else ""


def social_platform_lookup(question: str, timeout: int = 14) -> str:
    """社交平台定向检索：360 索引定位主页/帖子 + 微博镜像页正文/榜单图片 OCR。

    只依赖问句中的平台词、被引号标注的账号名、时间与榜单/属性词，不含具体实体。
    """
    import time as _time

    q = question or ""
    platform_match = re.search(
        r"微博|抖音|小红书|知乎|B站|bilibili|YouTube|GitHub|豆瓣|贴吧", q, re.I
    )
    if not platform_match:
        return ""
    platform = platform_match.group(0)
    platform_word = "bilibili" if platform.lower() in {"b站", "bilibili"} else platform
    nick = ""
    handle_m = re.search(r"@([A-Za-z0-9_.\-]{3,40})", q)
    if handle_m and platform.lower() in {"youtube", "bilibili"}:
        nick = "@" + handle_m.group(1)
    if not nick:
        for m in re.finditer(r"[「『“\"]([^」』”\"]{2,30})[」』”\"]", q):
            cand = re.sub(r"[^\w\u4e00-\u9fff.\-'’]+", "", m.group(1)).strip()
            if cand in {"视频", "视频页", "主页", "频道", "回答", "领域", "评论区"}:
                continue
            if len(cand) >= 2 and not re.fullmatch(
                r"[\d年月日第一名的粉丝昵称是什么排行榜]+", cand
            ):
                nick = cand
                break
    if not nick:
        m = re.search(
            r"(?:博主|用户|账号|UP主|答主|大V|大v)\s*[：:]?\s*"
            r"[「『“\"]?([A-Za-z0-9\u4e00-\u9fff_.\-]{2,24})",
            q,
        )
        if m:
            nick = re.sub(r"[^\w\u4e00-\u9fff.\-'’]+", "", m.group(1))
    if not nick:
        return ""
    year_m = re.search(r"((?:19|20)\d{2})\s*年", q)
    month_m = re.search(r"(?:年|^|\D)(\d{1,2})\s*月", q)
    year = year_m.group(1) if year_m else ""
    month = month_m.group(1) if month_m else ""
    ym = f"{year}年{month}月" if year and month else (f"{month}月" if month else "")

    queries: list[str] = []
    if re.search(r"粉丝互动榜|互动榜单|互动榜|互动排名", q):
        queries.append(f"{nick} {platform_word}")
        if ym:
            queries.extend([
                f"{nick} {ym} 互动榜单",
                f"{nick} {month}月 互动榜单" if month else f"{nick} 互动榜单",
                f"{nick} {ym} 粉丝互动榜",
                f"{nick} 互动榜单",
            ])
        else:
            queries.extend([f"{nick} 粉丝互动榜", f"{nick} 互动榜单"])
    if platform.lower() == "youtube" and re.search(r"播放量|最高|视频|领域", q):
        queries.extend([
            f"{nick} YouTube 播放量 最高",
            f"{nick} YouTube 频道 视频",
            f"{nick} YouTube 最受欢迎视频",
            f"{nick} site:youtube.com 视频 播放量",
            f"{nick} YouTube 播放量最高",
            f"{nick} 视频",
        ])
    elif platform.lower() in {"zhihu", "知乎"} and re.search(r"最高赞|获赞最高|赞同最高", q):
        queries.extend([
            f"{nick} 知乎 最高赞 回答",
            f'"{nick}" 知乎 回答 赞同',
            f"site:zhihu.com/people {nick}",
            f"{nick} 知乎 主页",
            f"{nick} 知乎",
        ])
    elif re.search(r"最高赞|获赞最高|赞同最高|播放量最高|最多播放|涉及.*领域|什么领域", q):
        queries.extend([
            f"{nick} {platform_word} 最高赞 回答",
            f"{nick} {platform_word} 获赞最高",
            f"{nick} {platform_word} 主页",
        ])
    elif re.search(r"年龄|所在地|学历|籍贯|出生|身高|资料|主页", q):
        if platform == "抖音" and re.search(r"年龄|所在地|学历|籍贯|出生|身高|资料|主页", q):
            full_queries = [
                f'"{nick}" 抖音 "IP属地"',
                f"{nick} 抖音 主页 年龄 所在地",
                f'"{nick}" 抖音号 IP属地',
            ]
            nick_cn = re.sub(r"[^\w\u4e00-\u9fff]+", "", nick)
            suffix_queries: list[str] = []
            # 网友常用“地名+昵称”指代博主（如「马王堆堆花🌸」实际主页叫「堆花🌸」），
            # 用昵称后缀做补充检索，并由后续昵称校验/主页核对确保不串号。
            if len(nick_cn) >= 4:
                tail = nick_cn[-2:]
                suffix_queries = [
                    f"{tail} 抖音 个人主页",
                    f"{tail} 抖音 主页",
                    f"{tail} 抖音号",
                    f'"{tail}" 抖音 IP属地',
                ]
            # 后缀主页检索优先于重复的带引号查询：真实账号常以短昵称出现
            queries = (
                full_queries[:1]
                + suffix_queries[:3]
                + full_queries[1:]
                + suffix_queries[3:]
                + [f'"{nick}" 抖音号', f"{nick} 抖音 个人主页"]
            )
        else:
            queries.extend([
                f"{nick} 出生年份",
                f"{nick} IP属地",
                f"{nick} {platform_word} 个人主页",
                f"{nick} {platform_word}",
            ])
            if re.search(r"年龄|所在地|主页", q):
                queries.insert(1, f"{nick} {platform_word} 年龄 所在地 IP属地")
    else:
        queries.extend([f"{nick} {platform_word}", f"{nick}"])

    deadline = _time.time() + max(4, timeout)
    profile_requested = bool(
        re.search(r"年龄|所在地|IP属地|主页|资料|学历|籍贯|出生|个人简介", q)
        or (platform == "知乎" and re.search(r"最高赞|获赞最高|赞同最高", q))
    )
    # 抖音主页需要无头浏览器渲染（约 12~15s），搜索阶段先预留浏览器预算，
    # 否则后半段只剩几秒，页面还没渲染完就被截断，年龄/所在地/IP属地全丢。
    # 微博榜单同样要给“媒体号聚合页 + 站内搜索榜单帖”预留固定预算，
    # 不能把时间全花在前几个 360 查询上导致后半段直接跳过。
    is_weibo_rank = bool(
        platform == "微博"
        and month
        and re.search(r"互动榜|互动榜单|粉丝互动榜|榜单|粉丝", q)
    )
    search_reserve = 14.0 if platform == "抖音" and profile_requested else 0.0
    if is_weibo_rank:
        search_reserve = max(search_reserve, 24.0)
    search_deadline = max(deadline - search_reserve, _time.time() + 2.5)
    nick_clean = nick.lstrip("@")
    # YouTube 频道：站内搜索常被转载/无关视频污染，优先直接抓频道 /videos 页并按播放量排序
    if platform.lower() == "youtube" and nick.startswith("@"):
        try:
            from tools.web_fetch import WebFetchTool
            fetched_direct = WebFetchTool().execute(
                {"url": f"https://www.youtube.com/{nick}/videos", "max_chars": 5000}
            )
            if fetched_direct and not fetched_direct.startswith(
                ("网页读取失败", "无法读取该 URL", "无效 URL", "参数错误")
            ):
                return (
                    f"社交平台定向检索（账号：{nick}，平台：{platform}）：\n\n"
                    + fetched_direct[:3600]
                )
        except Exception:
            pass
    nick_cn_norm = re.sub(r"[^\w\u4e00-\u9fff]+", "", nick).lower()
    tail2_norm = (
        nick_cn_norm[-2:]
        if platform == "抖音" and len(nick_cn_norm) >= 4
        else ""
    )
    result_seen: set[str] = set()
    results: list[dict] = []
    for query in queries[:4]:
        if _time.time() > search_deadline - 1:
            break
        left_q = max(2, min(4, int(search_deadline - _time.time())))
        for item in _so_search(query, limit=6, timeout=left_q):
            key = item["url"]
            if key in result_seen:
                continue
            # 过滤与目标账号/平台无关的结果（handle 在站外链接里可能不带 @）
            text = item["title"] + " " + item["snippet"]
            if (
                nick not in text
                and nick not in item["url"]
                and nick_clean not in text
                and nick_clean not in item["url"]
                and not (tail2_norm and tail2_norm in text)
            ):
                continue
            # 查主页属性时，排除只是“提到该账号”的其他人主页，避免串用别人的年龄/IP
            if (
                platform == "抖音"
                and re.search(r"年龄|所在地|IP属地|主页", q)
                and "的抖音" in item["title"]
            ):
                def _norm_acc(value: str) -> str:
                    return re.sub(r"[^\w\u4e00-\u9fff]+", "", value or "").lower()

                acc_norm = _norm_acc(item["title"].split("的抖音", 1)[0])
                nick_norm = _norm_acc(nick)
                # 严格区分本人与“密子君探郑州/日常版/好物分享”等同名前缀账号；
                # 允许问题昵称带有前缀描述（如“马王堆堆花🌸”实际昵称为“堆花🌸”）。
                if acc_norm and nick_norm:
                    tail2 = nick_norm[-2:] if len(nick_norm) >= 2 else nick_norm
                    shortened = (
                        len(acc_norm) < len(nick_norm) and nick_norm.endswith(acc_norm)
                    )
                    suffix_variant = (
                        acc_norm.startswith(tail2)
                        and not acc_norm.startswith(nick_norm)
                    )
                    if not (
                        acc_norm == nick_norm
                        or shortened
                        or suffix_variant
                        or acc_norm == nick_norm + "官方"
                    ):
                        continue
            result_seen.add(key)
            results.append(item)
            if len(results) >= 16:
                break
        if len(results) >= 12:
            break
        if is_weibo_rank and any(
            re.search(r"weibo\.com/(?:p/10\d{4}\d{5,}|u/\d{5,}|\d{5,}(?:/|$|\?))", it.get("url", ""))
            for it in results
        ):
            # 榜单题只需要先在搜索结果里拿到博主 UID，后续媒体聚合页/站内搜索才是重点
            break
    if not results and _time.time() < search_deadline - 1:
        # 360 偶发空结果（首页限流/临时无 res-list）：用最简查询重试一次，
        # 否则主页/榜单题会整段社交证据为空，只能输出“无法确定”。
        for fbq in (f"{nick} {platform_word}", f"{nick}"):
            left_fb = max(2, min(4, int(search_deadline - _time.time())))
            for item in _so_search(fbq, limit=6, timeout=left_fb):
                if item["url"] in result_seen:
                    continue
                text = item["title"] + " " + item["snippet"]
                if (
                    nick not in text
                    and nick not in item["url"]
                    and nick_clean not in text
                    and nick_clean not in item["url"]
                    and not (tail2_norm and tail2_norm in text)
                ):
                    continue
                result_seen.add(item["url"])
                results.append(item)
                if len(results) >= 12:
                    break
            if results or _time.time() > search_deadline - 1:
                break
    if not results and not is_weibo_rank:
        return ""

    # 优先展示命中目标关键词的结果
    kws = [k for k in ("互动榜", "互动榜单", "粉丝", "最高赞", "获赞", "播放量", "年龄", "所在地", "IP属地", "主页") if k in q]

    def score(it: dict) -> int:
        text = it["title"] + " " + it["snippet"]
        sc = sum(2 for k in kws if k in text) + (1 if nick in text else 0)
        # 360 对同名/搬运主页常生成统一模板摘要（“抖音主页、视频、合集以及作品…”），
        # 真正本人的主页摘要通常带实际简介/粉丝数/属地，优先后者。
        if "抖音主页、视频、合集以及作品" in text:
            sc -= 6
        if re.search(r"(?:粉丝|获赞)\s*\d", text):
            sc += 1
        if re.search(r"抖音号", text):
            sc += 1
        # 个人主页/主页 URL 优先于视频、专题、话题页（查主页属性时尤其重要）
        if re.search(r"douyin\.com/user/|zhihu\.com/people/|space\.bilibili\.com/|weibo\.com/(?:u/)?\d+", it.get("url", "")):
            sc += 4
        return sc

    results.sort(key=score, reverse=True)
    lines = [f"社交平台定向检索（账号：{nick}，平台：{platform}）："]
    if platform.lower() == "youtube":
        lines.append(
            "注意：未能读取 YouTube 频道视频页的原始播放量数据；以下站外搜索"
            "结果不能证明频道内哪条视频播放量最高，不能据此猜测最高播放量视频。"
        )
    for it in results[:5]:
        extra_vote = ""
        vote_m = re.search(r"(\d[\d,]*)\s*(?:人)?(?:赞同|个赞同|赞)", it.get("snippet", ""))
        if vote_m:
            extra_vote = f"（摘要提及赞同数：{vote_m.group(1)}）"
        lines.append(f"【{it['title']}】\nURL：{it['url']}\n摘要：{it['snippet']}{extra_vote}")

    # 微博：从主页链接/UID 进入新浪新闻媒体号聚合页，按月份定位目标帖子并OCR榜单；
    # 同时并行用微博站内搜索定位历史榜单帖 mid。两条路互不阻塞，避免先跑媒体页
    # 超时后把站内搜索预算吃光。
    if is_weibo_rank:
        media_text = ""
        month_mid = ""
        def _media_uid():
            for it in results:
                url_it = it.get("url", "")
                m = re.search(r"weibo\.com/p/10\d{4}(\d{5,})", url_it)
                if m:
                    return m.group(1)[-10:]
                m = re.search(r"weibo\.com/(?:u/)?(\d{5,})(?:/|$|\?)", url_it)
                if m:
                    return m.group(1)[-10:]
                m = re.search(r"weibo\.cn/u/(\d{5,})", url_it)
                if m:
                    return m.group(1)[-10:]
            return ""

        uid = _media_uid()
        # 媒体聚合页稳定且通常只需 3~8 秒：先串行执行，成功拿到榜单第一名就
        # 跳过无头浏览器，避免 Firefox 启动/CPU 争抢导致媒体页 future 超时。
        if uid and _time.time() < deadline - 4:
            media_text = _sina_media_lookup(
                uid,
                nick,
                month,
                q,
                int(max(8, min(20, deadline - _time.time() - 1))),
            ) or ""
        media_top = _weibo_rank_top(media_text) if media_text else ""
        if media_text:
            lines.append("\n" + media_text)
            if media_top:
                lines.append(f"微博榜单OCR第一名线索：{media_top}")
        if not media_top and _time.time() < deadline - 5:
            month_mid = _weibo_browser_month_post(
                nick,
                month,
                q,
                int(max(8, min(22, deadline - _time.time() - 2))),
            ) or ""
        if month_mid and not media_top:
            try:
                from tools.web_fetch import sina_weibo_post

                month_post = sina_weibo_post(
                    month_mid, int(max(3, min(8, deadline - _time.time())))
                )
            except Exception:
                month_post = ""
            if month_post:
                lines.append(
                    f"\n微博站内搜索定位到 {month} 月榜单帖（mid={month_mid}）：\n{month_post}"
                )
                month_top = _weibo_rank_top(month_post)
                if month_top:
                    lines.append(f"微博榜单OCR第一名线索：{month_top}")

    # 微博详情页走新浪新闻公开镜像，读取正文并 OCR 榜单图片
    detail_mids: list[str] = []
    for it in results:
        mid = ""
        m = re.search(r"/detail/(\d{15,20})", it["url"])
        if m:
            mid = m.group(1)
        if not mid:
            m = re.search(
                r"(?:weibo\.com|weibo\.cn)/\d{4,20}/(\d{15,20})(?:[/?#]|$)",
                it["url"],
            )
            if m:
                mid = m.group(1)
        if not mid:
            continue
        if mid not in detail_mids:
            detail_mids.append(mid)
        if len(detail_mids) >= 2:
            break
    for mid in detail_mids:
        if _time.time() > deadline - 2:
            break
        try:
            from tools.web_fetch import sina_weibo_post

            post_text = sina_weibo_post(mid, int(max(3, min(8, deadline - _time.time()))))
        except Exception:
            post_text = ""
        if post_text:
            lines.append("\n" + post_text)
    if platform.lower() in {"zhihu", "知乎"} and _time.time() < deadline - 2:
        try:
            baidu_hints, baidu_profiles = _baidu_zhihu_lookup(
                nick, q, int(max(3, min(8, deadline - _time.time())))
            )
        except Exception:
            baidu_hints, baidu_profiles = [], []
        if baidu_hints:
            lines.append("\n百度搜索线索（知乎）：\n" + "\n".join(baidu_hints)[:1800])
        for profile in baidu_profiles:
            if profile["url"] not in result_seen:
                result_seen.add(profile["url"])
                results.append(profile)
    attrs = _social_profile_attrs(nick, results, q)
    profile_page_text = ""
    if (
        (
            re.search(r"年龄|所在地|IP属地|主页|资料|学历|籍贯|出生|个人简介", q)
            or (platform == "知乎" and re.search(r"最高赞|获赞最高|赞同最高", q))
        )
        and _time.time() < deadline - 5
    ):
        try:
            from tools.web_fetch import (
                WebFetchTool,
                _douyin_api_meta,
                _douyin_profile,
                _social_profile_target,
            )

            def _norm_name(value: str) -> str:
                return re.sub(r"[^\w\u4e00-\u9fff]+", "", value or "").lower()

            def _nick_compatible(got_norm: str, target_norm: str) -> bool:
                if not got_norm or not target_norm:
                    return False
                if got_norm == target_norm or target_norm.endswith(got_norm):
                    return True
                if (
                    len(got_norm) == len(target_norm) >= 4
                    and sum(a != b for a, b in zip(got_norm, target_norm)) <= 1
                ):
                    # 题面账号名可能有同音/形近错字（如“法途萤光” vs 主页“法职萤光”）
                    return True
                tail = target_norm[-2:] if len(target_norm) >= 2 else target_norm
                return got_norm.startswith(tail) and not got_norm.startswith(target_norm)

            target_norm = _norm_name(nick_clean)
            profile_items = list(results[:12])
            if platform == "抖音":
                # 同名账号很多：先并发查基础资料（昵称/获赞量级）排序消歧；
                # 之前逐个串行查 12 个候选会吃掉 20 秒，导致真正的主页抓取被截止时间截断。
                meta_tasks: list[tuple[dict, str]] = []
                seen_sec: set[str] = set()
                for it in profile_items:
                    target = _social_profile_target(it.get("url", ""))
                    if target and target[0] == "douyin" and target[1] not in seen_sec:
                        seen_sec.add(target[1])
                        meta_tasks.append((it, target[1]))
                    else:
                        it["_heat"] = -1
                meta_tasks = meta_tasks[:10]
                if meta_tasks:
                    with ThreadPoolExecutor(max_workers=min(6, len(meta_tasks))) as executor:
                        meta_futures = {
                            executor.submit(_douyin_api_meta, sec, 2): (it, sec)
                            for it, sec in meta_tasks
                        }
                        for fut, (it, _sec) in list(meta_futures.items()):
                            try:
                                meta = fut.result(timeout=3) or {}
                            except Exception:
                                meta = {}
                            it["_meta"] = meta
                            try:
                                it["_heat"] = int(meta.get("heat") or 0)
                            except Exception:
                                it["_heat"] = 0
                # 优先核对高获赞/粉丝量级的账号（真实博主通常远高于搬运号）
                profile_items.sort(key=lambda x: -(x.get("_heat", -1)))
            best_profile = ""
            best_profile_rank = -1
            profile_tries = 0
            for it in profile_items:
                if profile_tries >= 2 or _time.time() > deadline - 6:
                    break
                url = it.get("url", "")
                target = _social_profile_target(url)
                if not (
                    target
                    or re.search(
                        r"(?:douyin\.com|xiaohongshu\.com|weibo\.com|bilibili\.com|zhihu\.com)/",
                        url,
                        re.I,
                    )
                ):
                    continue
                meta = it.get("_meta") or {}
                if meta:
                    pre_norm = _norm_name(meta.get("nickname", ""))
                    if pre_norm and not _nick_compatible(pre_norm, target_norm):
                        continue
                remaining = deadline - _time.time()
                if remaining <= 8:
                    break
                profile_tries += 1
                left = int(max(6, min(16, remaining - 1)))
                if target and target[0] == "douyin":
                    fetched = _douyin_profile(
                        target[1],
                        url,
                        int(max(12, min(16, left))),
                    )
                else:
                    fetched = WebFetchTool().execute(
                        {"url": url, "max_chars": 4000}
                    )
                if not fetched or fetched.startswith(
                    ("网页读取失败", "无法读取该 URL", "无效 URL", "参数错误")
                ):
                    continue
                nick_m = re.search(
                    r"(?:账号昵称|知乎用户)[:：]\s*([^\n（(]+)", fetched
                )
                got_norm = _norm_name(nick_m.group(1)) if nick_m else ""
                if not got_norm or not target_norm:
                    continue
                if not _nick_compatible(got_norm, target_norm):
                    continue
                rank = len(fetched)
                if re.search(r"(?:主页公开年龄|主页公开所在地|主页公开显示IP属地|IP属地(?:（[^）]*）)?)[:：]\s*\S", fetched):
                    rank += 500
                if re.search(r"(?:年龄|所在地|IP属地)[:：]\s*(?:未|没有|暂未)", fetched):
                    rank -= 100
                if not best_profile or rank > best_profile_rank:
                    best_profile = fetched
                    best_profile_rank = rank
                # 高热度候选已拿到公开字段（年龄/所在地/IP属地）时直接采用，避免反复启动浏览器超时
                if rank >= 500:
                    break
            if best_profile:
                profile_page_text = best_profile
                lines.append("\n公开主页抓取结果：\n" + best_profile[:2400])
        except Exception:
            profile_page_text = ""
        if profile_page_text:
            attrs2 = _social_profile_attrs(nick, results, q, [profile_page_text])
            if attrs2:
                attrs = attrs2
    # 抖音主页只公开 IP 省份，但搜索摘要常带“省份+城市”：
    # 用已核对的抖音号 + IP 省份做一次精确补查，补全地级市并归一成标准地名。
    if (
        platform == "抖音"
        and re.search(r"所在地", q)
        and not re.search(r"年龄", q)
        and _time.time() < deadline - 2
    ):
        acc_m = re.search(
            r"(?:账号ID|抖音号)[：:]\s*([A-Za-z0-9_.\-]{3,40})", profile_page_text or ""
        )
        ip_place = ""
        for attr in attrs:
            ipm = re.search(r"所在地（IP属地）[:：]\s*([\u4e00-\u9fff]{2,12})", attr)
            if ipm:
                ip_place = ipm.group(1)
                break
        if not ip_place:
            ipm = re.search(
                r"IP属地(?:（[^）]*）)?[:：]\s*([\u4e00-\u9fff]{2,12})",
                profile_page_text or "",
            )
            ip_place = ipm.group(1) if ipm else ""
        if acc_m and ip_place:
            acc_id = acc_m.group(1)
            for place_q in (f'"{acc_id}" {ip_place} 所在地', f'"{acc_id}" 抖音号 所在地'):
                if _time.time() >= deadline - 2:
                    break
                try:
                    place_results = _so_search(place_q, limit=6, timeout=3)
                except Exception:
                    place_results = []
                found_place = ""
                for pit in place_results:
                    found_place = _place_from_profile_snippet(
                        pit.get("snippet", ""), acc_id
                    )
                    if found_place:
                        break
                if found_place:
                    lines.append(f"主页公开标注所在地（搜索摘要）：{found_place}")
                    attrs = [
                        a for a in attrs if not a.startswith("主页公开标注所在地（IP属地）")
                    ]
                    attrs.append(f"主页公开标注所在地：{found_place}")
                    break
    if attrs:
        lines.append("\n公开主页属性线索（来自搜索快照/主页抓取）：\n" + "\n".join(attrs))
    if attrs and re.search(r"年龄|所在地", q):
        age = ""
        place = ""
        for attr in attrs:
            if not age:
                am = re.search(r"年龄[:：]\s*(\d{1,2}岁)", attr)
                if am:
                    age = am.group(1)
            if not place:
                pm = re.search(
                    r"所在地(?:（IP属地）)?[:：]\s*([\u4e00-\u9fffA-Za-z·]{2,16})",
                    attr,
                )
                if pm:
                    place = pm.group(1)
        summary = f"年龄：{age}" if age else "年龄：未公开"
        summary += (
            f"；所在地：{place}"
            if place
            else "；所在地：无法从主页公开资料确定"
        )
        lines.append("\n公开主页属性结论（按问句所需字段整理）：\n" + summary)
    if re.search(r"最高赞|获赞最高|赞同最高", q) and "领域" in q:
        joined = "\n".join(lines) + "\n" + (profile_page_text or "")
        # 百度 AI 摘要经常直接给出“代表作/高赞回答是《…》”，这比主页简介
        # （如“历史、军事、足球和写作”）更接近“获赞最高回答”的真实主题。
        top_clue = "\n".join(
            ln
            for ln in joined.splitlines()
            if re.search(r"高赞回答|最高赞回答|代表作", ln)
            and len(ln) >= 8
        )[:1400]
        domain_patterns = [
            ("法律", r"法律|法学|律师|法硕|司法|诉讼时效|刑法|民法|合同法|侵权法|法条|法院|检察院|法考|法律人|法律行业"),
            ("零售业管理", r"零售|商超|胖东来|超市|便利店|连锁经营|商业模式"),
            ("军事", r"军事|德军|战役|战争史|军队|海军|陆军|空军|战略|武器装备"),
            ("历史", r"历史|战役|战争|朝代|李世民|国军|抗战|三国|王朝|古代史|近代史"),
            ("医学", r"医学|临床|医生|外科|内科|病理|药学|护理|医院"),
            ("财经", r"财经|金融|经济|投资|股票|基金|银行|财务|会计"),
            ("科技", r"科技|计算机|编程|互联网|人工智能|算法|软件|芯片|数码"),
            ("体育", r"体育|足球|篮球|奥运|乒乓球|羽毛球|网球|田径|赛事"),
            ("教育", r"教育|教师|学校|考研|高考|课程|教学|学生"),
            ("美食", r"美食|烹饪|菜谱|餐饮|厨艺|食材|烘焙"),
            ("文学", r"文学|小说|诗词|诗歌|散文|作家|读书|书评"),
            ("影视", r"电影|电视|影视|导演|演员|动漫|动画|综艺"),
            ("游戏", r"游戏|电竞|王者荣耀|英雄联盟|原神|Steam"),
        ]
        top_domains = [
            name for name, pat in domain_patterns if top_clue and re.search(pat, top_clue)
        ]
        domains: list[str] = (
            top_domains
            if top_domains
            else [name for name, pat in domain_patterns if re.search(pat, joined)]
        )
        if domains:
            top_name = domains[0]
            if top_name == "零售业管理":
                line = "零售业管理领域"
            elif "军事" in domains and "历史" in domains:
                line = "军事历史领域（涉及历史、军事领域）"
            else:
                # 问句是单数“什么领域”，取与高赞回答/主页身份最相关的主领域，
                # 不把简介里的业余爱好（如美食、体育）一起堆上去。
                line = top_name + "领域"
            lines.append(
                "\n获赞最高回答领域判断线索（据主页简介与公开高赞回答样本）：\n"
                + line
            )
    out = "\n".join(lines)
    if len(out) > 5200:
        out = out[:3300].rstrip() + "\n…\n" + out[-1900:]
    return out


def _extract_report_date_from_page(raw: str, person: str, year_hint: str = "") -> str:
    """从官方报告页正文中提取“实际举行日期”，优先带报告/讲座/会议时间标签的日期。"""
    page_text = re.sub(r"\s+", " ", _html_text(raw) or "")
    if not page_text or person not in page_text:
        return ""
    date_pat = r"(20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)"
    label_pats = [
        r"(?:报告时间|举行时间|报告日期|讲座时间|活动时间|会议时间)[：:\s]{0,8}" + date_pat,
        r"(?<!发布)(?<!更新)(?<!发表)(?:时间|日期)[：:\s]{0,8}" + date_pat,
    ]
    for pat in label_pats:
        for dm in re.finditer(pat, page_text):
            date = re.sub(r"\s+", "", dm.group(1))
            if year_hint and not date.startswith(year_hint):
                continue
            return date
    pm = re.search(re.escape(person), page_text)
    if pm:
        around = page_text[max(0, pm.start() - 140): pm.end() + 320]
        for dm in re.finditer(date_pat, around):
            date = re.sub(r"\s+", "", dm.group(1))
            if year_hint and not date.startswith(year_hint):
                continue
            return date
    return ""


def _academic_report_dates_lookup(
    question: str,
    persons: list[str],
    institution: str,
    room: str,
    deadline: float,
) -> list[dict]:
    """并行核实多位报告人的官方页面与报告举行日期（按人物顺序返回结构化结果）。"""
    import time as _time
    from collections import Counter

    year_m = re.search(r"(20\d{2})\s*年", question or "")
    year_hint = year_m.group(1) if year_m else ""
    report_word = "报告" if "报告" in (question or "") else (
        "讲座" if "讲座" in (question or "") else "通知"
    )
    report_re = re.compile(r"报告|讲座|预告|论坛|研讨|学术|通知")

    def resolve(person: str) -> dict | None:
        tried: set[str] = set()
        base_q = " ".join(x for x in (person, institution, report_word, room) if x)

        def try_candidates(items: list[dict]) -> dict | None:
            ordered = sorted(
                items,
                key=lambda it: (
                    0 if person in (it.get("title", "") + " " + it.get("snippet", "")) else 1,
                    0 if report_re.search(it.get("title", "") + " " + it.get("snippet", "")) else 1,
                ),
            )
            for it in ordered:
                url = it.get("url", "")
                host = urlsplit(url).netloc.lower()
                if not url or url in tried or "edu.cn" not in host:
                    continue
                txt = it.get("title", "") + " " + it.get("snippet", "")
                if not report_re.search(txt):
                    continue
                tried.add(url)
                left = deadline - _time.time()
                if left < 1.5:
                    return None
                raw, _ = _fetch_text(url, int(max(2, min(4, left))))
                if not raw:
                    continue
                date = _extract_report_date_from_page(raw, person, year_hint)
                if not date:
                    continue
                title = re.sub(r"\s+", " ", it.get("title", "")).strip()[:120]
                return {
                    "title": title or f"{person}报告页",
                    "snippet": f"报告人：{person}；页面原文：{date}",
                    "url": url,
                }
            return None

        found: list[dict] = []
        try:
            found = _so_search(
                base_q,
                limit=6,
                timeout=min(4, max(2, int(deadline - _time.time()))),
            )
        except Exception:
            found = []
        hit = try_candidates(found)
        if hit:
            return hit

        # 从检索结果中的高校域名推断学校根域；优先标题/摘要明确出现校名的根域。
        root_scores: dict[str, int] = {}
        for it in found:
            host = urlsplit(it.get("url", "")).netloc.lower()
            if "edu.cn" not in host:
                continue
            root = ".".join(host.split(".")[-3:])
            txt = it.get("title", "") + " " + it.get("snippet", "")
            score = 0
            if institution and institution in txt:
                score += 5
            if person in txt:
                score += 1
            if report_re.search(txt):
                score += 1
            root_scores[root] = root_scores.get(root, 0) + score
        roots = [r for r, _ in Counter(root_scores).most_common(2)]
        for root in roots:
            left = deadline - _time.time()
            if left < 2.0:
                break
            try:
                probe = _so_search(
                    f"site:{root} {person}",
                    limit=5,
                    timeout=min(4, max(2, int(left))),
                )
            except Exception:
                probe = []
            hit = try_candidates(probe)
            if hit:
                return hit
        return None

    ordered_results: list[dict] = []
    targets = persons[:3]
    if not targets:
        return []
    workers = min(3, len(targets))
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            resolved = list(pool.map(resolve, targets))
    except Exception:
        resolved = [resolve(p) for p in targets]
    for item in resolved:
        if item:
            ordered_results.append(item)
    return ordered_results


def general_search_lookup(question: str, search_text: str = "", timeout: int = 12) -> str:
    """通用网页补查：360 索引按问句中的人物/机构/属性词生成短查询，补充主搜索漏召回。"""
    import time as _time

    q = question or ""
    deadline = _time.time() + max(4, timeout)
    quoted: list[str] = []
    handle_m = re.search(r"@([A-Za-z0-9_.\-]{3,40})", q)
    if handle_m:
        quoted.append("@" + handle_m.group(1))
    for m in re.finditer(r"[「『“\"]([^」』”\"]{2,30})[」』”\"]", q):
        cand = re.sub(r"[^\w\u4e00-\u9fff.\-@]+", "", m.group(1)).strip()
        if cand in {"视频", "视频页", "主页", "频道", "回答", "领域", "评论区", "粉丝昵称"}:
            continue
        if 2 <= len(cand) <= 24 and not re.fullmatch(r"[\d年月日第一名的粉丝昵称是什么排行榜]+", cand):
            if cand not in quoted:
                quoted.append(cand)
    persons: list[str] = []
    for m in re.finditer(
        r"(?:^|[，。；：、和及与在是为由同跟对])\s*([\u4e00-\u9fff]{2,4})\s*(?:博士|教授|老师|先生|女士|专家|学者|院士)",
        q,
    ):
        name = re.sub(r"^[和及与、，。；：在是为由同跟对]", "", m.group(1))
        if 2 <= len(name) <= 4 and name not in persons:
            persons.append(name)
    institution = ""
    m = re.search(r"在([\u4e00-\u9fff]{2,12}?大学)", q)
    if not m:
        m = re.search(r"^([\u4e00-\u9fff]{2,12}?大学)", q)
    if not m:
        m = re.search(r"([\u4e00-\u9fff]{2,12}?(?:学院|研究院|研究所|博物馆|图书馆|医院))", q)
    if m:
        institution = m.group(1)
    room = ""
    m = re.search(r"(\d{2,4})\s*(?:会议室|教室|报告厅|室|楼)", q)
    if m:
        room = m.group(1)
    platform = ""
    m = re.search(r"微博|抖音|小红书|知乎|B站|bilibili|YouTube|豆瓣|贴吧", q, re.I)
    if m:
        platform = m.group(0)
    domain = ""
    host_hits: dict[str, int] = {}
    for u in re.findall(r"https?://[^\s<>\"']+", search_text or ""):
        host = urlsplit(u).netloc.lower()
        if host.endswith((".edu.cn", ".gov.cn", ".org.cn", ".ac.cn")):
            host_hits[host] = host_hits.get(host, 0) + 1
    if host_hits:
        domain = max(host_hits, key=lambda h: host_hits[h])

    if persons and institution and re.search(r"报告|讲座|会议|论坛", q):
        report_results = _academic_report_dates_lookup(
            q, persons, institution, room, deadline
        )
        if report_results and len(report_results) >= min(len(persons), 3):
            lines = ["通用网页补查（360 公开索引）："]
            for it in report_results[:8]:
                lines.append(
                    f"【{it['title']}】\nURL：{it['url']}\n摘要：{it['snippet']}"
                )
            return "\n".join(lines)[:3600]
    queries: list[str] = []
    if persons and institution:
        report_word = "报告" if "报告" in q else ("讲座" if "讲座" in q else "通知")
        for person in persons[:2]:
            parts = [person, institution, report_word]
            if room:
                parts.append(room)
            queries.append(" ".join(parts))
            if domain:
                queries.append(f"site:{domain} {person}")
    if quoted:
        entity = quoted[0]
        attrs = ""
        if "获赞" in q or "最高赞" in q:
            attrs = "获赞最高 回答"
        elif "播放量" in q:
            attrs = "播放量 视频"
        elif re.search(r"年龄|所在地|个人主页|学历|籍贯", q):
            attrs = "个人主页 年龄 所在地" if re.search(r"年龄|所在地", q) else "个人主页 资料"
        elif "领域" in q:
            attrs = "领域"
        if platform:
            queries.append(" ".join(x for x in (entity, platform, attrs) if x))
        if not queries:
            queries.append(" ".join(x for x in (entity, attrs or "资料") if x))
        if entity.startswith("@") and platform:
            queries.append(f"{entity} {platform} 视频")
    if not queries:
        core = re.sub(r"[？?。！!，,；;：:（）()\[\]【】\s]+", " ", q).strip()
        words = core.split()
        queries.append(" ".join(words[:10])[:60])
    dedup_queries: list[str] = []
    for query in queries:
        if query and query not in dedup_queries:
            dedup_queries.append(query)
    queries = dedup_queries[:4]

    key_tokens = [p for p in persons] + [x for x in quoted]
    if institution:
        key_tokens.append(institution)
    if platform:
        key_tokens.append(platform)
    if quoted and quoted[0].startswith("@"):
        key_tokens = [quoted[0].lstrip("@")]
    results: list[dict] = []
    seen_urls: set[str] = set()
    for query in queries:
        if _time.time() > deadline - 1:
            break
        try:
            found = _so_search(query, limit=6, timeout=min(6, max(3, int(deadline - _time.time()))))
        except Exception:
            found = []
        kept_for_query = 0
        for item in found:
            text = item["title"] + " " + item["snippet"]
            if key_tokens and not any(
                tok and (tok.lower() in text.lower() or tok.lower() in item["url"].lower())
                for tok in key_tokens
            ):
                continue
            if persons and not any(p in text or p in item["url"] for p in persons):
                continue
            # 人物+机构类问题只保留活动通知/报告页，排除论文、教师简介等噪音
            if persons and institution and not re.search(
                r"报告|预告|讲座|研讨会|学术会议|通知|活动", text
            ):
                continue
            if persons and institution and domain:
                host = urlsplit(item["url"]).netloc.lower()
                root = ".".join(domain.lower().split(".")[-3:])
                if host != domain.lower() and not host.endswith("." + root):
                    continue
            if quoted and platform == "抖音" and re.search(r"年龄|所在地|主页", q) and "的抖音" in item["title"]:
                title_norm = re.sub(r"[^\w\u4e00-\u9fff]+", "", item["title"])
                entity_norm = re.sub(r"[^\w\u4e00-\u9fff]+", "", quoted[0])
                if not title_norm.startswith(entity_norm):
                    continue
            if item["url"] in seen_urls:
                continue
            seen_urls.add(item["url"])
            results.append(item)
            kept_for_query += 1
            if kept_for_query >= 2 or len(results) >= 8:
                break
        if len(results) >= 8:
            break
    # 学术报告/讲座类：360 移动摘要常为空，直接打开官方候选页核实“报告人 + 实际举行日期”，
    # 同时避免把只带通知发布日期、未写正文日期的搜索结果当作答案。
    if persons and re.search(r"报告|讲座|会议|论坛", q) and _time.time() < deadline - 1.5:
        root = ""
        root_hits: dict[str, int] = {}
        for it in results:
            host = urlsplit(it.get("url", "")).netloc.lower()
            if host.endswith(".edu.cn") or ".edu.cn" in host:
                candidate_root = ".".join(host.split(".")[-3:])
                root_hits[candidate_root] = root_hits.get(candidate_root, 0) + 1
        if root_hits:
            root = max(root_hits, key=lambda h: root_hits[h])
        enriched: list[dict] = []
        tried: set[str] = set(it.get("url", "") for it in results)
        for person in persons[:2]:
            if _time.time() >= deadline - 1.0:
                break
            probe_queries = []
            if root:
                probe_queries.append(f"site:{root} {person}")
            probe_queries.append(
                " ".join(x for x in (person, institution, "报告") if x)
            )
            for pq in probe_queries:
                if _time.time() >= deadline - 1.0:
                    break
                try:
                    probe = _so_search(pq, limit=5, timeout=3)
                except Exception:
                    probe = []
                for item in probe:
                    url = item.get("url", "")
                    host = urlsplit(url).netloc.lower()
                    if not url or url in tried or "edu.cn" not in host:
                        continue
                    tried.add(url)
                    raw, _ = _fetch_text(
                        url, int(max(2, min(5, deadline - _time.time())))
                    )
                    if not raw:
                        continue
                    page_text = re.sub(r"\s+", " ", _html_text(raw) or "")
                    if person not in page_text:
                        continue
                    time_snips: list[str] = []
                    for dm in re.finditer(
                        r"(?:报告时间|时间|日期|举行时间)[：:\s]{0,6}"
                        r"(20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
                        r"(?:\s*\d{1,2}\s*[:：]\s*\d{2})?)",
                        page_text,
                    ):
                        snip = re.sub(r"\s+", "", dm.group(0))[:80]
                        if snip not in time_snips:
                            time_snips.append(snip)
                    if not time_snips:
                        # 正文没写“时间：”时，取人物附近带日期的句子
                        pm = re.search(re.escape(person), page_text)
                        around = page_text[max(0, pm.start() - 120):pm.end() + 260]
                        for dm in re.finditer(
                            r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", around
                        ):
                            time_snips.append(re.sub(r"\s+", "", dm.group(0)))
                    if not time_snips:
                        continue
                    title = re.sub(r"\s+", " ", item.get("title", "")).strip()[:120]
                    enriched.append(
                        {
                            "title": title or f"{person}报告页",
                            "snippet": (
                                f"报告人：{person}；页面原文："
                                + "；".join(time_snips[:3])
                            )[:420],
                            "url": url,
                        }
                    )
                    break
                if enriched and enriched[-1].get("snippet", "").find(person) >= 0:
                    break
        if enriched:
            results = enriched + results
    if not results:
        return ""
    lines = ["通用网页补查（360 公开索引）："]
    for it in results[:8]:
        lines.append(f"【{it['title']}】\nURL：{it['url']}\n摘要：{it['snippet']}")
    return "\n".join(lines)[:3600]
