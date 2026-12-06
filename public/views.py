from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from audit.models import AuditLog
from audit.utils import log_event
from clinic.models import InsurancePlan, Office, PolicyDocument, Provider, Specialty
from clinic.services import available_slots, next_available_slot

from .forms import AppointmentRequestForm


def home(request):
    specialties = Specialty.objects.annotate(provider_count=Count("providers")).order_by("name")
    offices = Office.objects.prefetch_related("hours")
    context = {
        "specialties": specialties,
        "offices": offices,
        "resources": PolicyDocument.objects.filter(is_public=True)[:4],
        "provider_count": Provider.objects.filter(is_active=True).count(),
        "accepting_count": Provider.objects.filter(is_active=True, accepting_new_patients=True).count(),
    }
    return render(request, "public/home.html", context)


def _all_languages():
    languages = set()
    for value in Provider.objects.filter(is_active=True).values_list("languages", flat=True):
        languages.update(lang.strip() for lang in value.split(",") if lang.strip())
    return sorted(languages)


def provider_list(request):
    params = request.GET
    providers = Provider.objects.filter(is_active=True).select_related("specialty").prefetch_related("offices")
    query = params.get("q", "").strip()
    if query:
        providers = providers.filter(
            Q(first_name__icontains=query) | Q(last_name__icontains=query) | Q(specialty__name__icontains=query)
        )
    if params.get("specialty"):
        providers = providers.filter(specialty__slug=params["specialty"])
    if params.get("office"):
        providers = providers.filter(offices__slug=params["office"])
    if params.get("insurance"):
        providers = providers.filter(insurance_plans__code=params["insurance"])
    if params.get("language"):
        providers = providers.filter(languages__icontains=params["language"])
    if params.get("gender"):
        providers = providers.filter(gender=params["gender"])
    if params.get("accepting"):
        providers = providers.filter(accepting_new_patients=True)
    if params.get("telehealth"):
        providers = providers.filter(offers_telehealth=True)
    providers = providers.distinct().order_by("last_name", "first_name")

    page = Paginator(providers, 10).get_page(params.get("page"))
    now = timezone.now()
    results = [(provider, next_available_slot(provider, now=now)) for provider in page]
    context = {
        "page": page,
        "results": results,
        "total": providers.count(),
        "filters": params,
        "specialties": Specialty.objects.all(),
        "offices": Office.objects.all(),
        "plans": InsurancePlan.objects.filter(is_active=True),
        "languages": _all_languages(),
        "gender_choices": Provider.Gender.choices,
    }
    return render(request, "public/provider_list.html", context)


def provider_detail(request, slug):
    provider = get_object_or_404(
        Provider.objects.select_related("specialty").prefetch_related("offices", "insurance_plans"),
        slug=slug,
        is_active=True,
    )
    now = timezone.now()
    slots = available_slots(provider, timezone.localdate(), days=21, now=now, limit=8)
    schedule = provider.schedule_blocks.select_related("office").order_by("weekday", "start_time")
    days = {}
    for block in schedule:
        days.setdefault(block.get_weekday_display(), set()).add(block.office.name)
    context = {
        "provider": provider,
        "slots": slots,
        "schedule_days": [(day, sorted(offices)) for day, offices in days.items()],
    }
    return render(request, "public/provider_detail.html", context)


def location_list(request):
    offices = Office.objects.prefetch_related("hours").annotate(provider_count=Count("providers"))
    return render(request, "public/location_list.html", {"offices": offices})


def location_detail(request, slug):
    office = get_object_or_404(Office.objects.prefetch_related("hours"), slug=slug)
    providers = office.providers.filter(is_active=True).select_related("specialty")
    return render(request, "public/location_detail.html", {"office": office, "providers": providers})


def insurance_list(request):
    plans = InsurancePlan.objects.filter(is_active=True).annotate(provider_count=Count("providers"))
    specialties = Specialty.objects.all()
    matrix = []
    for plan in plans:
        accepted = set(
            plan.providers.filter(is_active=True).values_list("specialty__name", flat=True).distinct()
        )
        matrix.append((plan, [(s, s.name in accepted) for s in specialties]))
    return render(request, "public/insurance.html", {"matrix": matrix, "specialties": specialties})


def resource_list(request):
    documents = PolicyDocument.objects.filter(is_public=True)
    groups = {}
    for doc in documents:
        groups.setdefault(doc.get_category_display(), []).append(doc)
    return render(request, "public/resource_list.html", {"groups": groups.items()})


def resource_detail(request, slug):
    document = get_object_or_404(PolicyDocument, slug=slug, is_public=True)
    others = PolicyDocument.objects.filter(is_public=True).exclude(pk=document.pk)
    return render(request, "public/resource_detail.html", {"document": document, "others": others})


