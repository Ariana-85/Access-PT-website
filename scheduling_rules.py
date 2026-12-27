"""Shared gym session and operating-hour rules."""
from datetime import datetime, time, timedelta


SESSION_DURATIONS = (60, 120, 180)
OPEN_TIME = time(9, 0)
CLOSE_TIME = time(17, 0)
WORKDAYS = frozenset((0, 1, 2, 3, 4))
HOURS_LABEL = "Monday–Friday, 9:00 AM–5:00 PM"


def normalize_session_duration(value, default=60):
    """Map legacy preferences to the nearest supported whole-hour session."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return min(SESSION_DURATIONS, key=lambda duration: (abs(duration - value), -duration))


def is_valid_session_duration(value):
    try:
        return int(value) in SESSION_DURATIONS
    except (TypeError, ValueError):
        return False


def within_gym_hours(start, duration):
    """Check that a session uses a whole-hour option within the shared gym schedule."""
    try:
        duration = int(duration)
    except (TypeError, ValueError):
        return False
    if not isinstance(start, datetime) or start.weekday() not in WORKDAYS:
        return False
    if duration not in SESSION_DURATIONS or start.time() < OPEN_TIME:
        return False
    return start + timedelta(minutes=duration) <= datetime.combine(start.date(), CLOSE_TIME)
