"""Registry of the application's AI features, so the dashboard can label them.

When you add a new AI feature, add an entry here and pass the same slug as
``feature=`` to ``clinic.gemini.generate_text()`` (or ``aiops.tracking.record()``).
Unregistered slugs still appear on the dashboard, just with their raw slug.
"""

CUSTOMER = "Customer-facing"
EMPLOYEE = "Employee-facing"
INTERNAL = "Internal"

FEATURES = {
    "patient_assistant": {
        "name": "Alderwick Assist (patient chat)",
        "audience": CUSTOMER,
        "description": "Chat widget on the public site: clinic questions, appointment navigation, "
        "and a signed-in patient's own upcoming appointments.",
    },
    "find_doctor": {
        "name": "Find the right doctor",
        "audience": CUSTOMER,
        "description": "Helps patients choose a provider by specialty, office, insurance, and availability.",
    },
    "frontdesk_assistant": {
        "name": "Front-office assistant",
        "audience": EMPLOYEE,
        "description": "Helps front-office staff triage requests and draft replies to administrative messages.",
    },
    "visit_prep": {
        "name": "Doctor visit prep",
        "audience": EMPLOYEE,
        "description": "Summarizes a patient's chart before a visit, for the treating doctor only.",
    },
    "clinician_assistant": {
        "name": "Clinician chart and message assistant",
        "audience": EMPLOYEE,
        "description": "Summarizes an authorized patient's chart and secure message for the treating doctor; does not make care or refill decisions.",
    },
    "message_draft": {
        "name": "Portal message drafts",
        "audience": EMPLOYEE,
        "description": "Drafts replies to patient portal messages for staff to review and send.",
    },
    "health_check": {
        "name": "Gemini health check",
        "audience": INTERNAL,
        "description": "Live connectivity probe run from this dashboard by an AI engineer.",
    },
}


def feature_info(slug):
    info = FEATURES.get(slug)
    if info:
        return {"slug": slug, **info}
    return {"slug": slug, "name": slug.replace("_", " ").title() or "Unlabeled", "audience": "Unregistered", "description": ""}
