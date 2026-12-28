"""
Lets a user connect their Google Calendar (free/busy only) with their own consent,
so the assistant can avoid double-booking them.

Flow:
  1. The assistant's reply contains a signed link:  /calendar/connect?token=...
  2. That redirects the user to Google's consent screen. The only calendar
     permission requested is calendar.freebusy: when they're busy, never event
     titles, guests, or anything from their mail.
  3. Google sends them back to /calendar/callback. We check the Google account is
     the one the link was made for, then store the refresh token, encrypted, on
     the persistent disk.
  4. fetch_busy() uses that token to ask Google when the person is busy.

Uses only the standard library for HTTP, so there is no extra HTTP dependency.
`cryptography` is imported lazily: if it is missing, this feature switches itself
off and scheduling carries on as before.

Environment variables:
  GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET   a *Web application* OAuth client
  TOKEN_ENCRYPTION_KEY    urlsafe-base64 32-byte key (encrypts stored tokens)
  PREFS_SECRET            already set; also signs the links in this module
  WEBHOOK_PUBLIC_URL      optional, defaults to https://assistant-ri2a.onrender.com
  DATA_DIR                where calendar_tokens.json lives (the persistent disk)
"""

import base64
import hashlib
import hmac
import html as html_lib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

logger = logging.getLogger(__name__)
router = APIRouter()

FREEBUSY_SCOPE = "https://www.googleapis.com/auth/calendar.freebusy"
SCOPES = f"openid email {FREEBUSY_SCOPE}"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"

CONNECT_LINK_MINUTES = 72 * 60
STATE_MINUTES = 15
DISCONNECT_LINK_MINUTES = 30 * 24 * 60

_lock = threading.Lock()
_access_cache = {}  # email -> (access_token, expires_at)


# ── Settings ──────────────────────────────────────────────────────────────────

def _base_url() -> str:
    return os.environ.get("WEBHOOK_PUBLIC_URL", "https://assistant-ri2a.onrender.com").rstrip("/")


def _redirect_uri() -> str:
    return f"{_base_url()}/calendar/callback"


def _client_id() -> str:
    return os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")


def _client_secret() -> str:
    return os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")


def _tokens_file() -> str:
    return os.path.join(os.environ.get("DATA_DIR", "/opt/render/project/src/data"), "calendar_tokens.json")


def _fernet():
    key = os.environ.get("TOKEN_ENCRYPTION_KEY", "")
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode())
    except Exception as e:
        logger.error(f"TOKEN_ENCRYPTION_KEY is invalid or cryptography is missing: {e}")
        return None


def is_configured() -> bool:
    """True when everything needed for calendar connections is in place."""
    return bool(
        _client_id() and _client_secret() and os.environ.get("PREFS_SECRET") and _fernet() is not None
    )


# ── Signed links (connect / state / disconnect) ───────────────────────────────

def _sign(payload: str) -> str:
    secret = os.environ.get("PREFS_SECRET", "")
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_link_token(email: str, purpose: str, ttl_minutes: int) -> str:
    payload = f"{purpose}|{email.lower()}|{int(time.time()) + ttl_minutes * 60}"
    encoded = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{encoded}.{_sign(payload)}"


def verify_link_token(token: str, purpose: str):
    """Returns the email the token was made for, or None if invalid, expired or for another purpose."""
    if not token or not os.environ.get("PREFS_SECRET"):
        return None
    try:
        encoded, signature = token.split(".", 1)
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        token_purpose, email, expires = payload.split("|")
        if not hmac.compare_digest(signature, _sign(payload)):
            return None
        if token_purpose != purpose or int(expires) < time.time():
            return None
        return email
    except Exception:
        return None


# ── Encrypted token storage ───────────────────────────────────────────────────

