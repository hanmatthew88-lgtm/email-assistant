"""
Claude API integration — extracts scheduling intent and details from emails.
"""

import os
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import anthropic

logger = logging.getLogger(__name__)

client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


SYSTEM_PROMPT = """You are a scheduling assistant that reads emails and extracts meeting details.
Extract information as JSON. Be precise. If something is not mentioned, use null.
Today's date is provided in each request."""


EXTRACTION_PROMPT = """Extract scheduling details from this email.

Today's date: {today}

Upcoming days (use this list to turn weekday names into dates):
{calendar}

{preferences}

Email subject: {subject}
Email body: {body}

Return a JSON object with these fields:
{{
  "intent": "schedule" | "reschedule" | "cancel" | "update_preferences" | "view_preferences" | "connect_calendar" | "confirm" | "decline" | "none",
  "duration_minutes": number or null,
  "preferred_dates": ["YYYY-MM-DD"] or [],
  "preferred_times": ["HH:MM"] or [],
  "timezone": "America/New_York" or null,
  "meeting_title": "string or null",
  "urgency": "asap" | "this_week" | "next_week" | "flexible",
  "notes": "any other relevant context or null",
  "preferences": {{
    "work_start": "HH:MM or null",
    "work_end": "HH:MM or null",
    "timezone": "IANA timezone or null",
    "no_days": ["Monday", "Friday"] or null,
    "min_notice_hours": number or null,
    "preferred_times": ["morning", "afternoon"] or null,
    "default_duration": number or null,
    "notes": "any other preference or null"
  }}
}}

Field rules:
- preferred_dates: specific dates the sender proposes or asks for, as YYYY-MM-DD. Look the date
  up in the list of upcoming days above ("tomorrow" is the day marked tomorrow; "Thursday" is the
  first Thursday in the list after today, never a past date; "next Thursday" is the Thursday of
  the following week). Use [] if no specific day is requested.
- preferred_times: specific times of day the sender proposes, in 24-hour HH:MM
  ("2pm" is "14:00", "9 or 10am" is ["09:00", "10:00"]). Use [] if no time is requested.
- timezone: the IANA timezone the sender names for those times ("EST" or "Eastern" is
  "America/New_York", "PT" is "America/Los_Angeles"). Use null if no timezone is mentioned.

Use intent "schedule" only for a NEW meeting that does not exist yet.
Use intent "reschedule" when the sender wants to move, change, push back or pull forward a meeting
that already exists ("can we move this to Monday?", "push our call to 3pm", "I need a different
time", "can we do Friday instead?"). Any wording about moving or changing an existing meeting is
"reschedule", not "schedule". For reschedule, preferred_dates / preferred_times are the NEW time
being asked for.
Use intent "cancel" when the sender wants a meeting called off ("cancel this", "cancel our
meeting", "never mind, no need to meet", "we won't need the call").

Use intent "update_preferences" when the email is telling the assistant about the user's
scheduling preferences rather than requesting a specific meeting.
Also use "update_preferences" when the email is just an answer to a question about the sender's
timezone ("Eastern", "EST", "I'm in London", "Pacific time"). Set preferences.timezone to the matching
IANA name (America/New_York, America/Chicago, America/Denver, America/Los_Angeles, Europe/London, ...).
Use intent "confirm" when the email is only a short yes to a question the assistant asked ("yes",
"yes please book it", "that's fine, keep that day") and "decline" when it is only a short no ("no",
"let's not"). If the email also asks for a different day or time, use "schedule" instead.
Use intent "connect_calendar" when the sender asks for a link or help to connect, link, add or
disconnect their Google Calendar, even if the email mentions "permissions" or "access".
Use intent "view_preferences" ONLY when the user asks to see, check, or change their saved
preferences without stating the new values (e.g. "show my preferences", "what are my settings?").

Examples:
- "Please don't schedule me before 10am" → update_preferences
- "I don't take meetings on Fridays" → update_preferences
- "My timezone is Pacific time" → update_preferences
- "Eastern" → update_preferences, preferences.timezone "America/New_York"
- "I'm in London" → update_preferences, preferences.timezone "Europe/London"
- "Yes, book it" → confirm
- "No thanks" → decline
- "Can I have the link to connect my Google Calendar?" → connect_calendar
- "How do I give you access to my calendar?" → connect_calendar
- "Show my preferences" → view_preferences
- "Can I edit my scheduling settings?" → view_preferences
- "Can we meet next week?" → schedule, urgency next_week, preferred_dates [] and preferred_times []
- "Can we meet Thursday at 2pm ET?" → schedule, preferred_dates [the next Thursday],
  preferred_times ["14:00"], timezone "America/New_York"
- "Can we move this to Monday at 10am?" → reschedule, preferred_dates [the next Monday],
  preferred_times ["10:00"]
- "Something came up, can we push this to next week?" → reschedule, urgency next_week
- "Can we do Friday instead?" → reschedule, preferred_dates [the next Friday]
- "Please cancel this meeting" → cancel
- "Actually, we don't need to meet anymore" → cancel

For scheduling intents, the "preferences" field can be null.
For update_preferences, extract whatever preferences are mentioned.

Return only valid JSON, no explanation."""


