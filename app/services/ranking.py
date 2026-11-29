from datetime import datetime, timezone

from app.models import Content


def compute_score(c: Content, now: datetime | None = None) -> float:
    """Engagement rate (smoothed) + small freshness boost.

    likes/shares/copies are weighted; views add a prior so new items with 1 view/1 like
    don't jump to the top. Read time adds a small bonus (avg seconds read, capped).
    """
    now = now or datetime.now(timezone.utc)
    weighted = c.likes * 3 + c.shares * 5 + c.copies * 2
    rate = (weighted + 1) / (c.views + 20)
    avg_read_s = (c.read_ms_total / max(c.views, 1)) / 1000
    read_bonus = min(avg_read_s, 15) / 150  # max +0.1
    created = c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=timezone.utc)
    age_days = max((now - created).total_seconds() / 86400, 0)
    fresh = 0.15 / (1 + age_days)  # +0.15 on day 0, fades quickly
    return round(rate + read_bonus + fresh, 6)