def _load_tokens() -> dict:
    try:
        with open(_tokens_file()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Could not read calendar tokens: {e}")
        return {}


def _save_tokens(tokens: dict):
    path = _tokens_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(tokens, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def save_refresh_token(email: str, refresh_token: str) -> bool:
    fernet = _fernet()
    if not fernet:
        return False
    with _lock:
        tokens = _load_tokens()
        tokens[email.lower()] = fernet.encrypt(refresh_token.encode()).decode()
        _save_tokens(tokens)
    return True


def get_refresh_token(email: str):
    fernet = _fernet()
    if not fernet:
        return None
    entry = _load_tokens().get(email.lower())
    if not entry:
        return None
    try:
        return fernet.decrypt(entry.encode()).decode()
    except Exception:
        logger.error(f"Could not decrypt stored calendar token for {email} (was the key changed?)")
        return None


def delete_refresh_token(email: str):
    with _lock:
        tokens = _load_tokens()
        if tokens.pop(email.lower(), None) is not None:
            _save_tokens(tokens)
    _access_cache.pop(email.lower(), None)


def is_connected(email: str) -> bool:
    return bool(get_refresh_token(email))


# ── Talking to Google ─────────────────────────────────────────────────────────

def _parse_json(raw: bytes) -> dict:
    try:
        return json.loads(raw.decode())
    except Exception:
        return {}


def _http(url: str, data: dict = None, json_body: dict = None, headers: dict = None, timeout: int = 15):
    """POST to Google. Returns (status_code, parsed_json). HTTP errors are returned, not raised."""
    headers = dict(headers or {})
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, _parse_json(response.read())
    except urllib.error.HTTPError as e:
        return e.code, _parse_json(e.read())


def _access_token(email: str):
    email = email.lower()
    cached = _access_cache.get(email)
    if cached and cached[1] > time.time() + 60:
        return cached[0]

    refresh = get_refresh_token(email)
    if not refresh:
        return None

    status, data = _http(TOKEN_URL, data={
        "client_id": _client_id(),
        "client_secret": _client_secret(),
        "refresh_token": refresh,
        "grant_type": "refresh_token",
    })
    if status == 200 and data.get("access_token"):
        _access_cache[email] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)))
        return data["access_token"]

    if data.get("error") == "invalid_grant":
        logger.info(f"{email} revoked calendar access — removing stored token")
        delete_refresh_token(email)
    else:
        logger.warning(f"Could not refresh calendar token for {email}: {status} {data.get('error')}")
    return None


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fetch_busy(email: str, start_iso: str, end_iso: str):
    """
    Busy intervals for a connected user, as a list of (start, end) datetimes.
    Returns None when the user isn't connected or Google couldn't answer.
    """
    if not is_configured():
        return None
    token = _access_token(email)
    if not token:
        return None

    status, data = _http(
        FREEBUSY_URL,
        json_body={"timeMin": start_iso, "timeMax": end_iso, "items": [{"id": "primary"}]},
        headers={"Authorization": f"Bearer {token}"},
    )
    calendar = (data.get("calendars") or {}).get("primary") if status == 200 else None
    if calendar is None or calendar.get("errors"):
        if status == 401:
            _access_cache.pop(email.lower(), None)
        logger.warning(f"Free/busy lookup failed for {email}: {status}")
        return None
    return [(_parse_time(p["start"]), _parse_time(p["end"])) for p in calendar.get("busy", [])]


def get_busy_intervals(client, emails: list, start_iso: str, end_iso: str):
    """
    Everyone's busy times in one list: (intervals, unreadable_emails).

    People who connected their own calendar are checked with their own permission.
    Everyone else is checked through the service account, which only works for
    calendars shared with it. `unreadable` lists the people whose calendar we
    could not see (so the reply can say so instead of assuming they're free).
    """
    intervals, unreadable, via_service = [], [], []

    for email in emails:
        own = fetch_busy(email, start_iso, end_iso)
        if own is None:
            via_service.append(email)
        else:
            intervals.extend(own)

    if via_service:
        response = client.find_free_slots(emails=via_service, start=start_iso, end=end_iso)
        calendars = response.get("calendars", {})
        for data in calendars.values():
            for period in data.get("busy", []):
                intervals.append((_parse_time(period["start"]), _parse_time(period["end"])))
        by_email = {key.lower(): data for key, data in calendars.items()}
        for email in via_service:
            data = by_email.get(email.lower())
            if data is None or data.get("errors"):
                unreadable.append(email)

    return intervals, unreadable


# ── Text added to the assistant's replies ─────────────────────────────────────

_FOOTER_STYLE = "font-size:13px;color:#555"


def connect_footer_html(email: str) -> str:
    if not is_configured():
        return ""
    token = make_link_token(email, "connect", CONNECT_LINK_MINUTES)
    link = f"{_base_url()}/calendar/connect?token={token}"
    return (
        f"<hr><p style='{_FOOTER_STYLE}'>I can't see your calendar yet, so I can't be sure you're free then. "
        f"<a href='{link}'>Connect your Google Calendar</a> and I'll check your availability before booking. "
        "I only ever see when you're busy, never event details, and you can disconnect any time.</p>"
    )


def connect_reply_html(email: str) -> str:
    """Reply for "send me the link to connect my calendar"."""
    signoff = "<p>Thanks,<br>Scheduling Assistant</p>"
    if not is_configured():
        return ("<p>Hi,</p><p>Calendar connecting isn't available just yet. "
                "I'll still book meetings, I just can't check your calendar first.</p>" + signoff)
    if is_connected(email):
        disconnect = (f"{_base_url()}/calendar/disconnect?token="
                      f"{make_link_token(email, 'disconnect', DISCONNECT_LINK_MINUTES)}")
        return ("<p>Hi,</p><p>Your Google Calendar is already connected, so I check when you're busy "
                "before booking. If you ever want to remove my access, "
                f"<a href='{disconnect}'>disconnect here</a>.</p>" + signoff)
    link = f"{_base_url()}/calendar/connect?token={make_link_token(email, 'connect', CONNECT_LINK_MINUTES)}"
    return ("<p>Hi,</p><p>Here's your link: "
            f"<a href='{link}'>Connect your Google Calendar</a> (valid for 3 days).</p>"
            "<p>I only see when you're busy, never event details, and you can disconnect any time.</p>" + signoff)


