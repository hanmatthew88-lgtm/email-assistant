"""
Per-user scheduling preferences, stored as JSON on disk.
Each user's preferences are keyed by their email address.
"""

import json
import logging
import os

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("DATA_DIR", "/opt/render/project/src/data")
PREFS_FILE = os.path.join(DATA_DIR, "preferences.json")


def _load() -> dict:
    os.makedirs(os.path.dirname(PREFS_FILE), exist_ok=True)
    if not os.path.exists(PREFS_FILE):
        return {}
    try:
        with open(PREFS_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to load preferences: {e}")
        return {}


def _save(data: dict):
    os.makedirs(os.path.dirname(PREFS_FILE), exist_ok=True)
    with open(PREFS_FILE, "w") as f:
        json.dump(data, f, indent=2)


def get_preferences(email: str) -> dict:
    """Return preferences for a user, or empty dict if none set."""
    return _load().get(email.lower(), {})


def update_preferences(email: str, new_prefs: dict):
    """Merge new preferences into existing ones for a user."""
    all_prefs = _load()
    existing = all_prefs.get(email.lower(), {})
    existing.update({k: v for k, v in new_prefs.items() if v is not None})
    all_prefs[email.lower()] = existing
    _save(all_prefs)
    logger.info(f"Updated preferences for {email}: {existing}")


def format_preferences_for_prompt(prefs: dict) -> str:
    """Convert preferences dict into a human-readable string for Claude."""
    if not prefs:
        return ""
    lines = ["User scheduling preferences:"]
    if prefs.get("work_start"):
        lines.append(f"- Available from {prefs['work_start']} to {prefs.get('work_end', '17:00')} local time")
    if prefs.get("timezone"):
        lines.append(f"- Timezone: {prefs['timezone']}")
    if prefs.get("no_days"):
        lines.append(f"- Do not schedule on: {', '.join(prefs['no_days'])}")
    if prefs.get("min_notice_hours"):
        lines.append(f"- Minimum notice: {prefs['min_notice_hours']} hours")
    if prefs.get("preferred_times"):
        lines.append(f"- Preferred times: {', '.join(prefs['preferred_times'])}")
    if prefs.get("default_duration"):
        lines.append(f"- Default meeting length: {prefs['default_duration']} minutes")
    if prefs.get("notes"):
        lines.append(f"- Other: {prefs['notes']}")
    return "\n".join(lines)