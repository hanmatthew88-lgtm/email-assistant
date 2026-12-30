"""
Preferences UI — secured with signed, expiring links.
Users get a link by emailing the assistant "show my preferences".
"""

import logging
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from app.preferences_store import get_preferences, update_preferences
from app.preferences_auth import verify_token

logger = logging.getLogger(__name__)

router = APIRouter()

EXPIRED_PAGE = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Link expired</title></head>
<body style="font-family:-apple-system,sans-serif;max-width:480px;margin:80px auto;padding:0 16px;text-align:center;">
<h1 style="font-size:22px;">This link is invalid or has expired</h1>
<p style="color:#666;">Email your scheduling assistant "show my preferences" to get a new link.</p>
</body></html>"""


@router.get("/preferences", response_class=HTMLResponse)
async def preferences_page(token: str = "", saved: str = ""):
    email = verify_token(token) if token else None
    if not email:
        return HTMLResponse(EXPIRED_PAGE, status_code=403)

    prefs = get_preferences(email)
    email_val = escape(email, quote=True)
    token_val = escape(token, quote=True)
    work_start = escape(str(prefs.get("work_start", "09:00")), quote=True)
    work_end = escape(str(prefs.get("work_end", "17:00")), quote=True)
    timezone = escape(str(prefs.get("timezone", "") or ""), quote=True)
    no_days = prefs.get("no_days", []) or []
    min_notice = escape(str(prefs.get("min_notice_hours", "") or ""), quote=True)
    default_duration = escape(str(prefs.get("default_duration", "") or ""), quote=True)
    notes = escape(str(prefs.get("notes", "") or ""))

    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    day_checkboxes = ""
    for day in days:
        checked = "checked" if day in no_days else ""
        day_checkboxes += f"""
        <label class="day-label">
            <input type="checkbox" name="no_days" value="{day}" {checked}> {day}
        </label>"""

    saved_banner = '<div class="banner">Preferences saved.</div>' if saved else ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Scheduling Preferences</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: #f5f5f7;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 24px;
        }}
        .card {{
            background: white;
            border-radius: 16px;
            padding: 40px;
            max-width: 520px;
            width: 100%;
            box-shadow: 0 4px 24px rgba(0,0,0,0.08);
        }}
        h1 {{
            font-size: 22px;
            font-weight: 600;
            color: #1a1a1a;
            margin-bottom: 6px;
        }}
        .subtitle {{
            color: #666;
            font-size: 14px;
            margin-bottom: 32px;
        }}
        .field {{
            margin-bottom: 24px;
        }}
        label {{
            display: block;
            font-size: 13px;
            font-weight: 500;
            color: #444;
            margin-bottom: 8px;
        }}
        input[type="text"], input[type="email"], input[type="time"],
        input[type="number"], select, textarea {{
            width: 100%;
            padding: 10px 14px;
            border: 1px solid #ddd;
            border-radius: 8px;
            font-size: 14px;
            color: #1a1a1a;
            background: #fafafa;
            outline: none;
            transition: border 0.2s;
        }}
        input[readonly] {{
            background: #f0f0f0;
            color: #666;
        }}
        input:focus, select:focus, textarea:focus {{
            border-color: #0071e3;
            background: white;
        }}
        .time-row {{
            display: flex;
            gap: 12px;
        }}
        .time-row .field {{ flex: 1; margin-bottom: 0; }}
        .days-grid {{
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .day-label {{
            display: flex;
            align-items: center;
            gap: 6px;
            font-size: 13px;
            font-weight: 400;
            color: #333;
            cursor: pointer;
            padding: 6px 12px;
            border: 1px solid #ddd;
            border-radius: 20px;
            transition: all 0.15s;
        }}
        .day-label:hover {{ border-color: #0071e3; color: #0071e3; }}
        .day-label:has(input:checked) {{
            background: #0071e3;
            border-color: #0071e3;
            color: white;
        }}
        .day-label input {{ display: none; }}
        button[type="submit"] {{
            width: 100%;
            padding: 12px;
            background: #0071e3;
            color: white;
            border: none;
            border-radius: 8px;
            font-size: 15px;
            font-weight: 500;
            cursor: pointer;
            margin-top: 8px;
            transition: background 0.2s;
        }}
        button[type="submit"]:hover {{ background: #0062c4; }}
        .banner {{
            background: #e8f5e9;
            color: #2e7d32;
            padding: 12px 16px;
            border-radius: 8px;
            font-size: 14px;
            margin-bottom: 24px;
        }}
        .email-note {{
            font-size: 12px;
            color: #999;
            margin-top: 4px;
        }}
    </style>
</head>
<body>
    <div class="card">
        <h1>Scheduling Preferences</h1>
        <p class="subtitle">Your AI assistant will follow these rules when scheduling meetings.</p>
        {saved_banner}
        <form method="POST" action="/preferences">
            <input type="hidden" name="token" value="{token_val}">
            <div class="field">
                <label>Your Email</label>
                <input type="email" value="{email_val}" readonly>
                <p class="email-note">Preferences are saved to this address.</p>
            </div>
            <div class="field">
                <label>Working Hours</label>
                <div class="time-row">
                    <div class="field">
                        <label>From</label>
                        <input type="time" name="work_start" value="{work_start}">
                    </div>
                    <div class="field">
                        <label>To</label>
                        <input type="time" name="work_end" value="{work_end}">
                    </div>
                </div>
            </div>
            <div class="field">
                <label>Timezone</label>
                <input type="text" name="timezone" value="{timezone}" placeholder="e.g. America/New_York">
            </div>
            <div class="field">
                <label>Block these days</label>
                <div class="days-grid">
                    {day_checkboxes}
                </div>
            </div>
            <div class="field">
                <label>Minimum notice (hours)</label>
                <input type="number" name="min_notice_hours" value="{min_notice}" placeholder="e.g. 24" min="0">
            </div>
            <div class="field">
                <label>Default meeting length (minutes)</label>
                <input type="number" name="default_duration" value="{default_duration}" placeholder="e.g. 30" min="15">
            </div>
            <div class="field">
                <label>Other notes</label>
                <textarea name="notes" rows="2" placeholder="Anything else...">{notes}</textarea>
            </div>
            <button type="submit">Save Preferences</button>
        </form>
    </div>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.post("/preferences", response_class=HTMLResponse)
async def save_preferences(
    request: Request,
    token: str = Form(""),
    work_start: str = Form("09:00"),
    work_end: str = Form("17:00"),
    timezone: str = Form(""),
    min_notice_hours: str = Form(""),
    default_duration: str = Form(""),
    notes: str = Form(""),
):
    # The email comes only from the verified token, never from the form
    email = verify_token(token)
    if not email:
        return HTMLResponse(EXPIRED_PAGE, status_code=403)

    form_data = await request.form()
    no_days = list(form_data.getlist("no_days"))

    new_prefs = {
        "work_start": work_start or None,
        "work_end": work_end or None,
        "timezone": timezone or None,
        "no_days": no_days,
        "min_notice_hours": int(min_notice_hours) if min_notice_hours.strip().isdigit() else None,
        "default_duration": int(default_duration) if default_duration.strip().isdigit() else None,
        "notes": notes or None,
    }

    update_preferences(email, new_prefs)
    logger.info(f"Preferences updated via UI for {email}")

    return RedirectResponse(url=f"/preferences?token={quote(token)}&saved=1", status_code=303)


@router.get("/privacy", response_class=HTMLResponse)
async def privacy_policy():
    return HTMLResponse("""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Privacy Policy</title></head>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto;padding:0 16px;">
<h1>Privacy Policy</h1>
<p>This scheduling assistant only reads emails that it is sent or CC'd on. It does not access any other email in a user's inbox.</p>
<p>It uses calendar availability only to schedule meetings and stores scheduling preferences, such as working hours, blocked days and time zone, solely to apply them to future scheduling.</p>
<p><strong>Google Calendar (optional).</strong> If you choose to connect your calendar, we ask Google for one narrow permission: to see when you are free or busy. We cannot see event titles, descriptions, attendees or locations. We use this only to avoid booking over your existing commitments. Your connection is stored encrypted, and you can disconnect at any time using the link in our emails, which removes our access and deletes the stored connection. You can also remove our access at myaccount.google.com/permissions.</p>
<p>If we need to ask you a question before booking, such as your time zone, we keep your original request for up to 7 days so we can finish it when you reply. It is deleted as soon as it is used.</p>
<p>We do not sell or share this data with third parties, and we do not use it for advertising.</p>
<p>The use of information received from Google APIs adheres to the Google API Services User Data Policy, including the Limited Use requirements.</p>
</body></html>""")