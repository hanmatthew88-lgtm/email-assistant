"""
Gmail-specific scheduling handler.

Slots are searched in the user's own timezone, and any dates/times the sender
asked for ("Thursday at 2pm") are tried first.
"""

import os
import logging
from datetime import datetime, date, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from app.gmail_client import GmailClient
from app.ai_extractor import (
    extract_scheduling_intent,
    draft_confirmation_email,
    draft_preferences_confirmation,
    suggest_meeting_title,
)

logger = logging.getLogger(__name__)

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MAX_LOOKAHEAD_DAYS = 60


async def handle_gmail_scheduling(client: GmailClient, parsed: dict, reschedule: bool = False):
    import asyncio
    loop = asyncio.get_running_loop()

    # Load this user's preferences
    from app.preferences_store import get_preferences, update_preferences
    sender = parsed["from"].lower()
    user_prefs = get_preferences(sender)

    # Step 1: Extract intent (with user prefs injected into prompt)
    extracted = await extract_scheduling_intent(parsed, user_prefs)
    intent = extracted.get("intent")

    # Handle preference updates
    if intent == "update_preferences":
        new_prefs = extracted.get("preferences") or {}
        if new_prefs:
            update_preferences(sender, new_prefs)
            reply_html = await draft_preferences_confirmation(new_prefs)
        else:
            reply_html = "<p>Hi,</p><p>I didn't catch any specific preferences — could you be more specific? For example: \"Don't schedule me before 10am\" or \"No meetings on Fridays\".</p><p>Thanks,<br>Scheduling Assistant</p>"

        await loop.run_in_executor(
            None,
            lambda: client.send_reply(parsed["thread_id"], parsed["from"], parsed["subject"], reply_html)
        )
        return

    # Handle "show my preferences" — reply with a secure, expiring link
    if intent == "view_preferences":
        from app.preferences_auth import make_token
        base_url = os.environ.get("WEBHOOK_PUBLIC_URL", "https://assistant-ri2a.onrender.com")
        link = f"{base_url}/preferences?token={make_token(sender)}"
        reply_html = (
            "<p>Hi,</p>"
            "<p>You can view and update your scheduling preferences here (link valid for 24 hours):</p>"
            f"<p><a href='{link}'>{link}</a></p>"
            "<p>Thanks,<br>Scheduling Assistant</p>"
        )
        await loop.run_in_executor(
            None,
            lambda: client.send_reply(parsed["thread_id"], parsed["from"], parsed["subject"], reply_html)
        )
        return

    if intent == "none":
        logger.info("No scheduling intent — skipping")
        return

    duration = extracted.get("duration_minutes") or user_prefs.get("default_duration") or 30
    urgency = extracted.get("urgency", "flexible")
    min_notice = timedelta(hours=user_prefs.get("min_notice_hours", 1))

    # Step 2: Work out which timezone to schedule in
    tz_name, tz, req_tz = await loop.run_in_executor(
        None, lambda: _resolve_timezones(client, extracted, user_prefs, sender)
    )

    # Step 3: Build the search window (in the user's timezone)
    now = datetime.now(tz)
    earliest = now + min_notice
    if urgency == "asap":
        window_end = now + timedelta(days=2)
    elif urgency == "this_week":
        window_end = now + timedelta(days=5)
    elif urgency == "next_week":
        days_until_monday = (7 - now.weekday()) % 7 or 7
        monday = (now + timedelta(days=days_until_monday)).replace(hour=0, minute=0, second=0, microsecond=0)
        earliest = max(earliest, monday)
        window_end = monday + timedelta(days=5)
    else:
        window_end = now + timedelta(days=14)

    # Dates / times the sender asked for
    req_dates = _parse_dates(extracted.get("preferred_dates"), now.date())
    req_times = _parse_times(extracted.get("preferred_times"))
    if req_dates:
        window_end = max(
            window_end,
            datetime.combine(req_dates[-1] + timedelta(days=1), time(0, 0), tzinfo=tz),
        )

    # Step 4: Get attendees
    attendees = _extract_attendees(parsed, client.assistant_email)
    if not attendees:
        logger.warning("No attendees — cannot schedule")
        return

    # Step 5: Find a free slot (respecting preferences and the sender's request)
    slot = await loop.run_in_executor(
        None,
        lambda: _find_free_slot(
            client, attendees, tz, req_tz, user_prefs,
            req_dates, req_times, duration, earliest, window_end,
        )
    )

    if not slot:
        await loop.run_in_executor(
            None,
            lambda: client.send_reply(
                parsed["thread_id"], parsed["from"], parsed["subject"],
                "<p>Hi,</p><p>I wasn't able to find a time that works for everyone. "
                "Could you suggest a few times?</p><p>Thanks,<br>Scheduling Assistant</p>"
            )
        )
        return

    start_dt, end_dt, matched = slot
    logger.info(f"Chose slot {start_dt.isoformat()} ({tz_name}) | matched request: {matched}")

    # Step 6: Meeting title
    meeting_title = extracted.get("meeting_title") or await suggest_meeting_title(
        parsed["subject"], parsed["body"]
    )
    if reschedule:
        meeting_title = f"[Rescheduled] {meeting_title}"

    # Step 7: Create Google Calendar event
    event = _build_google_event(meeting_title, start_dt, end_dt, attendees, tz_name)
    created = await loop.run_in_executor(
        None, lambda: client.create_event(parsed["from"], event)
    )
    logger.info(f"Event created: {created.get('id')} — {meeting_title}")

    # Step 8: Confirmation reply (mention it if we couldn't honour the request)
    note = ""
    if (req_dates or req_times) and not matched:
        note = (
            f"The requested time ({_describe_request(req_dates, req_times)}) wasn't available "
            "for everyone, so this is the closest open time."
        )

    formatted_start = start_dt.strftime("%A, %B %-d at %-I:%M %p")
    formatted_end = end_dt.strftime("%-I:%M %p")
    tz_label = start_dt.tzname() or tz_name

    reply_html = await draft_confirmation_email(
        meeting_title=meeting_title,
        start_time=formatted_start,
        end_time=formatted_end,
        attendees=attendees,
        timezone=tz_label,
        original_email=parsed,
        note=note,
    )

    await loop.run_in_executor(
        None,
        lambda: client.send_reply(parsed["thread_id"], parsed["from"], parsed["subject"], reply_html)
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _load_zone(name):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def _resolve_timezones(client: GmailClient, extracted: dict, user_prefs: dict, sender: str):
    """
    Returns (tz_name, tz, req_tz).

    tz     — the user's own timezone, used for working hours and the confirmation.
             Order: saved preference, the sender's Google Calendar timezone,
             the timezone named in the email, then UTC.
    req_tz — the timezone the sender's requested times are in (the one named in
             the email, otherwise the same as tz).
    """
    email_tz_name = extracted.get("timezone")
    email_tz = _load_zone(email_tz_name)

    name = user_prefs.get("timezone")
    tz = _load_zone(name)

    if not tz:
        try:
            cal = client._calendar or client._calendar_oauth
            cal_name = cal.calendars().get(calendarId=sender).execute().get("timeZone")
            tz = _load_zone(cal_name)
            name = cal_name
        except Exception as e:
            logger.info(f"Could not read calendar timezone for {sender}: {e}")

    if not tz and email_tz:
        tz, name = email_tz, email_tz_name

    if not tz:
        tz, name = ZoneInfo("UTC"), "UTC"

    return name, tz, (email_tz or tz)


def _parse_hhmm(value, default=None):
    try:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))
    except Exception:
        return default


