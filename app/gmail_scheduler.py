"""
Gmail-specific scheduling handler.
"""

import os
import logging
from datetime import datetime, timezone, timedelta

from app.gmail_client import GmailClient
from app.ai_extractor import (
    extract_scheduling_intent,
    draft_confirmation_email,
    draft_preferences_confirmation,
    suggest_meeting_title,
)

logger = logging.getLogger(__name__)


async def handle_gmail_scheduling(client: GmailClient, parsed: dict, reschedule: bool = False):
    import asyncio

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

        loop = asyncio.get_event_loop()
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
        loop = asyncio.get_event_loop()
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

    # Apply min notice from preferences
    min_notice = timedelta(hours=user_prefs.get("min_notice_hours", 1))

    # Build search window
    now = datetime.now(timezone.utc)
    if urgency == "asap":
        search_start = now + min_notice
        search_end = now + timedelta(days=2)
    elif urgency == "this_week":
        search_start = now + min_notice
        search_end = now + timedelta(days=5)
    elif urgency == "next_week":
        days_until_monday = (7 - now.weekday()) % 7 or 7
        search_start = (now + timedelta(days=days_until_monday)).replace(hour=9, minute=0, second=0)
        search_end = search_start + timedelta(days=5)
    else:
        search_start = now + min_notice
        search_end = now + timedelta(days=14)

    # Get attendees
    attendees = _extract_attendees(parsed, client.assistant_email)
    if not attendees:
        logger.warning("No attendees — cannot schedule")
        return

    # Find a free slot (respecting user preferences)
    slot = await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: _find_free_slot(client, attendees, search_start, search_end, duration, user_prefs)
    )

    if not slot:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None,
            lambda: client.send_reply(
                parsed["thread_id"], parsed["from"], parsed["subject"],
                "<p>Hi,</p><p>I wasn't able to find a time that works for everyone. "
                "Could you suggest a few times?</p><p>Thanks,<br>Scheduling Assistant</p>"
            )
        )
        return

    start_dt, end_dt = slot

    # Meeting title
    meeting_title = extracted.get("meeting_title") or await suggest_meeting_title(
        parsed["subject"], parsed["body"]
    )
    if reschedule:
        meeting_title = f"[Rescheduled] {meeting_title}"

    # Create Google Calendar event
    event = _build_google_event(meeting_title, start_dt, end_dt, attendees)
    loop = asyncio.get_event_loop()
    created = await loop.run_in_executor(
        None, lambda: client.create_event(parsed["from"], event)
    )
    logger.info(f"Event created: {created.get('id')} — {meeting_title}")

    # Format times in user's timezone
    tz = extracted.get("timezone") or user_prefs.get("timezone") or "UTC"
    try:
        import zoneinfo
        user_tz = zoneinfo.ZoneInfo(tz)
        local_start = start_dt.astimezone(user_tz)
        local_end = end_dt.astimezone(user_tz)
    except Exception:
        local_start = start_dt
        local_end = end_dt
    formatted_start = local_start.strftime("%A, %B %-d at %-I:%M %p") + f" ({tz})"
    formatted_end = local_end.strftime("%-I:%M %p")

    reply_html = await draft_confirmation_email(
        meeting_title=meeting_title,
        start_time=formatted_start,
        end_time=formatted_end,
        attendees=attendees,
        timezone=tz,
        original_email=parsed,
    )

    await loop.run_in_executor(
        None,
        lambda: client.send_reply(parsed["thread_id"], parsed["from"], parsed["subject"], reply_html)
    )


def _extract_attendees(parsed: dict, assistant_email: str) -> list:
    emails = set()
    emails.add(parsed["from"])
    emails.update(parsed["to"])
    emails.update(parsed["cc"])
    emails.discard(assistant_email.lower())
    return list(emails)


def _find_free_slot(client: GmailClient, attendees: list, search_start: datetime,
                    search_end: datetime, duration_minutes: int, user_prefs: dict = None):
    prefs = user_prefs or {}
    work_start_hour = int((prefs.get("work_start") or "09:00").split(":")[0])
    work_end_hour = int((prefs.get("work_end") or "17:00").split(":")[0])
    no_days = [d.lower() for d in (prefs.get("no_days") or [])]
    day_names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

    busy = client.find_free_slots(
        emails=attendees,
        start=search_start.isoformat(),
        end=search_end.isoformat(),
    )

    busy_intervals = []
    for calendar_data in busy.get("calendars", {}).values():
        for period in calendar_data.get("busy", []):
            busy_intervals.append((
                datetime.fromisoformat(period["start"].replace("Z", "+00:00")),
                datetime.fromisoformat(period["end"].replace("Z", "+00:00")),
            ))

    candidate = search_start.replace(minute=0, second=0, microsecond=0)
    if candidate.hour < work_start_hour:
        candidate = candidate.replace(hour=work_start_hour)

    delta = timedelta(minutes=duration_minutes)
    increment = timedelta(minutes=30)

    while candidate < search_end:
        # Skip outside working hours
        if candidate.hour < work_start_hour or candidate.hour >= work_end_hour:
            candidate = candidate.replace(hour=work_start_hour) + timedelta(days=1)
            continue
        # Skip weekends
        if candidate.weekday() >= 5:
            candidate += timedelta(days=1)
            continue
        # Skip user's blocked days
        if day_names[candidate.weekday()] in no_days:
            candidate += timedelta(days=1)
            continue

        slot_end = candidate + delta
        if slot_end.hour > work_end_hour:
            candidate += increment
            continue

        overlap = any(
            candidate < b_end and slot_end > b_start
            for b_start, b_end in busy_intervals
        )
        if not overlap:
            return candidate, slot_end

        candidate += increment

    return None


def _build_google_event(title: str, start: datetime, end: datetime, attendees: list) -> dict:
    return {
        "summary": title,
        "start": {"dateTime": start.isoformat(), "timeZone": "UTC"},
        "end":   {"dateTime": end.isoformat(),   "timeZone": "UTC"},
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