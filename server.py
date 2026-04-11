"""
CalmLoop FastAPI Server

Endpoints:
  WS  /ws           — Biometric stream; triggers agent + streams response when stress detected
  POST /biometrics  — Wearable webhook; returns agent response as JSON
  POST /feedback    — Log user rating (👍/👎) back to Opik for a given trace
  GET  /health      — Health check
"""

import os
import json
import asyncio
from typing import Optional

import anthropic
import opik
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Security, HTTPException, Query, Depends
from fastapi.responses import RedirectResponse
from fastapi.security import APIKeyHeader
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx

from main import calmloop_agent
import fitbit as fitbit_client

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="CalmLoop API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_async_client = anthropic.AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

with open(os.path.join(os.path.dirname(__file__), "agent_prompt.txt")) as f:
    _SYSTEM_PROMPT = f.read()

# ---------------------------------------------------------------------------
# Auth — API key
# ---------------------------------------------------------------------------

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _valid_keys() -> set[str]:
    """Return the set of valid API keys from the environment.
    If CALMLOOP_API_KEYS is unset or empty, the server runs in open/dev mode."""
    raw = os.environ.get("CALMLOOP_API_KEYS", "")
    return {k.strip() for k in raw.split(",") if k.strip()}


async def require_api_key(api_key: str = Security(_api_key_header)) -> str:
    """FastAPI dependency for HTTP endpoints. Open in dev mode (no keys configured)."""
    keys = _valid_keys()
    if not keys:
        return "dev"   # dev mode — no auth
    if not api_key or api_key not in keys:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return api_key


def _check_ws_key(api_key: str) -> None:
    """Raise ValueError if the WebSocket API key is invalid."""
    keys = _valid_keys()
    if keys and api_key not in keys:
        raise ValueError("Unauthorized")


# ---------------------------------------------------------------------------
# Stress threshold logic
# ---------------------------------------------------------------------------

# Heart rate above threshold (bpm) → stressed
HR_HIGH = 90
# HRV below threshold (ms) → stressed (low HRV = high stress)
HRV_LOW = 40
# Qualitative stress labels that trigger intervention
STRESS_LABELS = {"high", "severe"}


def is_stressed(data: dict) -> bool:
    hr = data.get("heart_rate")
    hrv = data.get("hrv")
    label = str(data.get("stress", "")).lower()

    if hr is not None and hr > HR_HIGH:
        return True
    if hrv is not None and hrv < HRV_LOW:
        return True
    if label in STRESS_LABELS:
        return True
    return False


def biometric_message(data: dict) -> str:
    """Format biometric data into a natural-language prompt for Claude."""
    parts = []
    if data.get("heart_rate") is not None:
        parts.append(f"Heart rate: {data['heart_rate']} bpm")
    if data.get("hrv") is not None:
        parts.append(f"HRV: {data['hrv']} ms")
    for key in ("mood", "energy", "stress", "sleep"):
        if data.get(key):
            parts.append(f"{key.capitalize()}: {data[key]}")
    return "\n".join(parts)

# ---------------------------------------------------------------------------
# WebSocket endpoint — streaming agent responses
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, api_key: str = Query(default="")):
    try:
        _check_ws_key(api_key)
    except ValueError:
        await websocket.close(code=4001)
        return

    await websocket.accept()
    try:
        while True:
            raw = await websocket.receive_text()

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON"})
                continue

            if not is_stressed(data):
                await websocket.send_json({
                    "type": "status",
                    "stressed": False,
                    "message": "Biometrics within normal range. No intervention needed.",
                })
                continue

            await websocket.send_json({
                "type": "status",
                "stressed": True,
                "message": "Elevated stress detected — generating response...",
            })

            # Use the Opik-tracked agent (runs in thread to avoid blocking)
            user_input = {k: data[k] for k in ("mood", "energy", "stress", "sleep") if k in data}
            result = await asyncio.to_thread(calmloop_agent, user_input)

            await websocket.send_json({
                "type": "done",
                "summary":    result.get("summary", ""),
                "suggestion": result.get("suggestion", ""),
                "why":        result.get("why", ""),
                "category":   result.get("category", "mindfulness"),
                "trace_id":   result.get("trace_id"),
                "disclaimer": result.get("disclaimer", ""),
            })

    except WebSocketDisconnect:
        pass


# ---------------------------------------------------------------------------
# POST /biometrics — wearable webhook (non-streaming, Opik-tracked)
# ---------------------------------------------------------------------------

