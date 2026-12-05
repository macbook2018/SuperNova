import re

from sqlalchemy import select, tuple_

from app.billing.metering import estimate_input_token_upper_bound
from app.inbox.service import cutoff
from app.models.inbox import ConversationMessage, InboxSettings
from app.schemas.gateway import ChatMessage

RECENT_TURNS = 8
VISIBLE = ("received", "released", "accepted", "gateway_returned")


def current_request(payload):
    # Only current instructions and the new user turn come from a verified, recorded client.
    # Looking up earlier turns by scope also removes stale client copies after erasure.
    instructions = [m for m in payload.messages[:-1] if m.role in {"system", "developer"}]
    return payload.model_copy(update={"messages": [*instructions, payload.messages[-1]]})


def recent_turns(db, inbound, group):
    policy = db.get(InboxSettings, inbound.tenant_id, populate_existing=True)
    if not policy or not policy.enabled:
        return []
    msg = ConversationMessage
    scope = (
        msg.tenant_id == inbound.tenant_id,
        msg.conversation_id == inbound.conversation_id,
        msg.seq < inbound.seq,
        msg.created_at <= inbound.created_at,
        msg.created_at >= cutoff(policy),
        msg.delivery.in_(VISIBLE),
    )
    starts = db.execute(
        select(msg.created_at, msg.seq)
        .where(*scope, msg.role == "customer")
        .order_by(msg.created_at.desc(), msg.seq.desc())
        .limit(RECENT_TURNS)
    ).all()
    if not starts:
        return []
    rows = db.scalars(
        select(msg)
        .where(*scope, tuple_(msg.created_at, msg.seq) >= tuple(starts[-1]))
        .order_by(msg.created_at.desc(), msg.seq.desc())
        .limit(RECENT_TURNS * 8)
    ).all()
    turns = []
    active = set()
    for row in reversed(rows):
        if row.role == "customer":
            turns.append([])
            active.add(row.id)
        elif not turns or (row.reply_to and row.reply_to not in active):
            continue
        name = None
        if group and row.role == "customer" and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", row.sender_id):
            name = row.sender_id
        turns[-1].append(
            ChatMessage(
                role="user" if row.role == "customer" else "assistant", content=row.text, name=name
            )
        )
    return turns


def with_history(current, turns, available):
    retained = []
    for turn in reversed(turns):
        cost = estimate_input_token_upper_bound([m.model_dump(exclude_none=True) for m in turn])
        if cost > available:
            break
        available -= cost
        retained = turn + retained
    return current.model_copy(
        update={"messages": [*current.messages[:-1], *retained, current.messages[-1]]}
    )
