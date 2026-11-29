import csv
import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import role_required
from accounts.models import User
from clinic import gemini

from . import metrics, tracking
from .features import FEATURES, feature_info
from .models import AIInteraction

ai_engineer_required = role_required(User.Role.AI_ENGINEER)


def _filters(request):
    range_key = request.GET.get("range", metrics.DEFAULT_RANGE)
    if range_key not in metrics.RANGES:
        range_key = metrics.DEFAULT_RANGE
    source = request.GET.get("source", "all")
    if source not in ("all", "live", "demo"):
        source = "all"
    return {"range": range_key, "feature": request.GET.get("feature", "").strip(), "source": source}


def _config_status():
    return {
        "key_configured": bool(gemini.api_key()),
        "model": gemini.model_name(),
        "endpoint": "Vertex AI" if gemini.uses_vertex_ai() else "Google AI Studio",
        "cost_rates": metrics.cost_rates(),
    }


@ai_engineer_required
def index(request):
    """AI operations dashboard: usage, quality, latency, cost, and guardrails of every AI feature."""
    f = _filters(request)
    qs = metrics.filter_interactions(f["range"], f["feature"], f["source"])
    data = metrics.dashboard(qs, f["range"])
    context = {
        "nav": "dashboard",
        "f": f,
        "d": data,
        "ranges": list(metrics.RANGES),
        "feature_choices": metrics.top_features_choices(),
        "registered_features": [feature_info(slug) for slug in FEATURES],
        "config": _config_status(),
        "thresholds": metrics.THRESHOLDS,
        "has_any_data": AIInteraction.objects.exists(),
        "demo_count": AIInteraction.objects.filter(is_synthetic=True).count(),
        "recent_errors": qs.filter(status=AIInteraction.Status.ERROR)[:5],
        "recent_negative": qs.filter(feedback=AIInteraction.Feedback.NOT_HELPFUL)[:5],
        "last_health_check": AIInteraction.objects.filter(feature="health_check").first(),
    }
    return render(request, "aiops/index.html", context)


@ai_engineer_required
def interaction_list(request):
    """Searchable log of individual AI interactions."""
    f = _filters(request)
    qs = metrics.filter_interactions(f["range"], f["feature"], f["source"]).select_related("user")
    status = request.GET.get("status", "")
    if status in AIInteraction.Status.values:
        qs = qs.filter(status=status)
    feedback = request.GET.get("feedback", "")
    if feedback == "helpful":
        qs = qs.filter(feedback=1)
    elif feedback == "not_helpful":
        qs = qs.filter(feedback=-1)
    elif feedback == "unrated":
        qs = qs.filter(feedback=None)
    role = request.GET.get("role", "")
    if role:
        qs = qs.filter(role=role)
    if request.GET.get("format") == "csv":
        return _csv(qs)
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    for item in page:
        item.info = feature_info(item.feature)
    context = {
        "nav": "log",
        "f": f,
        "page": page,
        "status": status,
        "feedback": feedback,
        "role": role,
        "ranges": list(metrics.RANGES),
        "status_choices": AIInteraction.Status.choices,
        "role_choices": sorted(set(AIInteraction.objects.values_list("role", flat=True))),
        "feature_choices": metrics.top_features_choices(),
    }
    return render(request, "aiops/interaction_list.html", context)


def _csv(qs):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="ai-interactions-{timezone.localdate():%Y%m%d}.csv"'
    writer = csv.writer(response)
    columns = [
        "id", "created_at", "feature", "role", "status", "model", "latency_ms", "input_tokens", "output_tokens",
        "guardrail", "data_scope", "error_type", "feedback", "is_synthetic", "input_preview", "output_preview",
    ]
    writer.writerow(columns)
    for row in qs.values_list(*columns).iterator():
        writer.writerow(row)
    return response


@ai_engineer_required
def interaction_detail(request, pk):
    interaction = get_object_or_404(AIInteraction.objects.select_related("user"), pk=pk)
    return render(request, "aiops/interaction_detail.html", {"nav": "log", "i": interaction, "info": feature_info(interaction.feature)})


@ai_engineer_required
@require_POST
def health_check(request):
    """Send a tiny prompt to Gemini so engineers can confirm the integration is live."""
    try:
        reply = gemini.generate_text(
            "Reply with the single word OK.",
            feature="health_check",
            request=request,
            user_input="Health check probe",
            data_scope="none",
        )
        interaction = getattr(request, "ai_interaction", None)
        latency = f" in {interaction.latency_ms / 1000:.2f}s" if interaction and interaction.latency_ms else ""
        messages.success(request, f"Gemini responded{latency}: “{reply.strip()[:60]}”")
    except gemini.GeminiError as exc:
        messages.error(request, f"Gemini health check failed: {str(exc)[:200]}")
    return redirect("aiops:index")


@require_POST
def feedback(request, pk):
    """Thumbs up / down on an AI answer, from the person who received it.

    Authorization is enforced here, not in the browser: the interaction must
    belong to the signed-in user, or (for visitors) to the same browser session.
    """
    interaction = get_object_or_404(AIInteraction, pk=pk)
    user = request.user
    owns = (
        (user.is_authenticated and interaction.user_id == user.pk)
        or (interaction.user_id is None and interaction.session_hash and interaction.session_hash == tracking.hash_session(request))
    )
    if not owns:
        return JsonResponse({"error": "Not allowed"}, status=403)
    try:
        value = json.loads(request.body or "{}").get("value")
    except (ValueError, AttributeError):
        value = None
    if value not in (1, -1):
        return JsonResponse({"error": "value must be 1 or -1"}, status=400)
    interaction.feedback = value
    interaction.feedback_at = timezone.now()
    interaction.save(update_fields=["feedback", "feedback_at"])
    return JsonResponse({"ok": True})