PREFERENCES_CONFIRMATION_PROMPT = """Write a short, friendly email reply confirming that
scheduling preferences have been saved.

Preferences saved:
{preferences_summary}

The reply should:
- Be 2-3 sentences max
- Sound natural and confirm what was saved
- Let them know future meetings will follow these rules
- Sign off as "Scheduling Assistant"

Return only the HTML body of the email (use <p> tags)."""


def _local_now(tz_name: str = None) -> datetime:
    """The current time in the user's timezone (UTC if unknown or invalid)."""
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return datetime.now(timezone.utc)


def _calendar_table(now: datetime, days: int = 21) -> str:
    """One line per upcoming day, so weekday names never need date arithmetic."""
    lines = []
    for i in range(days):
        label = (now + timedelta(days=i)).strftime("%A, %B %d, %Y (%Y-%m-%d)")
        if i == 0:
            label += " - today"
        elif i == 1:
            label += " - tomorrow"
        lines.append(label)
    return "\n".join(lines)


async def extract_scheduling_intent(parsed_email: dict, user_prefs: dict = None,
                                    tz_name: str = None) -> dict:
    """
    Use Claude to extract structured scheduling information from a parsed email.
    Optionally inject user preferences into the prompt.
    `tz_name` is the user's timezone, so "today" and "Thursday" mean their local days.
    """
    from app.preferences_store import format_preferences_for_prompt

    now = _local_now(tz_name or (user_prefs or {}).get("timezone"))
    today = now.strftime("%A, %B %d, %Y")
    prefs_text = format_preferences_for_prompt(user_prefs or {})

    prompt = EXTRACTION_PROMPT.format(
        today=today,
        calendar=_calendar_table(now),
        preferences=prefs_text,
        subject=parsed_email.get("subject", ""),
        body=parsed_email.get("body", "")[:2000],
    )

    try:
        message = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=512,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )

        raw = message.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]

        extracted = json.loads(raw)
        logger.info(
            f"Extracted intent: {extracted.get('intent')} | duration: {extracted.get('duration_minutes')}min"
            f" | dates: {extracted.get('preferred_dates')} | times: {extracted.get('preferred_times')}"
        )
        return extracted

    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Claude response as JSON: {e}")
        return _default_extraction()
    except Exception as e:
        logger.error(f"Claude extraction failed: {e}", exc_info=True)
        return _default_extraction()


async def draft_confirmation_email(
    meeting_title: str,
    start_time: str,
    end_time: str,
    attendees: list[str],
    timezone: str,
    original_email: dict,
    note: str = "",
) -> str:
    extra = f"\n- Also mention, briefly and politely: {note}" if note else ""
    prompt = f"""Write a short, friendly email reply confirming a meeting was scheduled.

Meeting: {meeting_title}
Start: {start_time} ({timezone})
End: {end_time}
Attendees: {", ".join(attendees)}

The reply should:
- Be 2-3 sentences max (up to 4 if there is something extra to mention)
- Sound natural, not robotic
- Mention the meeting name and time
- Say calendar invites have been sent
- Sign off as "Scheduling Assistant"{extra}

Return only the HTML body of the email (use <p> tags)."""

    try:
        message = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip()
    except Exception as e:
        logger.error(f"Failed to draft confirmation email: {e}")
        note_html = f"<p>{note}</p>" if note else ""
        return (
            f"<p>Hi,</p>"
            f"<p>I've scheduled <strong>{meeting_title}</strong> for <strong>{start_time} ({timezone})</strong>. "
            f"Calendar invites have been sent to all attendees.</p>"
            f"{note_html}"
            f"<p>Thanks,<br>Scheduling Assistant</p>"
        )


async def draft_preferences_confirmation(prefs: dict) -> str:
    """Write a confirmation email for saved preferences."""
    summary = "\n".join(f"- {k}: {v}" for k, v in prefs.items() if v is not None)
    prompt = PREFERENCES_CONFIRMATION_PROMPT.format(preferences_summary=summary)
    try:
        message = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=256,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip()
    except Exception as e:
        logger.error(f"Failed to draft preferences confirmation: {e}")
        return "<p>Hi,</p><p>Your scheduling preferences have been saved. Future meetings will follow your rules.</p><p>Thanks,<br>Scheduling Assistant</p>"


async def suggest_meeting_title(email_subject: str, email_body: str) -> str:
    prompt = f"""Given this email, suggest a short, professional meeting title (5 words max).

Subject: {email_subject}
Body excerpt: {email_body[:500]}

Return only the meeting title, nothing else."""

    try:
        message = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=32,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip().strip('"')
    except Exception:
        return email_subject or "Meeting"


def _default_extraction() -> dict:
    return {
        "intent": "schedule",
        "duration_minutes": 30,
        "preferred_dates": [],
        "preferred_times": [],
        "timezone": None,
        "meeting_title": None,
        "urgency": "flexible",
        "notes": None,
        "preferences": None,
    }