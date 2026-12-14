"""
Claude API integration — extracts scheduling intent and details from emails.
"""

import os
import json
import logging
from datetime import datetime, timezone

import anthropic

logger = logging.getLogger(__name__)

client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


SYSTEM_PROMPT = """You are a scheduling assistant that reads emails and extracts meeting details.
Extract information as JSON. Be precise. If something is not mentioned, use null.
Today's date is provided in each request."""


EXTRACTION_PROMPT = """Extract scheduling details from this email.

Today's date: {today}

{preferences}

Email subject: {subject}
Email body: {body}

Return a JSON object with these fields:
{{
  "intent": "schedule" | "reschedule" | "cancel" | "update_preferences" | "view_preferences" | "none",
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

Use intent "update_preferences" when the email is telling the assistant about the user's
scheduling preferences rather than requesting a specific meeting.
Use intent "view_preferences" when the user asks to see, check, or change their saved
preferences without stating the new values (e.g. "show my preferences", "what are my settings?").

Examples:
- "Please don't schedule me before 10am" → update_preferences
- "I don't take meetings on Fridays" → update_preferences
- "My timezone is Pacific time" → update_preferences
- "Show my preferences" → view_preferences
- "Can I edit my scheduling settings?" → view_preferences
- "Can we meet next week?" → schedule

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


async def extract_scheduling_intent(parsed_email: dict, user_prefs: dict = None) -> dict:
    """
    Use Claude to extract structured scheduling information from a parsed email.
    Optionally inject user preferences into the prompt.
    """
    from app.preferences_store import format_preferences_for_prompt

    today = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")
    prefs_text = format_preferences_for_prompt(user_prefs or {})

    prompt = EXTRACTION_PROMPT.format(
        today=today,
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
        logger.info(f"Extracted intent: {extracted.get('intent')} | duration: {extracted.get('duration_minutes')}min")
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
) -> str:
    prompt = f"""Write a short, friendly email reply confirming a meeting was scheduled.

Meeting: {meeting_title}
Start: {start_time} ({timezone})
End: {end_time}
Attendees: {", ".join(attendees)}

The reply should:
- Be 2-3 sentences max
- Sound natural, not robotic
- Mention the meeting name and time
- Say calendar invites have been sent
- Sign off as "Scheduling Assistant"

Return only the HTML body of the email (use <p> tags)."""

    try:
        message = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=256,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip()
    except Exception as e:
        logger.error(f"Failed to draft confirmation email: {e}")
        return (
            f"<p>Hi,</p>"
            f"<p>I've scheduled <strong>{meeting_title}</strong> for <strong>{start_time} ({timezone})</strong>. "
            f"Calendar invites have been sent to all attendees.</p>"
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