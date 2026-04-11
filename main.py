import os
import json
import anthropic
import opik
from opik import opik_context

_client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

with open(os.path.join(os.path.dirname(__file__), "agent_prompt.txt")) as f:
    _SYSTEM_PROMPT = f.read()


@opik.track(name="calmloop_agent", tags=["wellness", "v1"])
def calmloop_agent(user_input: dict) -> dict:
    """
    Calls Claude with the CalmLoop system prompt and returns a structured response.
    Claude returns JSON with: summary, suggestion, why, category.
    Tracked by Opik for observability.
    """
    lines = [f"{k.capitalize()}: {v}" for k, v in user_input.items()]
    user_message = "\n".join(lines)

    response = _client.messages.create(
        model="claude-opus-4-6",
        max_tokens=512,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )

    raw = response.content[0].text

    try:
        structured = json.loads(raw)
    except json.JSONDecodeError:
        # Fallback: wrap raw text so callers always get a consistent shape
        structured = {
            "summary": "Unable to parse structured response.",
            "suggestion": raw,
            "why": "",
            "category": "mindfulness",
        }

    # Capture trace ID so callers can link user feedback back to this trace
    trace_id = None
    try:
        trace_data = opik_context.get_current_trace_data()
        if trace_data:
            trace_id = trace_data.id
            # Attach rich metadata to the trace for dashboard filtering
            opik_context.update_current_trace(
                metadata={
                    "category": structured.get("category"),
                    "stress": user_input.get("stress"),
                    "mood": user_input.get("mood"),
                    "energy": user_input.get("energy"),
                    "sleep": user_input.get("sleep"),
                },
                tags=["wellness", "v1", structured.get("category", "unknown")],
            )
    except Exception:
        pass  # Opik is optional — never block the agent

    return {
        "inputs": user_input,
        **structured,
        "trace_id": trace_id,
        "disclaimer": "This is general wellness support, not medical advice.",
    }


if __name__ == "__main__":
    result = calmloop_agent({
        "mood": "neutral",
        "energy": "low",
        "stress": "moderate",
        "sleep": "poor",
    })
    print(result)
