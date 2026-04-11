"""
CalmLoop FastAPI Server

Endpoints:
  WS  /ws           — Biometric stream; triggers agent + streams response when stress detected
  POST /biometrics  — Wearable webhook; returns agent response as JSON
  GET  /health      — Health check
"""

import os
import json
import asyncio
from typing import Optional

import anthropic
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from main import calmloop_agent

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
async def websocket_endpoint(websocket: WebSocket):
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

            # Buffer the full response so we can parse structured JSON
            user_message = biometric_message(data)
            full_text = ""
            async with _async_client.messages.stream(
                model="claude-opus-4-6",
                max_tokens=512,
                system=_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_message}],
            ) as stream:
                async for text in stream.text_stream:
                    full_text += text

            try:
                structured = json.loads(full_text)
            except json.JSONDecodeError:
                structured = {
                    "summary": "Unable to parse structured response.",
                    "suggestion": full_text,
                    "why": "",
                    "category": "mindfulness",
                }

            await websocket.send_json({
                "type": "done",
                **structured,
                "disclaimer": "This is general wellness support, not medical advice.",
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
async def receive_biometrics(payload: BiometricPayload):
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
# Health check
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Dev runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
