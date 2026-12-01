"""
Generate OAuth2 token for Gmail + Calendar access.
Run locally: python3 scripts/generate_token.py
"""

import json
import os
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
]

CLIENT_SECRET_FILE = "client_secret.json"
TOKEN_OUTPUT_FILE = "token.json"


def main():
    creds = None

    if os.path.exists(TOKEN_OUTPUT_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_OUTPUT_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES)
            creds = flow.run_local_server(port=0)

        token_data = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "scopes": creds.scopes,
        }

        with open(TOKEN_OUTPUT_FILE, "w") as f:
            json.dump(token_data, f, indent=2)

        print(f"\nToken saved to {TOKEN_OUTPUT_FILE}")
        print("\nCopy this JSON into Render as GMAIL_TOKEN_JSON:\n")
        print(json.dumps(token_data))


if __name__ == "__main__":
    main()