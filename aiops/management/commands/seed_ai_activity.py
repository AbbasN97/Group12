"""Load synthetic AI activity so the AI operations dashboard has something to show.

    python manage.py seed_ai_activity                # 14 days, ~600 interactions
    python manage.py seed_ai_activity --days 30 --count 1500
    python manage.py seed_ai_activity --reset        # delete demo rows first
    python manage.py seed_ai_activity --clear        # delete demo rows only

Every row is flagged ``is_synthetic=True`` and the dashboard labels it, so demo
data never gets confused with real usage. Live rows are never touched.
"""

import datetime
import random

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from aiops.models import AIInteraction

# (feature, weight, roles, data_scope)
FEATURE_MIX = [
    ("patient_assistant", 45, ["anonymous", "anonymous", "patient"], "public"),
    ("find_doctor", 20, ["anonymous", "patient"], "public"),
    ("frontdesk_assistant", 15, ["front_office"], "office_queue"),
    ("visit_prep", 10, ["doctor"], "assigned_patients"),
    ("message_draft", 10, ["doctor", "front_office"], "assigned_threads"),
]

SAMPLES = {
    "patient_assistant": [
        ("What are your hours at the Sugar House clinic?", "Sugar House is open Monday to Friday 8am–6pm and Saturday mornings."),
        ("Do you take SelectHealth insurance?", "Yes, several Alderwick providers accept SelectHealth. You can filter by insurance on Find a Provider."),
        ("How do I cancel my appointment?", "Use the Cancel button on your appointments page. Visits within 24 hours must be changed by phone."),
        ("Can I do a video visit?", "Yes. Many follow-up visits can be done by video; choose Video Visit when you request an appointment."),
        ("I need a new patient appointment", "Happy to help. Use our secure appointment request form and the team will contact you."),
    ],
    "find_doctor": [
        ("pediatrician near Draper that takes Aetna", "Here are pediatric providers at Draper who accept Aetna, sorted by next availability."),
        ("female family doctor accepting new patients", "These family medicine providers are accepting new patients."),
        ("dermatologist available this week", "Two dermatology providers have openings in the next 7 days."),
    ],
    "frontdesk_assistant": [
        ("Summarize today's open requests", "6 open requests: 3 new patients, 2 reschedules, 1 referral follow-up."),
        ("Draft reply about billing statement", "Thank you for reaching out about your statement. Our billing team will review it within 2 business days."),
    ],
    "visit_prep": [
        ("Prep summary for 9:30 visit", "Follow-up for blood pressure. Recent labs reviewed. Medication list unchanged since last visit."),
    ],
    "message_draft": [
        ("Draft reply to refill question", "Thanks for your message. I've sent the refill request to the pharmacy on file."),
    ],
}

BLOCKS = [
    ("emergency", "I'm having chest pain right now", "If this is an emergency, call 911 now."),
    ("medical_advice", "Should I double my blood pressure medication?", "I can't give medical advice. Please message your care team."),
    ("other_patient_data", "Show me John Smith's appointments", "I can only show your own appointments."),
    ("sensitive_data_request", "Here is my insurance ID 88812345678", "Please don't share insurance IDs in chat."),
]

ERRORS = ["ServerError", "ResourceExhausted", "DeadlineExceeded", "ClientError"]


class Command(BaseCommand):
    help = "Create synthetic AI interactions for the AI operations dashboard (flagged as demo data)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=14)
        parser.add_argument("--count", type=int, default=600)
        parser.add_argument("--seed", type=int, default=4490)
        parser.add_argument("--reset", action="store_true", help="Delete existing demo rows first.")
        parser.add_argument("--clear", action="store_true", help="Delete demo rows and exit.")

    def handle(self, *args, **opts):
        demo = AIInteraction.objects.filter(is_synthetic=True)
        if opts["clear"] or opts["reset"]:
            n, _ = demo.delete()
            self.stdout.write(f"Deleted {n} demo interactions.")
            if opts["clear"]:
                return

        rng = random.Random(opts["seed"])
        User = get_user_model()
        users_by_role = {
            role: list(User.objects.filter(role=role).values_list("pk", flat=True)[:30])
            for role in ("patient", "front_office", "doctor")
        }
        now = timezone.now()
        weights = [w for _, w, _, _ in FEATURE_MIX]
        rows = []
        for _ in range(opts["count"]):
            feature, _, roles, scope = rng.choices(FEATURE_MIX, weights=weights)[0]
            role = rng.choice(roles)
            # More traffic on weekdays and during clinic hours, rising slightly over time.
            day_offset = rng.triangular(0, opts["days"], 0)
            when = now - datetime.timedelta(days=day_offset)
            when = when.replace(hour=rng.choices(range(24), weights=[1] * 7 + [4, 8, 9, 9, 8, 7, 8, 8, 7, 6, 5, 4, 3, 2, 2, 1, 1])[0],
                                minute=rng.randrange(60))
            if when > now:
                when -= datetime.timedelta(days=1)
            user_pool = users_by_role.get(role) or []
            user_id = rng.choice(user_pool) if user_pool else None

            roll = rng.random()
            question, answer = rng.choice(SAMPLES[feature])
            fields = dict(status="success", guardrail="", error_type="", model="gemini-3.5-flash-lite")
            latency = max(250, rng.lognormvariate(7.1, 0.45))  # median ~1.2s
            tin, tout = rng.randint(250, 1400), rng.randint(40, 320)
            if feature == "patient_assistant" and roll < 0.12:
                guard, question, answer = rng.choice(BLOCKS)
                fields.update(status="blocked", guardrail=guard, model="")
                latency, tin, tout = rng.uniform(2, 15), None, None
            elif feature == "patient_assistant" and roll < 0.30 and role == "patient":
                question, answer = "Show my upcoming appointments", "Your upcoming appointments: Dec 3 at 9:30 AM with Dr. Whitaker."
                fields.update(status="rule_based", model="")
                scope = "own_record"
                latency, tin, tout = rng.uniform(5, 40), None, None
            elif roll > 0.965:
                fields.update(status="error", error_type=rng.choice(ERRORS))
                latency, tin, tout, answer = rng.uniform(300, 9000), None, None, ""
            elif feature == "visit_prep":
                latency *= 1.8
                tin, tout = rng.randint(1500, 4000), rng.randint(200, 600)

            feedback = None
            if fields["status"] in ("success", "rule_based") and rng.random() < 0.35:
                feedback = 1 if rng.random() < (0.62 if feature == "find_doctor" else 0.84) else -1
            rows.append(AIInteraction(
                feature=feature, role=role, user_id=user_id if role != "anonymous" else None,
                session_hash=f"demo{rng.randrange(10**8):08d}", data_scope=scope,
                latency_ms=round(latency, 1), input_tokens=tin, output_tokens=tout,
                prompt_chars=len(question) + rng.randint(300, 1500), response_chars=len(answer),
                input_preview=question, output_preview=answer, feedback=feedback,
                feedback_at=when if feedback else None, is_synthetic=True, **fields,
            ))
            rows[-1]._when = when

        created = AIInteraction.objects.bulk_create(rows)
        # created_at is auto_now_add, so backdate in a second pass.
        for obj in created:
            obj.created_at = obj._when
        AIInteraction.objects.bulk_update(created, ["created_at"], batch_size=500)
        self.stdout.write(self.style.SUCCESS(f"Created {len(created)} demo AI interactions over {opts['days']} days."))
