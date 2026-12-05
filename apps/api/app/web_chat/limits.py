from functools import lru_cache

from redis import Redis, RedisError

from app.core.config import get_settings
from app.inbox.service import error

# Check and increment all buckets atomically across API workers. Use a shared site hash slot.
WINDOW = """
for i, key in ipairs(KEYS) do
    if tonumber(redis.call('GET', key) or 0) >= tonumber(ARGV[i]) then return 0 end
end
for _, key in ipairs(KEYS) do
    if redis.call('INCR', key) == 1 then redis.call('EXPIRE', key, 60) end
end
return 1
"""


@lru_cache
def connection():
    return Redis.from_url(get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2)


def limit(site_id, operation, visitor=None):
    site_max, visitor_max = {
        "page": (1200, 0),
        "session": (120, 0),
        "send": (120, 12),
        "history": (6000, 60),
    }[operation]
    prefix = f"web:{{{site_id}}}:{operation}"
    keys, budgets = [prefix], [site_max]
    if visitor:
        keys.append(f"{prefix}:{visitor}")
        budgets.append(visitor_max)
    try:
        allowed = connection().eval(WINDOW, len(keys), *keys, *budgets)
    except RedisError:
        raise error(503, "web_limit_unavailable", "连接暂时不可用，请稍后重试") from None
    if not allowed:
        raise error(429, "web_rate_limit", "操作频繁，请稍后重试")
