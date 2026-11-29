from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.models import Device


def local_today(tz: str) -> date:
    try:
        return datetime.now(ZoneInfo(tz)).date()
    except Exception:
        return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def checkin(device: Device, today: date | None = None) -> bool:
    """Update streak. Returns True if this was the first check-in today."""
    today = today or local_today(device.timezone)
    last = device.last_active_date
    if last == today:
        return False
    if last == today - timedelta(days=1):
        device.streak_count += 1
    else:
        device.streak_count = 1
    device.longest_streak = max(device.longest_streak, device.streak_count)
    device.last_active_date = today
    return True
