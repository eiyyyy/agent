import logging
import re
import unicodedata
from urllib.parse import unquote

import jieba
import jieba.posseg

_ASCII_TOKEN = re.compile(r"[a-z0-9]+(?:[+^%\-*.][a-z0-9]+)*", re.I)
_SEGMENT_RE = re.compile(
    r"[a-z0-9]+(?:[+^%\-*.][a-z0-9]+)*|[\u3040-\u30ff\u3400-\u9fff]+",
    re.I,
)

jieba.setLogLevel(logging.WARNING)


QUERY_STOPWORDS = frozenset(
    {
        "请",
        "请问",
        "麻烦",
        "帮",
        "帮我",
        "我",
        "给",
        "给我",
        "想要",
        "我要",
        "我想",
        "找",
        "搜索",
        "搜",
        "一下",
        "一个",
        "一张",
        "一只",
        "一些",
        "发",
        "需要",
        "要",
        "的",
        "是",
        "有",
        "什么",
        "怎么",
        "哪个",
        "哪里",
        "多少",
        "说",
        "吗",
        "呢",
        "吧",
        "请帮我",
        "please",
        "find",
        "search",
        "show",
        "give",
        "me",
        "a",
        "an",
        "the",
        "photo",
        "photos",
        "image",
        "images",
        "picture",
        "pictures",
        "meme",
        "memes",
        "wallpaper",
        "wallpapers",
        "sticker",
        "stickers",
        "jpg",
        "jpeg",
        "png",
    }
)


def fold_ascii(text: str) -> str:
    """把拉丁变音符折成 ASCII：Poincaré -> poincare，避免被拆成 poincar。"""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def split_query_terms(query: str) -> list[str]:
    normalized = fold_ascii(unquote(query)).casefold()
    terms = []
    seen = set()

    def push(term: str) -> None:
        term = term.strip()
        if not term or term in QUERY_STOPWORDS or term in seen:
            return
        seen.add(term)
        terms.append(term)

    # 按原文顺序交替切分：西文/数字/符号词保持整体（4D、10^27、GPT-5），
    # 中文段再交给 jieba，避免把“B站”等混排词重排到句首。
    for match in _SEGMENT_RE.finditer(normalized):
        segment = match.group(0)
        if segment[0].isascii():
            push(segment)
        else:
            for token in jieba.posseg.cut(segment, HMM=True):
                for term in re.findall(r"[\u3040-\u30ff\u3400-\u9fff]+", token.word):
                    push(term)
    return terms


def term_matches(term: str, text: str) -> bool:
    normalized = fold_ascii(text).casefold()
    term = fold_ascii(term).casefold()
    if term.isascii() and term.isalnum():
        return re.search(
            rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])",
            normalized,
        ) is not None
    return term in normalized


def term_weight(term: str) -> float:
    """长词/专名权重更高；单个常见字几乎不计权重，避免“喝/练/张”抢权重。"""
    core = fold_ascii(term)
    if core.isascii():
        return float(len(core))
    if len(core) <= 1:
        return 0.2
    return float(len(core))