def _parse_times(values) -> list:
    out = []
    for value in values or []:
        parsed = _parse_hhmm(value)
        if parsed and parsed not in out:
            out.append(parsed)
    return out


def _parse_dates(values, today: date) -> list:
    """Keep valid dates that are today or later and not too far out."""
    out = []
    limit = today + timedelta(days=MAX_LOOKAHEAD_DAYS)
    for value in values or []:
        try:
            d = date.fromisoformat(str(value))
        except Exception:
            continue
        if today <= d <= limit and d not in out:
            out.append(d)
    return sorted(out)


def _describe_request(req_dates: list, req_times: list) -> str:
    parts = []
    if req_dates:
        parts.append(" / ".join(d.strftime("%A, %B %-d") for d in req_dates))
    if req_times:
        parts.append(" / ".join(t.strftime("%-I:%M %p") for t in req_times))
    return " at ".join(parts)


def _extract_attendees(parsed: dict, assistant_email: str) -> list:
    emails = set()
    emails.add(parsed["from"])
    emails.update(parsed["to"])
    emails.update(parsed["cc"])
    emails.discard(assistant_email.lower())
    return list(emails)


def _slots_on_day(day: date, tz, work_start: time, work_end: time, delta: timedelta) -> list:
    """Every 30-minute start time on `day` that fits inside working hours."""
    out = []
    cur = datetime.combine(day, work_start, tzinfo=tz)
    limit = datetime.combine(day, work_end, tzinfo=tz)
    while cur + delta <= limit:
        out.append(cur)
        cur += timedelta(minutes=30)
    return out