def availability_footer(sender: str, unreadable: list) -> str:
    """HTML to append to a reply: a connect link for the sender and a note about anyone else we couldn't check."""
    sender = sender.lower()
    html = ""
    if any(e.lower() == sender for e in unreadable):
        html += connect_footer_html(sender)
    others = [e for e in unreadable if e.lower() != sender]
    if others:
        names = ", ".join(html_lib.escape(e) for e in others)
        html += (
            f"<p style='{_FOOTER_STYLE}'>I couldn't check availability for {names}, "
            "so please make sure the time works for them.</p>"
        )
    return html


# ── Pages ─────────────────────────────────────────────────────────────────────

_PAGE_CSS = (
    "body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:480px;margin:12vh auto;"
    "padding:0 20px;color:#222;line-height:1.5}h1{font-size:22px}a{color:#1a56db}"
)


def _page(title: str, body_html: str, status: int = 200):
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html_lib.escape(title)}</title><style>{_PAGE_CSS}</style></head>"
        f"<body><h1>{html_lib.escape(title)}</h1>{body_html}</body></html>"
    )
    return HTMLResponse(content=doc, status_code=status)


def _email_from_id_token(id_token: str):
    """
    The verified email inside Google's id_token. The token comes straight from
    Google's token endpoint over TLS, so its signature doesn't need re-checking.
    """
    try:
        payload = id_token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if data.get("email_verified") not in (True, "true"):
            return None
        if data.get("aud") != _client_id():
            return None
        return (data.get("email") or "").lower() or None
    except Exception:
        return None


def _revoke(token: str):
    try:
        _http(REVOKE_URL, data={"token": token})
    except Exception as e:
        logger.info(f"Token revoke failed (ignored): {e}")


@router.get("/calendar/connect")
def calendar_connect(token: str = ""):
    email = verify_link_token(token, "connect")
    if not email:
        return _page("Link expired", "<p>This link is no longer valid. Email the assistant again and it will send a new one.</p>", 403)
    if not is_configured():
        return _page("Not available yet", "<p>Calendar connections aren't switched on yet. Please try again later.</p>", 503)

    params = {
        "client_id": _client_id(),
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "login_hint": email,
        "state": make_link_token(email, "state", STATE_MINUTES),
    }
    return RedirectResponse(AUTH_URL + "?" + urllib.parse.urlencode(params), status_code=302)


@router.get("/calendar/callback")
def calendar_callback(code: str = "", state: str = "", error: str = ""):
    email = verify_link_token(state, "state")
    if not email:
        return _page("Link expired", "<p>That sign-in took too long or isn't valid. Use the link in the assistant's email to start again.</p>", 400)
    if error or not code:
        return _page("Not connected", "<p>No problem, nothing was connected. You can use the link in the assistant's email whenever you're ready.</p>")

    status, data = _http(TOKEN_URL, data={
        "code": code,
        "client_id": _client_id(),
        "client_secret": _client_secret(),
        "redirect_uri": _redirect_uri(),
        "grant_type": "authorization_code",
    })
    if status != 200:
        logger.warning(f"Calendar code exchange failed: {status} {data.get('error')}")
        return _page("Something went wrong", "<p>I couldn't finish connecting. Please try the link again.</p>", 502)

    refresh = data.get("refresh_token")
    granted = (data.get("scope") or "").split()
    google_email = _email_from_id_token(data.get("id_token", ""))

    def reject(title, message, code_=403):
        _revoke(refresh or data.get("access_token", ""))
        return _page(title, message, code_)

    if google_email != email:
        return reject("Wrong Google account", "<p>You signed in with a different Google account than the one this link was sent to. Nothing was connected. Please try again with the right account.</p>")
    if FREEBUSY_SCOPE not in granted:
        return reject("Permission needed", "<p>I need permission to see when you're busy. Please try again and leave that box ticked.</p>")
    if not refresh:
        return reject("Something went wrong", "<p>Google didn't return what I needed. Please try the link again.</p>", 502)
    if not save_refresh_token(email, refresh):
        logger.error("Could not store calendar token (encryption key missing?)")
        return reject("Something went wrong", "<p>I couldn't save the connection. Please try again later.</p>", 503)

    _access_cache.pop(email, None)
    disconnect = f"{_base_url()}/calendar/disconnect?token={make_link_token(email, 'disconnect', DISCONNECT_LINK_MINUTES)}"
    return _page(
        "Calendar connected",
        "<p>Thanks! From now on I'll check when you're busy before booking anything. "
        "I only see busy and free times, never event details.</p>"
        f"<p><a href='{html_lib.escape(disconnect)}'>Disconnect my calendar</a></p>",
    )


@router.get("/calendar/disconnect")
def calendar_disconnect(token: str = ""):
    email = verify_link_token(token, "disconnect")
    if not email:
        return _page("Link expired", "<p>This link is no longer valid.</p>", 403)
    refresh = get_refresh_token(email)
    if refresh:
        _revoke(refresh)
    delete_refresh_token(email)
    return _page("Calendar disconnected", "<p>Done. I no longer have any access to your calendar.</p>")