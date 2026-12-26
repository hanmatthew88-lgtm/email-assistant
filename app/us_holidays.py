"""
US federal holidays, computed with the standard library (no extra packages).
Applied only to people in US timezones; other countries are left alone for now.
"""

from datetime import date, timedelta

US_ZONES = {
    "America/New_York", "America/Chicago", "America/Denver", "America/Phoenix",
    "America/Los_Angeles", "America/Anchorage", "America/Detroit", "America/Boise",
    "Pacific/Honolulu", "America/Adak",
}


def is_us_zone(tz_name) -> bool:
    if not tz_name:
        return False
    return (tz_name in US_ZONES or tz_name.startswith("America/Indiana/")
            or tz_name.startswith("America/Kentucky/") or tz_name.startswith("America/North_Dakota/"))


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _fixed(year: int) -> dict:
    return {
        date(year, 1, 1): "New Year's Day",
        date(year, 6, 19): "Juneteenth",
        date(year, 7, 4): "Independence Day",
        date(year, 11, 11): "Veterans Day",
        date(year, 12, 25): "Christmas Day",
    }


def holidays_for_year(year: int) -> dict:
    """{date: name} for the year, including 'observed' weekdays for weekend holidays."""
    out = {
        _nth_weekday(year, 1, 0, 3): "Martin Luther King Jr. Day",
        _nth_weekday(year, 2, 0, 3): "Presidents' Day",
        _last_weekday(year, 5, 0): "Memorial Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 10, 0, 2): "Columbus Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving",
    }
    for d, name in _fixed(year).items():
        out[d] = name
        if d.weekday() == 5:
            out.setdefault(d - timedelta(days=1), f"{name} (observed)")
        elif d.weekday() == 6:
            out.setdefault(d + timedelta(days=1), f"{name} (observed)")
    return out


def holiday_on(d: date, tz_name=None):
    """The holiday's name if `d` is one (and the timezone is a US one), else None."""
    if not is_us_zone(tz_name):
        return None
    # a New Year's Day observed on Dec 31 belongs to the next year's list
    name = holidays_for_year(d.year).get(d) or holidays_for_year(d.year + 1).get(d)
    return name
