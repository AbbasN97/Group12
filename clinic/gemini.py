"""The one place the application talks to Google's Gemini models.

Configuration comes from environment variables. In GitHub Codespaces, add them
as Codespaces secrets (GitHub > Settings > Codespaces > Secrets) and they are
set automatically in every Codespace for this repository:

    GEMINI_API_KEY             API key from your GCP project or Google AI Studio (required)
    GEMINI_MODEL               model ID to use (optional, defaults to DEFAULT_MODEL)
    GOOGLE_GENAI_USE_VERTEXAI  "true" sends requests to Vertex AI (aiplatform.googleapis.com),
                               which is what GCP project keys need; the Codespace sets this.
                               Unset or "false" sends them to the AI Studio endpoint
                               (generativelanguage.googleapis.com), for AI Studio keys.

Example, from any view or service:

    from clinic import gemini

    try:
        summary = gemini.generate_text(
            f"Summarize this policy for a patient in two sentences:\\n\\n{policy.body}",
            system_instruction="You are a helpful assistant for Alderwick Family Health.",
        )
    except gemini.GeminiError as exc:
        summary = None  # show a friendly message instead of crashing the page

Prompts and replies are never written to the logs, only the model name and timing.

Monitoring: pass ``feature=`` (a slug from aiops/features.py) and ``request=`` and
the call is recorded for the AI operations dashboard (latency, tokens, outcome).
Pass ``user_input=`` with just what the user typed so the dashboard can show a
redacted preview; the full prompt, which may contain records, is never stored.

    reply = gemini.generate_text(prompt, system_instruction=system,
                                 feature="patient_assistant", request=request,
                                 user_input=message, data_scope="public")
    interaction = request.ai_interaction   # e.g. to return its id for feedback
"""

import logging
import os
import time

from google import genai
from google.genai import types

DEFAULT_MODEL = "gemini-3.5-flash-lite"

logger = logging.getLogger("alderwick.ai")


class GeminiError(Exception):
    """Gemini is not configured or the request failed."""


def api_key():
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""


def model_name():
    return os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL


def uses_vertex_ai():
    return os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").lower() in ("1", "true")


def get_client():
    key = api_key()
    if not key:
        raise GeminiError(
            "GEMINI_API_KEY is not set. Add it as a GitHub Codespaces secret, then rebuild or restart the Codespace."
        )
    return genai.Client(api_key=key, vertexai=uses_vertex_ai())


def generate_text(
    prompt,
    *,
    system_instruction=None,
    model=None,
    feature=None,
    request=None,
    user_input=None,
    data_scope="",
    sensitive=False,
    **metadata,
):
    """Send a text prompt to Gemini and return the reply as a string.

    With ``feature`` set, the call (success or failure) is recorded as an
    ``aiops.AIInteraction``. Without it, nothing is recorded, as before.
    """
    model = model or model_name()
    config = types.GenerateContentConfig(system_instruction=system_instruction) if system_instruction else None

    def track(**fields):
        if not feature:
            return
        from aiops import tracking

        tracking.record(
            request,
            feature,
            model=model,
            user_input=user_input or "",
            data_scope=data_scope,
            prompt_chars=len(prompt or "") + len(system_instruction or ""),
            sensitive=sensitive,
            **fields,
            **metadata,
        )

    started = time.monotonic()
    try:
        client = get_client()
        response = client.models.generate_content(model=model, contents=prompt, config=config)
    except GeminiError as exc:
        track(status="error", error_type="NotConfigured", latency_ms=0.0, output="")
        raise
    except Exception as exc:
        duration = (time.monotonic() - started) * 1000
        logger.warning(
            "gemini_failed model=%s duration_ms=%.1f error=%s",
            model,
            duration,
            type(exc).__name__,
        )
        track(status="error", error_type=type(exc).__name__, latency_ms=round(duration, 1))
        message = f"{type(exc).__name__}: {exc}"
        if "API_KEY_SERVICE_BLOCKED" in message:
            message = (
                "This key is not allowed to call the endpoint the request went to. GCP keys need "
                "GOOGLE_GENAI_USE_VERTEXAI=true; AI Studio keys need it unset.\n\n" + message
            )
        raise GeminiError(message) from exc
    duration = (time.monotonic() - started) * 1000
    logger.info("gemini_call model=%s duration_ms=%.1f", model, duration)
    text = response.text or ""
    usage = getattr(response, "usage_metadata", None)
    track(
        status="success",
        latency_ms=round(duration, 1),
        input_tokens=getattr(usage, "prompt_token_count", None) if usage else None,
        output_tokens=getattr(usage, "candidates_token_count", None) if usage else None,
        output=text,
    )
    return text
