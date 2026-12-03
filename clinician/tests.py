import datetime
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditLog
from clinic.models import Allergy, Appointment, LabResult, Medication, MessageThread, Problem, RefillReview, Visit
from clinic.testing import (
    local_dt,
    make_appointment,
    make_patient,
    make_provider,
    make_thread,
    make_user,
    make_visit,
    tomorrow,
)


class ClinicianTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.provider = make_provider(first_name="James", last_name="Whitaker")
        cls.colleague = make_provider()
        cls.patient = make_patient(provider=cls.provider)
        cls.stranger = make_patient(provider=cls.colleague)

    def setUp(self):
        self.client.force_login(self.provider.user)


class ClinicianAccessTests(ClinicianTestCase):
    def test_other_roles_denied(self):
        for role in ("patient", "front_office", "ai_engineer"):
            with self.subTest(role=role):
                self.client.force_login(make_user(role))
                self.assertEqual(self.client.get(reverse("clinician:dashboard")).status_code, 403)

    def test_doctor_without_provider_profile_gets_404(self):
        self.client.force_login(make_user("doctor"))
        self.assertEqual(self.client.get(reverse("clinician:dashboard")).status_code, 404)

    def test_pages_render(self):
        for name in ("dashboard", "schedule", "patients", "inbox"):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(f"clinician:{name}")).status_code, 200)


class DashboardAndScheduleTests(ClinicianTestCase):
    def test_dashboard_lists_today_drafts_and_messages(self):
        today = local_dt(timezone.localdate(), 23, 0)
        appointment = make_appointment(patient=self.patient, provider=self.provider, start=today)
        draft = make_visit(patient=self.patient, provider=self.provider, status=Visit.Status.DRAFT)
        thread = make_thread(patient=self.patient, category="clinical")
        LabResult.objects.create(
            patient=self.patient, ordered_by=self.provider, test_name="LDL", value="180",
            flag=LabResult.Flag.HIGH, collected_on=timezone.localdate(),
        )
        context = self.client.get(reverse("clinician:dashboard")).context
        self.assertIn(appointment, context["todays"])
        self.assertIn(draft, context["drafts"])
        self.assertIn(thread, context["inbox"])
        self.assertEqual(context["awaiting_count"], 1)
        self.assertEqual(len(context["abnormal_labs"]), 1)

    def test_schedule_by_date(self):
        day = tomorrow()
        appointment = make_appointment(patient=self.patient, provider=self.provider, start=local_dt(day, 9))
        make_appointment(patient=self.stranger, provider=self.colleague, start=local_dt(day, 9))
        response = self.client.get(reverse("clinician:schedule") + f"?date={day.isoformat()}")
        self.assertEqual(list(response.context["appointments"]), [appointment])
        self.assertEqual(self.client.get(reverse("clinician:schedule") + "?date=bad").context["day"], timezone.localdate())


