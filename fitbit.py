"""
CalmLoop — Fitbit OAuth2 client and biometric fetcher.

Setup:
1. Create a Fitbit app at https://dev.fitbit.com/apps/new
   - OAuth 2.0 Application Type: Personal
   - Callback URL: http://localhost:8000/auth/fitbit/callback
2. Set FITBIT_CLIENT_ID and FITBIT_CLIENT_SECRET in your .env
3. Visit http://localhost:8000/auth/fitbit to connect your device
4. Call POST /sync/fitbit to pull live biometrics and run the agent
"""

import os
import json
import base64
from pathlib import Path

import httpx

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CLIENT_ID     = os.environ.get("FITBIT_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("FITBIT_CLIENT_SECRET", "")
REDIRECT_URI  = os.environ.get(
    "FITBIT_REDIRECT_URI",
    "http://localhost:8000/auth/fitbit/callback",
)

SCOPES     = "heartrate profile"
AUTH_URL   = "https://www.fitbit.com/oauth2/authorize"
TOKEN_URL  = "https://api.fitbit.com/oauth2/token"
API_BASE   = "https://api.fitbit.com"

# Token storage — simple JSON file, never committed (.gitignore)
TOKENS_FILE = Path(__file__).parent / ".fitbit_tokens.json"

# ---------------------------------------------------------------------------
# OAuth2 helpers
# ---------------------------------------------------------------------------

def get_auth_url() -> str:
    """Build the Fitbit authorization URL."""
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "expires_in": "604800",
    }
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"{AUTH_URL}?{query}"


def _basic_auth_header() -> str:
    raw = f"{CLIENT_ID}:{CLIENT_SECRET}".encode()
    return "Basic " + base64.b64encode(raw).decode()


async def exchange_code(code: str) -> dict:
    """Exchange an authorization code for access + refresh tokens."""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            TOKEN_URL,
            headers={
                "Authorization": _basic_auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
            },
        )
        resp.raise_for_status()
        return resp.json()


async def refresh_access_token(tokens: dict) -> dict:
    """Refresh an expired access token using the stored refresh token."""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            TOKEN_URL,
            headers={
                "Authorization": _basic_auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
            },
        )
        resp.raise_for_status()
        return resp.json()

# ---------------------------------------------------------------------------
# Token persistence
# ---------------------------------------------------------------------------

def load_tokens(user_id: str = "default") -> dict | None:
    if not TOKENS_FILE.exists():
        return None
    data = json.loads(TOKENS_FILE.read_text())
    return data.get(user_id)


def save_tokens(tokens: dict, user_id: str = "default") -> None:
    data: dict = {}
    if TOKENS_FILE.exists():
        data = json.loads(TOKENS_FILE.read_text())
    data[user_id] = tokens
    TOKENS_FILE.write_text(json.dumps(data, indent=2))

# ---------------------------------------------------------------------------
# Biometric fetching
# ---------------------------------------------------------------------------

async def fetch_biometrics(tokens: dict) -> dict:
    """
    Pull the latest heart rate and HRV from the Fitbit API.

    Returns a dict with keys that map directly to our BiometricPayload:
      heart_rate  — most recent intraday HR reading (bpm)
      hrv         — today's RMSSD (ms), if available on account tier
    """
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    biometrics: dict = {}

    async with httpx.AsyncClient() as client:
        # --- Heart rate (intraday, 1-min resolution) ---
        hr_resp = await client.get(
            f"{API_BASE}/1/user/-/activities/heart/date/today/1d/1min.json",
            headers=headers,
        )
        hr_resp.raise_for_status()
        hr_data = hr_resp.json()

        intraday = hr_data.get("activities-heart-intraday", {}).get("dataset", [])
        if intraday:
            biometrics["heart_rate"] = intraday[-1]["value"]

        activities_heart = hr_data.get("activities-heart", [])
        if activities_heart:
            resting = activities_heart[0].get("value", {}).get("restingHeartRate")
            if resting is not None:
                biometrics["resting_heart_rate"] = resting

        # --- HRV (today) — requires Fitbit Premium or compatible device ---
        hrv_resp = await client.get(
            f"{API_BASE}/1/user/-/hrv/date/today.json",
            headers=headers,
        )
        if hrv_resp.status_code == 200:
            hrv_items = hrv_resp.json().get("hrv", [])
            if hrv_items:
                rmssd = hrv_items[-1].get("value", {}).get("rmssd")
                if rmssd is not None:
                    biometrics["hrv"] = rmssd

    return biometrics
