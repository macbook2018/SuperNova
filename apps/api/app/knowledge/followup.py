"""Request-local, extractive follow-up questions for the optional second retrieval lane."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from itertools import zip_longest

MODE = "followup_local_v1"
MAX_MESSAGES = 8
MAX_HISTORY_TURNS = 3
MAX_BASES = 8

# Full matches only. A new product, amount, date or independent question is its own query.
_PREFIX = r"(?:(?:请问|那么|那|所以|这个|它的|它|这样的话|那样的话|还|大概|一般)\s*)*"
_SUFFIX = r"(?:呢|吗|呀|啊|嘛)?[\s?？。！!]*"
_INTENTS = (
    (
        r"(?:(?:退货|寄回|退回|换货)(?:的)?)?(?:运费|邮费)(?:谁(?:来)?(?:付|出|承担)|怎么(?:算|付)|是多少|怎么算的|多少钱|贵不贵)?|(?:谁(?:来)?(?:付|出|承担))(?:运费|邮费)|包邮",
        ("运费", "邮费", "包邮", "postage", "shipping cost", "shipping fee"),
    ),
    (
        r"(?:退款)?(?:多久|几天|多长时间|什么时候)(?:(?:可以|才能|才|能|会)?(?:到账|到帐|退回|收到退款))|(?:退款)?(?:到账|到帐)(?:要|需要)?(?:多久|几天)",
        ("到账", "到帐", "原路退回", "退回账户", "refund"),
    ),
    (
        r"(?:要|需要)?(?:多久|几天|多长时间)|什么时候",
        ("天", "日", "小时", "分钟", "周", "月", "day", "hour", "week"),
    ),
    (r"(?:保修|质保)(?:期)?(?:要|是|有)?(?:多久|几年|多长时间)?", ("保修", "质保", "warranty")),
    (r"(?:价格|价钱|多少钱|怎么收费|费用多少)", ("价", "元", "费", "price", "cost")),
    (
        r"(?:怎么|如何|在哪)(?:申请|办理|提交)|(?:需要|要)(?:哪些|什么)材料",
        ("申请", "办理", "提交", "材料", "凭证", "apply"),
    ),
)
_ZH = [(re.compile(_PREFIX + "(?:" + pat + ")" + _SUFFIX), terms) for pat, terms in _INTENTS]
_EN = [
    (
        re.compile(
            r"(?:and |what about |how about )?(?:the )?(?:return )?"
            r"(?:shipping costs?|shipping fees?|postage)[?!. ]*"
            r"|who pays (?:for )?(?:return )?shipping[?!. ]*"
        ),
        _INTENTS[0][1],
    ),
    (re.compile(r"how long (?:does|will) (?:it|that|the refund) take[?!. ]*"), _INTENTS[2][1]),
]
EDITIONS = r"(?:专业|标准|基础|旗舰|企业|个人|团队|试用|学生|家庭|海外|国际|国内|免费|付费)版"
BILLING_PERIODS = r"年付|月付|季付|按年|按月"
_PRODUCT = (
    r"(?<![a-z0-9])(?=[a-z0-9._/+\-]*[a-z])(?=[a-z0-9._/+\-]*[0-9])"
    r"[a-z0-9]+(?:[-_./+][a-z0-9]+)*(?![a-z0-9])"
)
_CONDITION = re.compile(
    r"(?<![\d.])\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?!\d)"
    r"|(?<![\d.])\d+(?:\.\d+)?\s*(?:元|天|个工作日|个月|小时)"
    r"|未拆封|已拆封|未开封|已开封|未激活|已激活|不含税|不包邮"
)
_ENTITY = re.compile("|".join((_PRODUCT, EDITIONS, BILLING_PERIODS)))
_SPLIT = re.compile(
    r"请问|我想知道|我想了解|我想咨询|能不能|可不可以|是否支持|支持|可以|能否|如何|怎么|多久|"
    r"能|吗|呢|是否|需要|有没有|多少钱|的|[\s，,。.!！?？、：:；;（）()]+"
)
_FILLER = {
    "我",
    "想",
    "请",
    "那",
    "好",
    "好的",
    "谢谢",
    "你好",
    "the",
    "can",
    "i",
    "is",
    "does",
    "a",
    "an",
    "my",
    "how",
    "do",
    "you",
    "are",
    "and",
    "what",
    "about",
    "please",
}
_GENERIC = {"退货", "换货", "退款", "运费", "邮费", "套餐", "申请", "保修", "价格"}


def _normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _focus(text):
    if len(text) > 96:
        return ()
    question = _normalized(text)
    return next((terms for rx, terms in (*_ZH, *_EN) if rx.fullmatch(question)), ())


def _subjects(anchor):
    text = _normalized(anchor)
    entities = list(dict.fromkeys(_ENTITY.findall(text)))
    conditions = list(dict.fromkeys(_CONDITION.findall(text)))
    if entities:
        for piece in _SPLIT.split(text):
            compound = re.match(r"([\u3400-\u9fff]{2,20})(?:" + EDITIONS + ")", piece)
            if compound and compound[1] not in {"产品", "商品", "套餐", "软件", "购买"}:
                entities.append(compound[1])
        terms = tuple(dict.fromkeys([*entities, *conditions]))
        return terms if len(terms) <= 8 else ()
    pieces = [s for s in _SPLIT.split(text) if 2 <= len(s) <= 48 and s not in _FILLER]
    specific = [s for s in pieces if s not in _GENERIC]
    # Without a recognizable product code, only use a literal, identifiable topic.
    return tuple(dict.fromkeys([*(specific or pieces)[:3], *conditions]))[:8]


def subject_family(term):
    if re.fullmatch(EDITIONS, term):
        return EDITIONS
    if re.fullmatch(BILLING_PERIODS, term):
        return BILLING_PERIODS
    if re.fullmatch(_PRODUCT, term):
        return _PRODUCT
    return None


@dataclass
class FollowupSearch:
    history_tokens: int
    timeout_ms: int
    status: str = "standalone"
    query: str = ""
    subjects: tuple[str, ...] = ()
    focus: tuple[str, ...] = ()
    history_turns: int = 0
    candidate_count: int = 0
    spent_ms: float = 0

    def summary(self):
        return {
            "mode": MODE,
            "status": self.status,
            "history_turns": self.history_turns,
            "candidate_count": self.candidate_count,
            "extra_model_calls": 0,
        }


def _text(message, byte_budget):
    if isinstance(message.content, str):
        parts = [message.content]
    else:
        parts = []
        for part in message.content:
            if part.type == "text":
                parts.append(part.text)
                if len(parts) > MAX_MESSAGES:
                    return None
    # Bound the work before either joining or encoding potentially long messages.
    if sum(map(len, parts)) + max(0, len(parts) - 1) > byte_budget:
        return None
    value = "\n".join(parts).strip()
    return value if len(value.encode("utf-8")) <= byte_budget else None


def plan_followup(persona, messages, *, group=False, sender=None):
    plan = FollowupSearch(
        persona.knowledge_query_history_tokens, persona.knowledge_query_timeout_ms
    )
    recent = messages[-MAX_MESSAGES:]
    if not recent or recent[-1].role != "user":
        plan.status = "history_boundary"
        return plan
    latest = recent[-1]
    question = _text(latest, 384)
    if not question or not (focus := _focus(question)):
        return plan
    speaker = latest.name
    if group:
        if not sender or (speaker and speaker != sender):
            plan.status = "history_boundary"
            return plan
        speaker = sender
    history = []
    remaining = plan.history_tokens
    plan.status = "no_history"
    for message in reversed(recent[:-1]):
        if message.role == "assistant":
            continue
        if message.role != "user" or message.name != speaker:
            plan.status = "history_boundary"
            return plan
        previous = _text(message, remaining - 1)
        if previous is None:
            plan.status = "budget_exceeded"
            return plan
        if not previous:
            plan.status = "history_boundary"
            return plan
        history.append(previous)
        remaining -= len(previous.encode("utf-8")) + 1
        if not _focus(previous):
            subjects = _subjects(previous)
            if not subjects:
                plan.status = "no_subject"
                return plan
            plan.query = "\n".join([*reversed(history), question])
            plan.subjects, plan.focus = subjects, focus
            plan.history_turns, plan.status = len(history), "pending"
            return plan
        if len(history) >= MAX_HISTORY_TURNS:
            plan.status = "budget_exceeded"
            break
    return plan


def fuse_followup(original, supplemental, limits):
    """Alternate qualifying contextual evidence with the original ranking under the same caps."""
    if not supplemental:
        return original
    orig = {hit["chunk_id"]: (i, hit) for i, hit in enumerate(original, 1)}
    local = {hit["chunk_id"]: i for i, hit in enumerate(supplemental, 1)}
    used, selected, seen = Counter(), [], set()
    for pair in zip_longest(supplemental, original):
        for hit in pair:
            if hit is None:
                continue
            key, kb = hit["chunk_id"], hit["knowledge_base_id"]
            if key in seen or used[kb] >= limits[kb]:
                continue
            seen.add(key)
            used[kb] += 1
            rank, source = orig.get(key, (None, hit))
            extra = local.get(key)
            result = dict(
                source,
                query_lanes=[
                    name for name, pos in (("original", rank), ("followup", extra)) if pos
                ],
            )
            if rank:
                result["original_query_rank"] = rank
            if extra:
                result["followup_query_rank"] = extra
            selected.append(result)
            if len(selected) == max(limits.values()):
                return selected
    return selected