class BiometricPayload(BaseModel):
    heart_rate: Optional[float] = None
    hrv: Optional[float] = None
    mood: str = "neutral"
    energy: str = "moderate"
    stress: str = "low"
    sleep: str = "good"
    source: Optional[str] = None   # e.g. "apple_watch", "garmin"


@app.post("/biometrics")
async def receive_biometrics(payload: BiometricPayload, _key: str = Depends(require_api_key)):
    data = payload.model_dump()

    if not is_stressed(data):
        return {
            "stressed": False,
            "source": payload.source,
            "message": "Biometrics within normal range.",
            "agent_response": None,
        }

    # Run blocking calmloop_agent in a thread so we don't block the event loop
    user_input = {
        "mood": payload.mood,
        "energy": payload.energy,
        "stress": payload.stress,
        "sleep": payload.sleep,
    }
    result = await asyncio.to_thread(calmloop_agent, user_input)

    return {
        "stressed": True,
        "source": payload.source,
        "agent_response": result,
    }


# ---------------------------------------------------------------------------
# POST /feedback — log user rating to Opik
# ---------------------------------------------------------------------------

class FeedbackPayload(BaseModel):
    trace_id: str
    rating: int   # 1 = helpful, 0 = not helpful


@app.post("/feedback")
async def submit_feedback(payload: FeedbackPayload, _key: str = Depends(require_api_key)):
    """Record a 👍/👎 rating against the Opik trace for this response."""
    if payload.rating not in (0, 1):
        return {"ok": False, "error": "rating must be 0 or 1"}

    try:
        opik_client = opik.Opik()
        opik_client.log_traces_feedback_scores([{
            "id": payload.trace_id,
            "name": "user_helpful",
            "value": float(payload.rating),
        }])
        return {"ok": True}
    except Exception as exc:
        # Never surface Opik errors to the client
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Fitbit OAuth2 + sync
# ---------------------------------------------------------------------------

@app.get("/auth/fitbit")
async def fitbit_auth():
    """Redirect the user to Fitbit's OAuth2 consent page."""
    if not fitbit_client.CLIENT_ID:
        raise HTTPException(status_code=501, detail="FITBIT_CLIENT_ID not configured")
    return RedirectResponse(fitbit_client.get_auth_url())


@app.get("/auth/fitbit/callback")
async def fitbit_callback(code: str):
    """Handle the OAuth2 callback, exchange code for tokens, and save them."""
    try:
        tokens = await fitbit_client.exchange_code(code)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"Fitbit token exchange failed: {exc}")

    user_id = tokens.get("user_id", "default")
    fitbit_client.save_tokens(tokens, user_id)
    return {
        "ok": True,
        "user_id": user_id,
        "message": "Fitbit connected! You can now call POST /sync/fitbit to pull live biometrics.",
    }


@app.post("/sync/fitbit")
async def sync_fitbit(user_id: str = "default", _key: str = Depends(require_api_key)):
    """
    Pull the latest heart rate and HRV from Fitbit, run the stress check,
    and trigger the CalmLoop agent if elevated stress is detected.
    """
    tokens = fitbit_client.load_tokens(user_id)
    if not tokens:
        raise HTTPException(
            status_code=404,
            detail="No Fitbit tokens found for this user. Visit /auth/fitbit first.",
        )

    # Fetch — auto-refresh on 401
    try:
        biometrics = await fitbit_client.fetch_biometrics(tokens)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            try:
                tokens = await fitbit_client.refresh_access_token(tokens)
                fitbit_client.save_tokens(tokens, user_id)
                biometrics = await fitbit_client.fetch_biometrics(tokens)
            except httpx.HTTPStatusError as refresh_exc:
                raise HTTPException(status_code=502, detail=f"Fitbit refresh failed: {refresh_exc}")
        else:
            raise HTTPException(status_code=502, detail=f"Fitbit API error: {exc}")

    if not is_stressed(biometrics):
        return {
            "stressed": False,
            "biometrics": biometrics,
            "agent_response": None,
        }

    # Map Fitbit data → agent input (HR/HRV drive the stress flag;
    # qualitative fields default since Fitbit doesn't provide them)
    hr = biometrics.get("heart_rate", 0)
    user_input = {
        "mood":   "neutral",
        "energy": "low" if hr > HR_HIGH + 15 else "moderate",
        "stress": "severe" if hr > HR_HIGH + 20 else "high",
        "sleep":  "unknown",
    }
    result = await asyncio.to_thread(calmloop_agent, user_input)

    return {
        "stressed": True,
        "biometrics": biometrics,
        "agent_response": result,
    }


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok", "auth": "enabled" if _valid_keys() else "dev-mode"}


# ---------------------------------------------------------------------------
# Dev runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
