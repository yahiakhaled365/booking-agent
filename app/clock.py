import os
from datetime import datetime
from zoneinfo import ZoneInfo

CLINIC_TZ = ZoneInfo(os.getenv("CLINIC_TZ", "Africa/Cairo"))


def clinic_now() -> datetime:
    """Match the clinic's local timestamp format in slots.start_time."""
    return datetime.now(CLINIC_TZ).replace(tzinfo=None)
