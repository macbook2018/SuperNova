"""Versioned tokenizer and query vocabulary shared by the worker and the reader."""

import hashlib
import re
import unicodedata
from collections import Counter
from functools import lru_cache

ALGORITHM = "bm25_zh_v1"
TOKENIZER = "jieba-0.42.1-domain-v1"
SYNONYMS = "support-zh-v1"

# Canonicalize narrowly equivalent support terms on both sides. Negation is significant.
_ALIASES = {
    "多少钱": "价格",
    "什么价": "价格",
    "售价": "价格",
    "卖价": "价格",
    "定价": "价格",
    "价钱": "价格",
    "保修期": "保修",
    "质保期": "保修",
    "质保": "保修",
    "邮费": "运费",
    "到帐": "到账",
    "退钱": "退款",
    "包邮": "免运费",
    "￥": "人民币",
    "¥": "人民币",
    "元": "人民币",
    "块钱": "人民币",
    "＄": "美元",
    "$": "美元",
    "€": "欧元",
}
_DOMAIN = {
    "运费",
    "退货",
    "换货",
    "无理由",
    "退款",
    "到账",
    "工作日",
    "售后",
    "型号",
    "不支持",
    "人民币",
    "免运费",
    *_ALIASES,
    *_ALIASES.values(),
}
_STOP = {
    "的",
    "了",
    "吗",
    "呢",
    "我",
    "请问",
    "有",
    "是",
    "要",
    "和",
    "与",
    "在",
    "可以",
    "怎么",
    "多少",
    "什么",
    "如何",
    "一个",
    "这个",
    "哪款",
    "哪个",
    "想",
    "请",
}
# Keep product codes and decimals intact before Chinese word segmentation.
_SEGMENTS = re.compile(
    r"[a-z0-9]+(?:[-_./+][a-z0-9]+)*|[¥$€]|[\u3400-\u9fff\U00020000-\U0002fa1f]+|[^\W_]+",
    re.UNICODE,
)


_DASHES = str.maketrans({dash: "-" for dash in "‐‑–−"})
_UNITS = {"伏": "v", "瓦": "w", "毫米": "mm", "厘米": "cm", "公斤": "kg"}
_QUANTITY = re.compile(
    r"(?<![a-z0-9_./+\-])([0-9]+(?:\.[0-9]+)?)\s*"
    r"(mm|cm|kg|mah|ml|kw|v|w|伏|瓦|毫米|厘米|公斤)(?![a-z0-9_./+\-])"
)


@lru_cache(maxsize=1)
def _segmenter():
    import jieba

    tokenizer = jieba.Tokenizer()
    tokenizer.initialize()
    for term in sorted(_DOMAIN):
        tokenizer.add_word(term, freq=10_000_000)
    return tokenizer


def frequencies(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    normalized = unicodedata.normalize("NFKC", text).casefold().translate(_DASHES)
    normalized = _QUANTITY.sub(lambda m: m[1] + _UNITS.get(m[2], m[2]), normalized)
    for match in _SEGMENTS.finditer(normalized):
        segment = match.group()
        chinese = "\u3400" <= segment[0] <= "\u9fff" or ord(segment[0]) >= 0x20000
        words = _segmenter().cut(segment, HMM=False) if chinese else (segment,)
        for word in words:
            if word in _STOP:
                continue
            term = _ALIASES.get(word, word)
            # Normalize decimal prices without treating a model code as an amount.
            if re.fullmatch(r"[0-9]+\.[0-9]+", term):
                term = term.rstrip("0").rstrip(".")
            if len(term) > 96:
                term = "#" + hashlib.sha256(term.encode()).hexdigest()
            counts[term] += 1
    return counts
