def calmloop_agent(user_input):
    """
    Placeholder for CalmLoop agent logic.
    Intended to integrate with LLM + Comet/Opik logging.
    """
    return {
        "summary": "User reported moderate stress and low energy.",
        "recommendation": "Try a 2-minute breathing exercise.",
        "explanation": "Low energy and stress suggest a calming, low-effort action.",
        "disclaimer": "This is general wellness support, not medical advice."
    }

if __name__ == "__main__":
    print(calmloop_agent({}))
