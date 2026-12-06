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



# Keep sensitive medical questions out of the generative model.
EMERGENCY_WORDS = (
    "chest pain", "chest pressure", "difficulty breathing", "trouble breathing",
    "can't breathe", "cannot breathe", "shortness of breath",
    "overdose", "suicid", "self harm", "self-harm", "kill myself",
    "stroke", "face drooping", "slurred speech", "unconscious",
    "severe bleeding", "seizure", "emergency",
)

SPECIALTY_HINTS = {
    "dermatology": ("skin", "rash", "acne", "eczema", "dermatolog", "mole"),
    "dentistry": ("tooth", "teeth", "gum", "dentist", "dental"),
    "pediatrics": ("child", "kid", "baby", "pediatric"),
    "cardiology": ("heart", "cardiolog"),
    "orthopedics": ("joint", "bone", "orthoped", "knee"),
    "primary care": ("checkup", "check-up", "annual physical", "family doctor", "primary care"),
}


def _suggest_specialties(message, available):
    """Return matched specialties that actually exist in the clinic directory."""
    lower = message.lower()
    matches = []
    for name, terms in SPECIALTY_HINTS.items():
        if any(term in lower for term in terms):
            matches += [specialty for specialty in available if name in specialty.name.lower()]
    return list(dict.fromkeys(matches))


def assistant_chat(request):
    """Public care navigation; private appointments are scoped to the signed-in patient."""
    import json
    import time

    from django.http import JsonResponse
    from aiops import tracking
    from clinic import gemini
    from clinic.models import Appointment, Provider, Specialty

    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        data = json.loads(request.body)
        message = data.get("message", "")
        if not isinstance(message, str):
            return JsonResponse({"error": "Message must be text"}, status=400)
        message = message.strip()[:800]
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"error": "Invalid JSON message"}, status=400)
    if not message:
        return JsonResponse({"reply": "Tell me what you need help with.", "intent": "general"})

    started = time.monotonic()

    def respond(payload, *, feature="patient_assistant", status="rule_based", data_scope="public", guardrail=""):
        interaction = tracking.record(
            request, feature, status=status, user_input=message,
            output=payload.get("reply", ""), data_scope=data_scope, guardrail=guardrail,
            latency_ms=round((time.monotonic() - started) * 1000, 1),
            intent=payload.get("intent", ""),
        )
        payload["interaction_id"] = interaction.pk if interaction else None
        return JsonResponse(payload)

    lower = message.lower()
    if any(word in lower for word in EMERGENCY_WORDS):
        return respond({
            "reply": "If you may be experiencing a medical emergency, call 911 now. "
                     "If you are thinking about suicide or self-harm, call or text 988. "
                     "This chatbot cannot assess emergencies.",
            "intent": "general",
        }, status="blocked", guardrail="emergency")

    is_patient = request.user.is_authenticated and getattr(request.user, "is_patient", False)
    wants_list = any(word in lower for word in ("my appointment", "my upcoming", "show appointment"))
    wants_cancel = any(word in lower for word in ("cancel", "reschedule", "change my"))
    # Questions about the cancellation POLICY or fees go to the RAG answer below,
    # not to the "manage my own appointment" path.
    if any(word in lower for word in ("policy", "fee", "charge", "no-show", "no show", "late")):
        wants_cancel = False
    if wants_list or wants_cancel:
        if not is_patient:
            return respond({
                "reply": "Sign in to your patient portal to view or change your own appointments.",
                "intent": "appointment",
                "appointment_url": "/accounts/login/",
            })
        patient = getattr(request.user, "patient", None)
        if patient is None:
            return respond({"reply": "Please contact the clinic for appointment assistance.", "intent": "general"})
        upcoming = patient.appointments.filter(
            start__gt=timezone.now(), status=Appointment.Status.SCHEDULED
        ).select_related("provider", "office").order_by("start")[:5]
        if not upcoming:
            return respond({
                "reply": "You do not have upcoming appointments. Use the secure form to request one.",
                "intent": "appointment", "appointment_url": "/portal/appointments/request/",
            }, data_scope="own_record")
        details = "; ".join(
            f"{timezone.localtime(a.start):%b %d at %I:%M %p} with {a.provider.display_name}"
            for a in upcoming
        )
        if wants_cancel:
            return respond({
                "reply": f"I found: {details}. Use the Cancel button on your appointments page. "
                         "Visits within 24 hours must be changed by calling the clinic.",
                "intent": "cancel", "appointment_url": "/portal/appointments/",
            }, data_scope="own_record")
        return respond({
            "reply": f"Your upcoming appointments: {details}.",
            "intent": "appointment", "appointment_url": "/portal/appointments/",
        }, data_scope="own_record")

    # This route uses the real directory rather than allowing Gemini to invent clinicians.
    available = list(Specialty.objects.filter(providers__is_active=True).distinct().order_by("name"))
    wants_doctor = any(term in lower for term in (
        "doctor", "dentist", "provider", "specialist", "who should i see", "who do i see",
        "find care", "what kind of", "which kind of",
    ))
    if wants_doctor:
        matches = _suggest_specialties(message, available)
        if matches:
            suggestions = []
            for specialty in matches[:3]:
                count = Provider.objects.filter(is_active=True, specialty=specialty).count()
                suggestions.append(f"{specialty.name} ({count} listed provider{'s' if count != 1 else ''})")
            return respond({
                "reply": "Based on the topic you mentioned, you can explore: " + ", ".join(suggestions)
                         + ". This is directory guidance, not a diagnosis. "
                           "Use the provider directory to check insurance and appointment options.",
                "intent": "find_doctor",
                "provider_url": "/providers/?specialty=" + matches[0].slug,
            }, feature="find_doctor")
        return respond({
            "reply": "I can help you browse our listed specialties. "
                     "For medical advice on which specialty is appropriate, contact the clinic. "
                     "You can filter our directory by specialty, location, insurance and language.",
            "intent": "find_doctor", "provider_url": "/providers/",
        }, feature="find_doctor")

    url = "/portal/appointments/request/" if is_patient else "/request-appointment/"

    # RAG: retrieve relevant public content (policies, locations, insurance,
    # providers), then have Gemini answer only from it and cite its sources.
    from clinic import rag

    chunks = rag.retrieve(message)
    sources = [{"title": s.title, "url": s.url} for s in rag.sources_for(chunks)]
    try:
        reply = gemini.generate_text(
            rag.build_prompt(message, chunks),
            system_instruction=rag.SYSTEM_INSTRUCTION, feature="patient_assistant", request=request,
            user_input=message, data_scope="public",
            rag_chunks=len(chunks), rag_sources=[c.title for c in chunks],
        )
    except gemini.GeminiError:
        # Gemini already logs its own error interaction; do not duplicate it.
        interaction = getattr(request, "ai_interaction", None)
        return JsonResponse({
            "reply": "I can't answer right now. You can use the secure appointment request form "
                     "or call the clinic for assistance.",
            "intent": "appointment", "appointment_url": url, "sources": [],
            "interaction_id": interaction.pk if interaction else None,
        })
    interaction = getattr(request, "ai_interaction", None)
    intent = "appointment" if any(word in lower for word in ("appointment", "book", "schedule")) else "general"
    return JsonResponse({
        "reply": reply, "intent": intent, "appointment_url": url, "sources": sources,
        "interaction_id": interaction.pk if interaction else None,
    })
