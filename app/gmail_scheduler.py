"""
Gmail-specific scheduling handler.

Slots are searched in the user's own timezone, and any dates/times the sender
asked for ("Thursday at 2pm") are tried first.

Reschedule / cancel act on the existing calendar event instead of creating a
new one. Events are tagged with the email thread they were created from, so a
reply in that thread maps straight back to the meeting.
"""

import os
import html as html_lib
import logging
from datetime import datetime, date, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from app.gmail_client import GmailClient
from app.calendar_connect import get_busy_intervals, availability_footer, connect_reply_html
from app.pending_requests import save_pending, pop_pending
from app.us_holidays import holiday_on
from app.ai_extractor import (
    extract_scheduling_intent,
    draft_confirmation_email,
    draft_preferences_confirmation,
    suggest_meeting_title,
)

logger = logging.getLogger(__name__)

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MAX_LOOKAHEAD_DAYS = 60
EVENT_LOOKUP_DAYS = 90
SIGNOFF = "<p>Thanks,<br>Scheduling Assistant</p>"


def _privacy_footer() -> str:
    base_url = os.environ.get("WEBHOOK_PUBLIC_URL", "https://assistant-ri2a.onrender.com").rstrip("/")
    return (
        "<p style='font-size:12px;color:#888;margin-top:24px'>"
        "I only read emails you send or CC me on. "
        f"<a href='{base_url}/privacy' style='color:#888'>Privacy policy</a></p>"
    )


TZ_ASK_HTML = (
    "<p>Hi,</p><p>Before I book this, which timezone are you in? "
    "Just reply with something like \"Eastern\", \"Pacific\" or \"London\". "
    "I'll remember it for next time and set up your meeting right away.</p>" + SIGNOFF
)
HOLIDAY_DECLINED_HTML = (
    "<p>Hi,</p><p>No problem, I won't book that one. What other day works for you?</p>" + SIGNOFF
)
TZ_RETRY_NOTE = (
    "<p>I didn't recognise that timezone. Could you tell me a city or a name like "
    "\"Eastern\" or \"Europe/London\"?</p>"
)


