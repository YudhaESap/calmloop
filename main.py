import opik

@opik.track
def calmloop_agent(user_input: dict):
    summary = "User reported moderate stress and low energy."
    recommendation = "Try a 2-minute breathing exercise."
    explanation = "Low energy and stress suggest a calming, low-effort action."

    return {
        "inputs": user_input,
        "summary": summary,
        "recommendation": recommendation,
        "explanation": explanation,
        "disclaimer": "This is general wellness support, not medical advice."
    }

if __name__ == "__main__":
    result = calmloop_agent({
        "mood": "neutral",
        "energy": "low",
        "stress": "moderate",
        "sleep": "poor"
    })
    print(result)