def _days_between(earliest: datetime, window_end: datetime, tz) -> list:
    day = earliest.astimezone(tz).date()
    last = window_end.astimezone(tz).date()
    days = []
    while day <= last:
        days.append(day)
        day += timedelta(days=1)
    return days


def _find_free_slot(client: GmailClient, attendees: list, tz, req_tz, prefs: dict,
                    req_dates: list, req_times: list, duration_minutes: int,
                    earliest: datetime, window_end: datetime):
    """
    Returns (start, end, matched_request) or None.

    Candidates are tried in priority order:
      1. the requested date AND time
      2. the requested date at any time inside working hours
      3. the requested time on any day
      4. any working-hours slot in the search window
    Working hours, blocked days, minimum notice and everyone's busy times are
    always enforced, even for a requested time.
    """
    prefs = prefs or {}
    work_start = _parse_hhmm(prefs.get("work_start"), time(9, 0))
    work_end = _parse_hhmm(prefs.get("work_end"), time(17, 0))
    no_days = {d.lower() for d in (prefs.get("no_days") or [])}
    delta = timedelta(minutes=duration_minutes)
    has_request = bool(req_dates or req_times)

    busy = client.find_free_slots(
        emails=attendees,
        start=earliest.astimezone(dt_timezone.utc).isoformat(),
        end=window_end.astimezone(dt_timezone.utc).isoformat(),
    )

    busy_intervals = []
    for calendar_data in busy.get("calendars", {}).values():
        for period in calendar_data.get("busy", []):
            busy_intervals.append((
                datetime.fromisoformat(period["start"].replace("Z", "+00:00")),
                datetime.fromisoformat(period["end"].replace("Z", "+00:00")),
            ))

    # Build candidates in priority order
    candidates = []
    seen = set()

    def add(start: datetime, matched: bool):
        if start not in seen:
            seen.add(start)
            candidates.append((start, matched))

    days = _days_between(earliest, window_end, tz)

    if req_dates and req_times:
        for d in req_dates:
            for t in req_times:
                add(datetime.combine(d, t, tzinfo=req_tz).astimezone(tz), True)
    if req_dates:
        for d in req_dates:
            day_slots = _slots_on_day(d, tz, work_start, work_end, delta)
            if req_times:
                # Closest to the requested time first (e.g. 2:30pm before 9am)
                targets = [
                    datetime.combine(d, t, tzinfo=req_tz).astimezone(tz) for t in req_times
                ]
                day_slots.sort(key=lambda s: min(abs(s - target) for target in targets))
            for start in day_slots:
                add(start, not req_times)
    elif req_times:
        for d in days:
            for t in req_times:
                add(datetime.combine(d, t, tzinfo=tz), True)
    for d in days:
        for start in _slots_on_day(d, tz, work_start, work_end, delta):
            add(start, not has_request)

    # Pick the first candidate that is actually allowed and free
    for start, matched in candidates:
        end = start + delta
        if start < earliest or end > window_end:
            continue
        if start.date() != end.date():
            continue
        if start.time() < work_start or end.time() > work_end:
            continue
        if start.weekday() >= 5 or DAY_NAMES[start.weekday()] in no_days:
            continue
        if any(start < b_end and end > b_start for b_start, b_end in busy_intervals):
            continue
        return start, end, matched

    return None


def _build_google_event(title: str, start: datetime, end: datetime, attendees: list, tz_name: str) -> dict:
    return {
        "summary": title,
        "start": {"dateTime": start.isoformat(), "timeZone": tz_name},
        "end":   {"dateTime": end.isoformat(),   "timeZone": tz_name},
        "attendees": [{"email": e} for e in attendees],
        "conferenceData": {
            "createRequest": {
                "requestId": f"meet-{int(start.timestamp())}",
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        },
        "guestsCanModify": False,
        "sendUpdates": "all",
    }