async def handle_gmail_scheduling(client: GmailClient, parsed: dict, reschedule: bool = False):
    import asyncio
    loop = asyncio.get_running_loop()

    async def send(html: str):
        await loop.run_in_executor(
            None,
            lambda: client.send_reply(
                parsed["thread_id"], parsed["from"], parsed["subject"], html + _privacy_footer()
            )
        )

    # Load this user's preferences
    from app.preferences_store import get_preferences, update_preferences
    sender = parsed["from"].lower()
    user_prefs = get_preferences(sender)

    # Step 1: Extract intent (with user prefs injected into prompt). Dates like
    # "Thursday" must be worked out in the user's own timezone, not UTC.
    local_tz_name = await loop.run_in_executor(
        None, lambda: _local_tz_name(client, user_prefs, sender)
    )
    extracted = await extract_scheduling_intent(parsed, user_prefs, tz_name=local_tz_name)
    intent = extracted.get("intent")

    # Handle preference updates
    if intent == "update_preferences":
        new_prefs = dict(extracted.get("preferences") or {})
        bad_timezone = bool(new_prefs.get("timezone")) and not _load_zone(new_prefs["timezone"])
        if bad_timezone:
            new_prefs.pop("timezone")
        has_values = any(v is not None for v in new_prefs.values())

        if has_values:
            update_preferences(sender, new_prefs)
            reply_html = await draft_preferences_confirmation(new_prefs)
            if bad_timezone:
                reply_html += TZ_RETRY_NOTE
        elif bad_timezone:
            reply_html = "<p>Hi,</p>" + TZ_RETRY_NOTE + SIGNOFF
        else:
            reply_html = "<p>Hi,</p><p>I didn't catch any specific preferences — could you be more specific? For example: \"Don't schedule me before 10am\" or \"No meetings on Fridays\".</p>" + SIGNOFF
        await send(reply_html)

        # They just told us their timezone: pick up the request that was waiting for it
        if has_values and new_prefs.get("timezone"):
            pending = pop_pending(sender)
            if pending:
                logger.info(f"Timezone saved for {sender} — resuming their waiting request")
                await handle_gmail_scheduling(client, pending)
        return

    # Handle "show my preferences" — reply with a secure, expiring link
    if intent == "view_preferences":
        from app.preferences_auth import make_token
        base_url = os.environ.get("WEBHOOK_PUBLIC_URL", "https://assistant-ri2a.onrender.com")
        link = f"{base_url}/preferences?token={make_token(sender)}"
        await send(
            "<p>Hi,</p>"
            "<p>You can view and update your scheduling preferences here (link valid for 24 hours):</p>"
            f"<p><a href='{link}'>{link}</a></p>" + SIGNOFF
        )
        return

    # "Send me the link to connect my calendar"
    if intent == "connect_calendar":
        await send(connect_reply_html(sender))
        return

    # A yes/no answer to "that's a holiday, still want to meet?"
    if intent in ("confirm", "decline"):
        pending = pop_pending(sender, kind="holiday")
        if not pending:
            logger.info(f"{intent} from {sender} but nothing is waiting — skipping")
            return
        if intent == "decline":
            await send(HOLIDAY_DECLINED_HTML)
            return
        logger.info(f"Holiday confirmed by {sender} — resuming their waiting request")
        await handle_gmail_scheduling(client, dict(pending, holiday_confirmed=True))
        return

    if intent == "none":
        logger.info("No scheduling intent — skipping")
        return

    # Step 2: Work out which timezone to schedule in
    tz_name, tz, req_tz, tz_known = await loop.run_in_executor(
        None, lambda: _resolve_timezones_ex(client, extracted, user_prefs, sender)
    )

    # Never guess: if we don't know their timezone, ask, and hold the request until they answer
    if intent in ("schedule", "reschedule") and not tz_known:
        logger.info(f"Timezone unknown for {sender} — asking before booking")
        save_pending(sender, parsed)
        await send(TZ_ASK_HTML)
        return

    # Requested day is a holiday: check they really mean it before booking
    if intent in ("schedule", "reschedule") and not parsed.get("holiday_confirmed"):
        tz_key = getattr(tz, "key", None)
        asked = _parse_dates(extracted.get("preferred_dates"), datetime.now(tz).date())
        hits = [(d, holiday_on(d, tz_key)) for d in asked]
        hits = [(d, n) for d, n in hits if n]
        if hits:
            logger.info(f"Requested date is a holiday for {sender}: {hits} — asking first")
            save_pending(sender, parsed, kind="holiday")
            days = " and ".join(f"{d.strftime('%A, %B %-d')} is {n}" for d, n in hits)
            await send(
                f"<p>Hi,</p><p>Just checking: {days}. Do you still want to meet then? "
                "Reply \"yes\" and I'll book it, or tell me another day that works better.</p>" + SIGNOFF
            )
            return

    # Reschedule / cancel act on an existing event
    if intent in ("reschedule", "cancel"):
        await _handle_existing_meeting(
            client, parsed, extracted, intent, sender, user_prefs, tz_name, tz, req_tz, send, loop
        )
        return

    duration = extracted.get("duration_minutes") or user_prefs.get("default_duration") or 30

    # Step 3: Build the search window (in the user's timezone)
    earliest, window_end, req_dates, req_times = _build_window(tz, extracted, user_prefs)

    # Step 4: Get attendees
    attendees = _extract_attendees(parsed, client.assistant_email)
    if not attendees:
        logger.warning("No attendees — cannot schedule")
        return

    # Step 5: Find a free slot (respecting preferences and the sender's request)
    diag = {}
    slot = await loop.run_in_executor(
        None,
        lambda: _find_free_slot(
            client, attendees, tz, req_tz, user_prefs,
            req_dates, req_times, duration, earliest, window_end,
            diagnostics=diag, allow_holidays=bool(parsed.get("holiday_confirmed")),
        )
    )

    if not slot:
        await send(
            "<p>Hi,</p><p>I wasn't able to find a time that works for everyone. "
            "Could you suggest a few times?</p>" + SIGNOFF
        )
        return

    start_dt, end_dt, matched = slot
    logger.info(f"Chose slot {start_dt.isoformat()} ({tz_name}) | matched request: {matched}")

    # Step 6: Meeting title
    meeting_title = extracted.get("meeting_title") or await suggest_meeting_title(
        parsed["subject"], parsed["body"]
    )

    # Step 7: Create Google Calendar event (tagged with this email thread)
    event = _build_google_event(meeting_title, start_dt, end_dt, attendees, tz_name, parsed.get("thread_id"))
    created = await loop.run_in_executor(
        None, lambda: client.create_event(parsed["from"], event)
    )
    logger.info(f"Event created: {created.get('id')} — {meeting_title}")

    # Step 8: Confirmation reply (mention it if we couldn't honour the request)
    note = ""
    if (req_dates or req_times) and not matched:
        note = _not_matched_note(req_dates, req_times)

    reply_html = await draft_confirmation_email(
        meeting_title=meeting_title,
        start_time=start_dt.strftime("%A, %B %-d at %-I:%M %p"),
        end_time=end_dt.strftime("%-I:%M %p"),
        attendees=attendees,
        timezone=start_dt.tzname() or tz_name,
        original_email=parsed,
        note=note,
    )
    reply_html += availability_footer(sender, diag.get("unreadable", []))
    await send(reply_html)