class ChartAccessTests(ClinicianTestCase):
    def test_patient_list_is_care_relationships_only(self):
        response = self.client.get(reverse("clinician:patients"))
        self.assertIn(self.patient, response.context["patients"])
        self.assertNotIn(self.stranger, response.context["patients"])
        search = self.client.get(reverse("clinician:patients") + f"?q={self.patient.last_name}")
        self.assertEqual(list(search.context["patients"]), [self.patient])

    def test_chart_is_audited(self):
        response = self.client.get(reverse("clinician:chart", args=[self.patient.pk]))
        self.assertEqual(response.status_code, 200)
        event = AuditLog.objects.get(action=AuditLog.Action.VIEW_CHART)
        self.assertEqual(event.patient, self.patient)
        self.assertEqual(event.user, self.provider.user)

    def test_chart_outside_care_relationship_is_denied_and_audited(self):
        response = self.client.get(reverse("clinician:chart", args=[self.stranger.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(
            AuditLog.objects.filter(action=AuditLog.Action.ACCESS_DENIED, patient=self.stranger).exists()
        )
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.VIEW_CHART).exists())

    @mock.patch("clinician.views.generate_brief", return_value="AI-generated summary for verification.")
    def test_chart_assistant_uses_only_an_authorized_chart(self, generate_brief):
        response = self.client.post(
            reverse("clinician:chart", args=[self.patient.pk]), {"action": "assistant"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI-generated summary for verification.")
        generate_brief.assert_called_once_with(self.patient, mock.ANY)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.AI_ASSISTANT_USE).exists())

    @mock.patch("clinician.views.generate_brief")
    def test_chart_assistant_denies_patients_outside_care_relationship(self, generate_brief):
        response = self.client.post(
            reverse("clinician:chart", args=[self.stranger.pk]), {"action": "assistant"}
        )
        self.assertEqual(response.status_code, 403)
        generate_brief.assert_not_called()

    def test_scheduling_creates_care_relationship(self):
        make_appointment(patient=self.stranger, provider=self.provider, start=local_dt(tomorrow(), 9))
        self.assertEqual(self.client.get(reverse("clinician:chart", args=[self.stranger.pk])).status_code, 200)

    def test_visit_detail_respects_access(self):
        mine = make_visit(patient=self.patient, provider=self.colleague)
        theirs = make_visit(patient=self.stranger, provider=self.colleague)
        response = self.client.get(reverse("clinician:visit_detail", args=[mine.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_edit"])
        self.assertEqual(self.client.get(reverse("clinician:visit_detail", args=[theirs.pk])).status_code, 403)


class ClinicianAssistantTests(ClinicianTestCase):
    @mock.patch("clinician.assistant.gemini.generate_text", return_value="Summary")
    def test_summary_sends_limited_chart_context_without_identity(self, generate_text):
        Allergy.objects.create(patient=self.patient, substance="Penicillin", reaction="Rash")
        Problem.objects.create(patient=self.patient, description="Hypertension", status=Problem.Status.ACTIVE)
        Medication.objects.create(patient=self.patient, name="Lisinopril", dose="10 mg", frequency="Daily")
        thread = make_thread(
            patient=self.patient,
            category=MessageThread.Category.PRESCRIPTION,
            subject="Refill request",
            body="Please refill lisinopril 10 mg.",
        )

        from clinician.assistant import generate_brief

        generate_brief(self.patient, None, thread=thread)

        args, kwargs = generate_text.call_args
        self.assertIn("Penicillin", args[0])
        self.assertIn("Hypertension", args[0])
        self.assertIn("Lisinopril", args[0])
        self.assertIn("Please refill lisinopril 10 mg.", args[0])
        self.assertNotIn(self.patient.full_name, args[0])
        self.assertNotIn(self.patient.mrn, args[0])
        self.assertNotIn(self.patient.email, args[0])
        self.assertTrue(kwargs["sensitive"])
        self.assertEqual(kwargs["data_scope"], "authorized_patient")
        self.assertIn("Do not diagnose", kwargs["system_instruction"])


class NoteTests(ClinicianTestCase):
    def note_data(self, **overrides):
        data = {
            "chief_complaint": "Follow-up",
            "blood_pressure": "128/82",
            "heart_rate": "72",
            "temperature_f": "98.4",
            "weight_lb": "180",
            "height_in": "70",
            "oxygen_saturation": "98",
            "subjective": "Doing well.",
            "objective": "Normal exam.",
            "assessment": "1. Hypertension, controlled.",
            "plan": "- Continue lisinopril.",
            "patient_instructions": "Keep taking your medicine.",
        }
        data.update(overrides)
        return data

    def test_start_note_creates_one_draft_per_appointment(self):
        appointment = make_appointment(patient=self.patient, provider=self.provider, start=local_dt(tomorrow(), 9))
        first = self.client.get(reverse("clinician:start_note", args=[appointment.pk]))
        visit = Visit.objects.get(appointment=appointment)
        self.assertRedirects(first, reverse("clinician:edit_note", args=[visit.pk]))
        self.client.get(reverse("clinician:start_note", args=[appointment.pk]))
        self.assertEqual(Visit.objects.filter(appointment=appointment).count(), 1)
        self.assertEqual(visit.status, Visit.Status.DRAFT)

    def test_cannot_start_note_for_colleagues_or_cancelled_appointments(self):
        theirs = make_appointment(patient=self.stranger, provider=self.colleague, start=local_dt(tomorrow(), 9))
        self.assertEqual(self.client.get(reverse("clinician:start_note", args=[theirs.pk])).status_code, 404)
        cancelled = make_appointment(
            patient=self.patient, provider=self.provider, start=local_dt(tomorrow(), 10), status=Appointment.Status.CANCELLED
        )
        self.assertRedirects(self.client.get(reverse("clinician:start_note", args=[cancelled.pk])), reverse("clinician:schedule"))

    def test_save_draft(self):
        visit = make_visit(patient=self.patient, provider=self.provider, status=Visit.Status.DRAFT, assessment="", plan="")
        response = self.client.post(reverse("clinician:edit_note", args=[visit.pk]), self.note_data(save="1"))
        self.assertRedirects(response, reverse("clinician:edit_note", args=[visit.pk]))
        visit.refresh_from_db()
        self.assertEqual(visit.blood_pressure, "128/82")
        self.assertEqual(visit.status, Visit.Status.DRAFT)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.SAVE_VISIT_NOTE).exists())

    def test_signing_requires_assessment_and_plan(self):
        visit = make_visit(patient=self.patient, provider=self.provider, status=Visit.Status.DRAFT)
        response = self.client.post(reverse("clinician:edit_note", args=[visit.pk]), self.note_data(plan="", sign="1"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "required before signing")
        visit.refresh_from_db()
        self.assertEqual(visit.status, Visit.Status.DRAFT)

    def test_sign_note_completes_appointment(self):
        appointment = make_appointment(
            patient=self.patient, provider=self.provider, start=local_dt(timezone.localdate(), 0, 20),
            status=Appointment.Status.CHECKED_IN,
        )
        visit = make_visit(patient=self.patient, provider=self.provider, status=Visit.Status.DRAFT, appointment=appointment)
        response = self.client.post(reverse("clinician:edit_note", args=[visit.pk]), self.note_data(sign="1"))
        self.assertRedirects(response, reverse("clinician:visit_detail", args=[visit.pk]))
        visit.refresh_from_db()
        appointment.refresh_from_db()
        self.assertTrue(visit.is_signed)
        self.assertEqual(visit.signed_by, self.provider.user)
        self.assertEqual(appointment.status, Appointment.Status.COMPLETED)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.SIGN_VISIT_NOTE).exists())

    def test_signed_notes_are_locked(self):
        visit = make_visit(patient=self.patient, provider=self.provider)
        response = self.client.get(reverse("clinician:edit_note", args=[visit.pk]))
        self.assertRedirects(response, reverse("clinician:visit_detail", args=[visit.pk]))

    def test_cannot_edit_colleagues_note(self):
        visit = make_visit(patient=self.patient, provider=self.colleague, status=Visit.Status.DRAFT)
        self.assertEqual(self.client.get(reverse("clinician:edit_note", args=[visit.pk])).status_code, 403)

    def test_blood_pressure_format(self):
        visit = make_visit(patient=self.patient, provider=self.provider, status=Visit.Status.DRAFT)
        response = self.client.post(reverse("clinician:edit_note", args=[visit.pk]), self.note_data(blood_pressure="high"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("blood_pressure", response.context["form"].errors)


class ClinicianMessagingTests(ClinicianTestCase):
    def test_inbox_shows_assigned_clinical_threads_only(self):
        mine = make_thread(patient=self.patient, category="clinical")
        billing = make_thread(patient=self.patient, category="billing")
        theirs = make_thread(patient=self.stranger, category="clinical")
        threads = list(self.client.get(reverse("clinician:inbox")).context["threads"])
        self.assertEqual(threads, [mine])
        self.assertEqual(self.client.get(reverse("clinician:thread", args=[theirs.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("clinician:thread", args=[billing.pk])).status_code, 404)

    def test_reply_and_close(self):
        thread = make_thread(patient=self.patient, category="test_results")
        self.client.post(
            reverse("clinician:thread", args=[thread.pk]),
            {"body": "Your results look good.", "action": "send_reply"},
        )
        reply = thread.messages.last()
        self.assertEqual(reply.sender_name, self.provider.display_name)
        self.assertFalse(reply.from_patient)
        self.client.post(reverse("clinician:thread", args=[thread.pk]), {"action": "close"})
        thread.refresh_from_db()
        self.assertEqual(thread.status, MessageThread.Status.CLOSED)
        closed = self.client.get(reverse("clinician:inbox") + "?status=closed").context["threads"]
        self.assertIn(thread, closed)

    @mock.patch("clinician.views.generate_brief", return_value="The patient asks about a refill.")
    def test_assistant_summarizes_assigned_message(self, generate_brief):
        thread = make_thread(patient=self.patient, category=MessageThread.Category.PRESCRIPTION)
        response = self.client.post(
            reverse("clinician:thread", args=[thread.pk]), {"action": "assistant"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The patient asks about a refill.")
        generate_brief.assert_called_once_with(self.patient, mock.ANY, thread=thread)

    def test_refill_decision_is_recorded_and_only_prepares_reply(self):
        thread = make_thread(patient=self.patient, category=MessageThread.Category.PRESCRIPTION)
        initial_message_count = thread.messages.count()
        response = self.client.post(
            reverse("clinician:thread", args=[thread.pk]), {"action": "approve_refill"}
        )
        self.assertRedirects(response, reverse("clinician:thread", args=[thread.pk]))
        review = RefillReview.objects.get(thread=thread)
        self.assertEqual(review.decision, RefillReview.Decision.APPROVED)
        self.assertEqual(review.decided_by, self.provider.user)
        self.assertIn("does not send prescriptions", review.draft_reply)
        self.assertEqual(thread.messages.count(), initial_message_count)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.REFILL_DECISION, patient=self.patient).exists())

        self.client.post(
            reverse("clinician:thread", args=[thread.pk]),
            {"action": "send_reply", "body": "Please contact the clinic."},
        )
        review.refresh_from_db()
        self.assertEqual(review.draft_reply, "Please contact the clinic.")
        self.assertEqual(thread.messages.count(), initial_message_count + 1)

    def test_refill_decision_is_unavailable_for_other_message_categories(self):
        thread = make_thread(patient=self.patient, category=MessageThread.Category.TEST_RESULTS)
        response = self.client.post(
            reverse("clinician:thread", args=[thread.pk]), {"action": "approve_refill"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(RefillReview.objects.filter(thread=thread).exists())

    def test_denial_prepares_a_doctor_editable_reply(self):
        thread = make_thread(patient=self.patient, category=MessageThread.Category.PRESCRIPTION)
        self.client.post(
            reverse("clinician:thread", args=[thread.pk]), {"action": "deny_refill"}
        )
        review = RefillReview.objects.get(thread=thread)
        self.assertEqual(review.decision, RefillReview.Decision.DENIED)
        self.assertIn("not approved", review.draft_reply)
        response = self.client.get(reverse("clinician:thread", args=[thread.pk]))
        self.assertContains(response, review.draft_reply)
