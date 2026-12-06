"""Focused regression tests for Evan's patient-facing AI assistant."""
import json
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from aiops.models import AIInteraction
from clinic.testing import make_provider, make_specialty, make_patient


class PatientAssistantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.derm = make_specialty(name="Dermatology", slug="dermatology")
        make_provider(first_name="Tara", last_name="Lee", slug="tara-lee", specialty=cls.derm)
        cls.patient = make_patient()

    def ask(self, message):
        return self.client.post(
            reverse("public:assistant_chat"), data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def test_requires_post(self):
        self.assertEqual(self.client.get(reverse("public:assistant_chat")).status_code, 405)

    def test_rejects_invalid_message_type(self):
        r = self.client.post(reverse("public:assistant_chat"), data='{"message": 123}',
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_emergency_blocks_model_and_tracks(self):
        with patch("clinic.gemini.generate_text") as generate:
            result = self.ask("I have chest pain")
        self.assertIn("911", result.json()["reply"])
        self.assertEqual(result.json()["intent"], "general")
        generate.assert_not_called()
        self.assertTrue(AIInteraction.objects.filter(
            feature="patient_assistant", status="blocked", guardrail="emergency").exists())

    def test_find_doctor_real_specialty_and_directory_link(self):
        with patch("clinic.gemini.generate_text") as generate:
            result = self.ask("Find a doctor for my acne")
        self.assertEqual(result.json()["intent"], "find_doctor")
        self.assertIn("Dermatology", result.json()["reply"])
        self.assertEqual(result.json()["provider_url"], "/providers/?specialty=dermatology")
        generate.assert_not_called()
        self.assertTrue(AIInteraction.objects.filter(feature="find_doctor").exists())

    def test_no_matching_specialty_is_not_invented(self):
        r = self.ask("Find a dentist for my teeth")
        self.assertEqual(r.json()["intent"], "find_doctor")
        self.assertNotIn("dentist available", r.json()["reply"].lower())
        self.assertEqual(r.json()["provider_url"], "/providers/")

    def test_anonymous_cannot_see_appointments(self):
        with patch("clinic.gemini.generate_text") as generate:
            r = self.ask("Show my appointments")
        self.assertEqual(r.json()["appointment_url"], "/accounts/login/")
        generate.assert_not_called()

    @patch("clinic.gemini.generate_text", return_value="Visit the patient portal for requests.")
    def test_gemini_receives_dashboard_metadata(self, generate):
        r = self.ask("How do I book?")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(generate.call_args.kwargs["feature"], "patient_assistant")
        self.assertEqual(generate.call_args.kwargs["data_scope"], "public")
        self.assertIn("request", generate.call_args.kwargs)