# ── Reschedule / cancel ───────────────────────────────────────────────────────

async def _handle_existing_meeting(client, parsed, extracted, intent, sender, user_prefs,
                                   tz_name, tz, req_tz, send, loop):
    found, how = await loop.run_in_executor(
        None, lambda: _find_events(client, parsed.get("thread_id"), sender)
    )

    if not found:
        await send(
            "<p>Hi,</p><p>I couldn't find an upcoming meeting that I scheduled for you. "
            "If you'd like a new one, just tell me when.</p>" + SIGNOFF
        )
        return

    if len(found) > 1:
        # Several upcoming meetings and no way to tell which one is meant
        items = "".join(
            f"<li>{html_lib.escape(e.get('summary') or 'Meeting')} — {_describe_when(_event_times(e)[0], tz)}</li>"
            for e in found[:5]
        )
        verb = "cancel" if intent == "cancel" else "move"
        await send(
            f"<p>Hi,</p><p>You have a few upcoming meetings with me, so I'm not sure which one to {verb}:</p>"
            f"<ul>{items}</ul>"
            f"<p>Please reply to the confirmation email for the meeting you mean and I'll take care of it.</p>"
            + SIGNOFF
        )
        return

    event = found[0]
    title = event.get("summary") or "Meeting"
    old_start, old_end = _event_times(event)
    old_when = _describe_when(old_start, tz)
    cal = client._calendar_oauth

    # ── Cancel ──
    if intent == "cancel":
        await loop.run_in_executor(
            None,
            lambda: cal.events().delete(
                calendarId="primary", eventId=event["id"], sendUpdates="all"
            ).execute()
        )
        logger.info(f"Event cancelled: {event['id']} — {title}")
        await send(
            f"<p>Hi,</p><p>I've cancelled <strong>{html_lib.escape(title)}</strong> ({old_when}). "
            "Cancellation notices have been sent to all attendees.</p>" + SIGNOFF
        )
        return

    # ── Reschedule ──
    attendees = sorted({
        a["email"].lower() for a in event.get("attendees", [])
        if a.get("email") and not a.get("self") and not a.get("resource")
        and a["email"].lower() != client.assistant_email.lower()
    })
    old_duration = int((old_end - old_start).total_seconds() // 60)
    duration = extracted.get("duration_minutes") or old_duration

    earliest, window_end, req_dates, req_times = _build_window(tz, extracted, user_prefs)

    diag = {}
    slot = await loop.run_in_executor(
        None,
        lambda: _find_free_slot(
            client, attendees, tz, req_tz, user_prefs,
            req_dates, req_times, duration, earliest, window_end,
            ignore_interval=(old_start, old_end), skip_start=old_start,
            diagnostics=diag, allow_holidays=bool(parsed.get("holiday_confirmed")),
        )
    )

    if not slot:
        await send(
            f"<p>Hi,</p><p>I couldn't find a new time for <strong>{html_lib.escape(title)}</strong> "
            f"that works for everyone, so it's still on for {old_when}. "
            "Could you suggest a few other times?</p>" + SIGNOFF
        )
        return

    start_dt, end_dt, matched = slot
    body = {
        "start": {"dateTime": start_dt.isoformat(), "timeZone": tz_name},
        "end":   {"dateTime": end_dt.isoformat(),   "timeZone": tz_name},
    }
    await loop.run_in_executor(
        None,
        lambda: cal.events().patch(
            calendarId="primary", eventId=event["id"], body=body, sendUpdates="all"
        ).execute()
    )
    logger.info(f"Event moved: {event['id']} — {title} | {old_start.isoformat()} -> {start_dt.isoformat()}")

    notes = [f"This replaces the earlier time ({old_when})."]
    if (req_dates or req_times) and not matched:
        notes.append(_not_matched_note(req_dates, req_times))

    reply_html = await draft_confirmation_email(
        meeting_title=title,
        start_time=start_dt.strftime("%A, %B %-d at %-I:%M %p"),
        end_time=end_dt.strftime("%-I:%M %p"),
        attendees=attendees,
        timezone=start_dt.tzname() or tz_name,
        original_email=parsed,
        note=" ".join(notes),
    )
    reply_html += availability_footer(sender, diag.get("unreadable", []))
    await send(reply_html)


def _find_events(client: GmailClient, thread_id: str, sender: str):
    """
    Find the upcoming meeting(s) the sender is asking about.
    Returns (events, how):
      - ("thread")   one event created from this email thread
      - ("attendee") every upcoming event the sender is invited to, soonest first
    The sender must be an attendee, so people can only touch their own meetings.
    """
    cal = client._calendar_oauth
    now = datetime.now(dt_timezone.utc)

    def listing(**extra):
        resp = cal.events().list(
            calendarId="primary",
            timeMin=now.isoformat(),
            singleEvents=True,
            orderBy="startTime",
            maxResults=50,
            **extra,
        ).execute()
        return [
            e for e in resp.get("items", [])
            if e.get("status") != "cancelled"
            and "dateTime" in e.get("start", {})
            and _has_attendee(e, sender)
        ]

    if thread_id:
        by_thread = listing(privateExtendedProperty=f"threadId={thread_id}")
        if by_thread:
            return by_thread[:1], "thread"

    upcoming = listing(timeMax=(now + timedelta(days=EVENT_LOOKUP_DAYS)).isoformat())
    return upcoming, "attendee"


def _has_attendee(event: dict, email: str) -> bool:
    email = email.lower()
    return any((a.get("email") or "").lower() == email for a in event.get("attendees", []))


def _event_times(event: dict):
    def parse(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parse(event["start"]["dateTime"]), parse(event["end"]["dateTime"])


def _describe_when(dt: datetime, tz) -> str:
    return dt.astimezone(tz).strftime("%A, %B %-d at %-I:%M %p %Z")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _build_window(tz, extracted: dict, user_prefs: dict):
    """Returns (earliest, window_end, req_dates, req_times), all in the user's timezone."""
    urgency = extracted.get("urgency", "flexible")
    min_notice = timedelta(hours=user_prefs.get("min_notice_hours", 1))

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

    req_dates = _parse_dates(extracted.get("preferred_dates"), now.date())
    req_times = _parse_times(extracted.get("preferred_times"))
    if req_dates:
        window_end = max(
            window_end,
            datetime.combine(req_dates[-1] + timedelta(days=1), time(0, 0), tzinfo=tz),
        )
    return earliest, window_end, req_dates, req_times


def _not_matched_note(req_dates: list, req_times: list) -> str:
    return (
        f"The requested time ({_describe_request(req_dates, req_times)}) wasn't available "
        "for everyone, so this is the closest open time."
    )


def _load_zone(name):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def _local_tz_name(client: GmailClient, user_prefs: dict, sender: str):
    """The user's timezone name from saved preferences or their calendar (None if unknown)."""
    name = (user_prefs or {}).get("timezone")
    if _load_zone(name):
        return name
    try:
        cal = client._calendar or client._calendar_oauth
        cal_name = cal.calendars().get(calendarId=sender).execute().get("timeZone")
        if _load_zone(cal_name):
            return cal_name
    except Exception as e:
        logger.info(f"Could not read calendar timezone for {sender}: {e}")
    return None


def _resolve_timezones(client: GmailClient, extracted: dict, user_prefs: dict, sender: str):
    """Returns (tz_name, tz, req_tz). See _resolve_timezones_ex."""
    return _resolve_timezones_ex(client, extracted, user_prefs, sender)[:3]


def _resolve_timezones_ex(client: GmailClient, extracted: dict, user_prefs: dict, sender: str):
    """
    Returns (tz_name, tz, req_tz, known).

    tz     — the user's own timezone, used for working hours and the confirmation.
             Order: saved preference, the sender's Google Calendar timezone,
             the timezone named in the email, then UTC.
    req_tz — the timezone the sender's requested times are in (the one named in
             the email, otherwise the same as tz).
    known  — False when nothing told us the timezone and UTC is only a placeholder.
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

    known = True
    if not tz:
        tz, name, known = ZoneInfo("UTC"), "UTC", False

    return name, tz, (email_tz or tz), known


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


def _subtract(busy: tuple, ignore: tuple) -> list:
    """Remove the `ignore` interval from a busy interval (may leave 0, 1 or 2 pieces)."""
    b_start, b_end = busy
    i_start, i_end = ignore
    if i_end <= b_start or i_start >= b_end:
        return [busy]
    pieces = []
    if b_start < i_start:
        pieces.append((b_start, i_start))
    if b_end > i_end:
        pieces.append((i_end, b_end))
    return pieces


def _find_free_slot(client: GmailClient, attendees: list, tz, req_tz, prefs: dict,
                    req_dates: list, req_times: list, duration_minutes: int,
                    earliest: datetime, window_end: datetime,
                    ignore_interval=None, skip_start=None, diagnostics=None,
                    allow_holidays=False):
    """
    Returns (start, end, matched_request) or None.

    Candidates are tried in priority order:
      1. the requested date AND time
      2. the requested date at any time inside working hours
      3. the requested time on any day
      4. any working-hours slot in the search window
    Working hours, blocked days, minimum notice and everyone's busy times are
    always enforced, even for a requested time.

    When moving an existing meeting, `ignore_interval` is the meeting's current
    time (so it doesn't block itself) and `skip_start` is its current start
    (so it never "moves" to the same time).

    Busy times come from each person's own connected calendar when they have one,
    otherwise from calendars shared with the service account. If `diagnostics` is
    a dict, it gets an "unreadable" list: people whose calendar could not be seen.
    """
    prefs = prefs or {}
    work_start = _parse_hhmm(prefs.get("work_start"), time(9, 0))
    work_end = _parse_hhmm(prefs.get("work_end"), time(17, 0))
    no_days = {d.lower() for d in (prefs.get("no_days") or [])}
    delta = timedelta(minutes=duration_minutes)
    has_request = bool(req_dates or req_times)

    busy_intervals, unreadable = get_busy_intervals(
        client,
        attendees,
        earliest.astimezone(dt_timezone.utc).isoformat(),
        window_end.astimezone(dt_timezone.utc).isoformat(),
    )
    if diagnostics is not None:
        diagnostics["unreadable"] = unreadable
    if ignore_interval:
        busy_intervals = [piece for b in busy_intervals for piece in _subtract(b, ignore_interval)]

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
        if skip_start is not None and start == skip_start:
            continue
        if start < earliest or end > window_end:
            continue
        if start.date() != end.date():
            continue
        if start.time() < work_start or end.time() > work_end:
            continue
        if start.weekday() >= 5 or DAY_NAMES[start.weekday()] in no_days:
            continue
        if not allow_holidays and holiday_on(start.date(), getattr(tz, "key", None)):
            continue
        if any(start < b_end and end > b_start for b_start, b_end in busy_intervals):
            continue
        return start, end, matched

    return None


def _build_google_event(title: str, start: datetime, end: datetime, attendees: list,
                        tz_name: str, thread_id: str = None) -> dict:
    event = {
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
    if thread_id:
        # Lets a later reply in this thread find (and move or cancel) this meeting
        event["extendedProperties"] = {"private": {"threadId": thread_id}}
    return event