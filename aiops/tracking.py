"""Telemetry for AI features: every AI call is recorded as an ``AIInteraction``.

Gemini calls are recorded automatically by ``clinic.gemini.generate_text()``
when it is given ``feature=`` (and ideally ``request=``). Answers produced
without Gemini, such as a rule-based reply or a guardrail refusal, should be
recorded with ``record()`` so the dashboard sees the whole picture:

    from aiops import tracking

    tracking.record(request, "patient_assistant", status="blocked",
                    guardrail="emergency", user_input=message, output=reply)

Privacy rules:
- Only short previews (300 chars) are stored, after ``redact()`` removes emails,
  phone numbers, MRNs, dates, and long digit runs (insurance or card numbers).
- System prompts and retrieved records are never stored, only their length.
- Recording must never break the page: failures are logged and swallowed.
"""

import hashlib
import logging
import re

logger = logging.getLogger("alderwick.ai")

PREVIEW_CHARS = 300

_REDACTIONS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"\bAFH\d{6}\b", re.IGNORECASE), "[mrn]"),
    (re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b"), "[date]"),
    (re.compile(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b"), "[date]"),
    # Long digit runs (insurance/member/card numbers) before phones, so they are not half-matched.
    (re.compile(r"\b[A-Z]{0,4}\d{7,}\b", re.IGNORECASE), "[number]"),
    (re.compile(r"(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b"), "[phone]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[ssn]"),
]


def redact(text):
    """Remove common identifiers from ``text`` and truncate it for storage."""
    if not text:
        return ""
    text = str(text)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    text = " ".join(text.split())
    if len(text) > PREVIEW_CHARS:
        text = text[: PREVIEW_CHARS - 1] + "…"
    return text


def hash_session(request):
    session = getattr(request, "session", None) if request is not None else None
    if session is None:
        return ""
    if not session.session_key:
        try:
            session.save()
        except Exception:  # sessions can't be created, e.g. in some tests
            return ""
    return hashlib.sha256(session.session_key.encode()).hexdigest()


def _role(request, user):
    if user is not None and getattr(user, "is_authenticated", False):
        return getattr(user, "role", "") or "unknown"
    return "anonymous"


def record(
    request,
    feature,
    *,
    status="success",
    user_input="",
    output="",
    model="",
    latency_ms=None,
    input_tokens=None,
    output_tokens=None,
    error_type="",
    guardrail="",
    data_scope="",
    prompt_chars=None,
    user=None,
    sensitive=False,
    **metadata,
):
    """Store one AI interaction and return it (or ``None`` if storing failed)."""
    from .models import AIInteraction

    try:
        if user is None and request is not None:
            user = getattr(request, "user", None)
        authed = user is not None and getattr(user, "is_authenticated", False)
        interaction = AIInteraction.objects.create(
            feature=(feature or "unlabeled")[:60],
            user=user if authed else None,
            role=_role(request, user),
            session_hash=hash_session(request),
            request_id=getattr(request, "request_id", "") if request is not None else "",
            model=model or "",
            status=status,
            error_type=(error_type or "")[:120],
            guardrail=(guardrail or "")[:60],
            data_scope=(data_scope or "")[:40],
            latency_ms=latency_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            prompt_chars=prompt_chars if prompt_chars is not None else len(user_input or ""),
            response_chars=len(output or ""),
            input_preview="" if sensitive else redact(user_input),
            output_preview="" if sensitive else redact(output),
            metadata=metadata,
        )
    except Exception:
        logger.exception("ai_tracking_failed feature=%s", feature)
        return None
    if request is not None:
        request.ai_interaction = interaction
    logger.info(
        "ai_interaction id=%s feature=%s status=%s role=%s latency_ms=%s",
        interaction.pk, interaction.feature, interaction.status, interaction.role, latency_ms,
    )
    return interaction


def usage_tokens(response):
    """Pull (input_tokens, output_tokens) from a google-genai response, if present."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None, None
    return getattr(usage, "prompt_token_count", None), getattr(usage, "candidates_token_count", None)