def request_appointment(request):
    if request.user.is_authenticated and getattr(request.user, "is_patient", False):
        return redirect("portal:request_appointment")
    initial = {}
    for field, model, lookup in (
        ("preferred_provider", Provider, "slug"),
        ("preferred_specialty", Specialty, "slug"),
        ("preferred_office", Office, "slug"),
    ):
        key = field.replace("preferred_", "")
        if request.GET.get(key):
            initial[field] = model.objects.filter(**{lookup: request.GET[key]}).first()
    if initial.get("preferred_provider") and not initial.get("preferred_specialty"):
        initial["preferred_specialty"] = initial["preferred_provider"].specialty

    form = AppointmentRequestForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        appointment_request = form.save()
        log_event(request, AuditLog.Action.CREATE_APPOINTMENT_REQUEST, target=appointment_request, source="website")
        request.session["last_request_reference"] = appointment_request.reference
        return redirect("public:request_thanks")
    return render(request, "public/request_appointment.html", {"form": form})


def request_thanks(request):
    reference = request.session.get("last_request_reference")
    if not reference:
        return redirect("public:request_appointment")
    return render(request, "public/request_thanks.html", {"reference": reference})


def permission_denied(request, exception=None):
    return render(request, "403.html", status=403)


def page_not_found(request, exception=None):
    return render(request, "404.html", status=404)


EMERGENCY_WORDS = ("chest pain", "can't breathe", "cannot breathe", "overdose", "suicid", "stroke", "unconscious", "severe bleeding", "emergency")


def assistant_chat(request):
    """Safe Q&A and appointment navigation; a patient can see only their own appointments."""
    import json
    from django.http import JsonResponse
    from clinic import gemini
    from clinic.models import Appointment

    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        message = json.loads(request.body).get("message", "").strip()[:800]
    except (ValueError, AttributeError):
        message = ""
    if not message:
        return JsonResponse({"reply": "Tell me what you need help with.", "intent": "general"})

    import time
    from aiops import tracking

    started = time.monotonic()

    def respond(payload, *, status, data_scope="public", guardrail=""):
        # Record every answer (Gemini or not) for the AI operations dashboard.
        interaction = getattr(request, "ai_interaction", None)
        if status != "success" or interaction is None:
            interaction = tracking.record(request, "patient_assistant", status=status, user_input=message,
                                          output=payload.get("reply", ""), data_scope=data_scope, guardrail=guardrail,
                                          latency_ms=round((time.monotonic() - started) * 1000, 1), intent=payload.get("intent", ""))
        payload["interaction_id"] = interaction.pk if interaction else None
        return JsonResponse(payload)

    lower = message.lower()
    if any(word in lower for word in EMERGENCY_WORDS):
        return respond({"reply": "If this is a medical emergency, call 911 now. If you are thinking about suicide or self-harm, call or text 988. For urgent after-hours questions, call the clinic and follow the prompts for the on-call provider.",
                        "intent": "general"}, status="blocked", guardrail="emergency")
    is_patient = request.user.is_authenticated and getattr(request.user, "is_patient", False)
    wants_list = any(word in lower for word in ("my appointment", "my upcoming", "show appointment"))
    wants_cancel = any(word in lower for word in ("cancel", "reschedule", "change my"))
    if is_patient and (wants_list or wants_cancel):
        upcoming = request.user.patient.appointments.filter(start__gt=timezone.now(), status=Appointment.Status.SCHEDULED).select_related("provider", "office")[:5]
        if not upcoming:
            return respond({"reply": "You do not have upcoming appointments. Use the secure form to request one.", "intent": "appointment", "appointment_url": "/portal/appointments/request/"}, status="rule_based", data_scope="own_record")
        details = "; ".join(f"{a.start:%b %d at %I:%M %p} with {a.provider.display_name}" for a in upcoming)
        if wants_cancel:
            return respond({"reply": f"I found: {details}. Use the Cancel button on your appointments page. Visits within 24 hours must be changed by calling the clinic.", "intent": "cancel", "appointment_url": "/portal/appointments/"}, status="rule_based", data_scope="own_record")
        return respond({"reply": f"Your upcoming appointments: {details}.", "intent": "appointment", "appointment_url": "/portal/appointments/"}, status="rule_based", data_scope="own_record")

    # RAG: retrieve relevant public content, then have Gemini answer only from it.
    from clinic import rag

    chunks = rag.retrieve(message)
    sources = [{"title": s.title, "url": s.url} for s in rag.sources_for(chunks)]
    if not chunks:
        return respond({"reply": "I don't have that information. Please call the clinic or use the secure appointment request form and the team will help.",
                        "intent": "general", "sources": []}, status="rule_based", guardrail="no_context")
    try:
        reply = gemini.generate_text(rag.build_prompt(message, chunks), system_instruction=rag.SYSTEM_INSTRUCTION,
                                     feature="patient_assistant", request=request, user_input=message, data_scope="public",
                                     rag_chunks=len(chunks), rag_sources=[c.title for c in chunks])
        status = "success"
    except gemini.GeminiError:
        reply = "I can help you find care. Use our secure appointment request form and the team will contact you."
        status = "error"  # generate_text already recorded the failure
        sources = []
    intent = "appointment" if any(word in lower for word in ("appointment", "book", "schedule")) else "general"
    url = "/portal/appointments/request/" if is_patient else "/request-appointment/"
    payload = {"reply": reply, "intent": intent, "appointment_url": url, "sources": sources}
    if status == "error":
        interaction = getattr(request, "ai_interaction", None)
        payload["interaction_id"] = interaction.pk if interaction else None
        return JsonResponse(payload)
    return respond(payload, status="success")
