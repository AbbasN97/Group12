"""Tests for AI telemetry and the AI operations dashboard.

Gemini is mocked everywhere, so these run without an API key or network access:
    python manage.py test aiops
"""

import datetime
import io
import json
from types import SimpleNamespace
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from clinic import gemini
from clinic.testing import make_user

from . import metrics, tracking
from .models import AIInteraction

ROLES_WITHOUT_ACCESS = ("patient", "front_office", "doctor", "admin")


def fake_response(text="Hello", prompt_tokens=120, output_tokens=30):
    usage = SimpleNamespace(prompt_token_count=prompt_tokens, candidates_token_count=output_tokens)
    return SimpleNamespace(text=text, usage_metadata=usage)


def fake_client(response=None, error=None):
    client = mock.Mock()
    if error:
        client.models.generate_content.side_effect = error
    else:
        client.models.generate_content.return_value = response or fake_response()
    return client


class AccessControlTests(TestCase):
    """Only AI engineers may see the dashboard and its data."""

    urls = [
        ("aiops:index", ()),
        ("aiops:interactions", ()),
    ]

    def setUp(self):
        self.interaction = tracking.record(None, "patient_assistant", user_input="hi", output="hello")

    def all_urls(self):
        return [reverse(name, args=args) for name, args in self.urls] + [
            reverse("aiops:interaction_detail", args=[self.interaction.pk]),
            reverse("aiops:interactions") + "?format=csv",
        ]

    def test_ai_engineer_can_open_every_page(self):
        self.client.force_login(make_user("ai_engineer"))
        for url in self.all_urls():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_other_roles_are_denied(self):
        for role in ROLES_WITHOUT_ACCESS:
            self.client.force_login(make_user(role))
            for url in self.all_urls():
                with self.subTest(role=role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_denied_attempts_are_audited(self):
        from audit.models import AuditLog

        self.client.force_login(make_user("doctor"))
        self.client.get(reverse("aiops:index"))
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.ACCESS_DENIED, path=reverse("aiops:index")).exists())

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse("aiops:index"))
        self.assertRedirects(response, f"{reverse('accounts:login')}?next={reverse('aiops:index')}")

    def test_health_check_requires_ai_engineer_and_post(self):
        self.client.force_login(make_user("front_office"))
        self.assertEqual(self.client.post(reverse("aiops:health_check")).status_code, 403)
        self.client.force_login(make_user("ai_engineer"))
        self.assertEqual(self.client.get(reverse("aiops:health_check")).status_code, 405)


class GeminiTrackingTests(TestCase):
    """clinic.gemini.generate_text records every call that names a feature."""

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_success_records_latency_tokens_and_redacted_preview(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client(fake_response("Sure!", 200, 40))):
            reply = gemini.generate_text("full prompt with records", feature="patient_assistant",
                                         user_input="email me at jo@example.com", data_scope="public")
        self.assertEqual(reply, "Sure!")
        i = AIInteraction.objects.get()
        self.assertEqual((i.status, i.feature, i.data_scope), ("success", "patient_assistant", "public"))
        self.assertEqual((i.input_tokens, i.output_tokens), (200, 40))
        self.assertIsNotNone(i.latency_ms)
        self.assertEqual(i.input_preview, "email me at [email]")
        self.assertNotIn("full prompt", i.input_preview)  # the full prompt is never stored

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_sensitive_call_records_metrics_without_content_previews(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client(fake_response("Clinical summary", 80, 20))):
            gemini.generate_text(
                "patient chart details", feature="clinician_assistant",
                user_input="private chart information", sensitive=True,
            )
        interaction = AIInteraction.objects.get()
        self.assertEqual(interaction.input_preview, "")
        self.assertEqual(interaction.output_preview, "")
        self.assertEqual(interaction.response_chars, len("Clinical summary"))
        self.assertEqual(interaction.prompt_chars, len("patient chart details"))

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_api_failure_is_recorded_and_still_raises(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client(error=TimeoutError("slow"))):
            with self.assertRaises(gemini.GeminiError):
                gemini.generate_text("x", feature="find_doctor")
        i = AIInteraction.objects.get()
        self.assertEqual((i.status, i.error_type), ("error", "TimeoutError"))

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""})
    def test_missing_key_is_recorded_as_error(self):
        with self.assertRaises(gemini.GeminiError):
            gemini.generate_text("x", feature="find_doctor")
        self.assertEqual(AIInteraction.objects.get().error_type, "NotConfigured")

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_calls_without_feature_are_not_recorded(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client()):
            gemini.generate_text("x")
        self.assertFalse(AIInteraction.objects.exists())

    def test_tracking_failure_never_breaks_the_caller(self):
        with mock.patch.object(AIInteraction.objects, "create", side_effect=RuntimeError("db down")):
            self.assertIsNone(tracking.record(None, "patient_assistant"))


class RedactionTests(TestCase):
    def test_identifiers_are_removed(self):
        text = "I'm AFH123456, born 04/12/1980, call 801-555-0134, email a.b@c.org, member ID 99887766554"
        out = tracking.redact(text)
        for secret in ("AFH123456", "04/12/1980", "801-555-0134", "a.b@c.org", "99887766554"):
            self.assertNotIn(secret, out)
        for tag in ("[mrn]", "[date]", "[phone]", "[email]", "[number]"):
            self.assertIn(tag, out)

    def test_previews_are_truncated(self):
        self.assertLessEqual(len(tracking.redact("word " * 500)), tracking.PREVIEW_CHARS)


class MetricsTests(TestCase):
    def make(self, **kw):
        defaults = {"feature": "patient_assistant", "role": "anonymous", "status": "success", "latency_ms": 1000}
        defaults.update(kw)
        return AIInteraction.objects.create(**defaults)

    def test_summary_numbers(self):
        self.make(latency_ms=500, input_tokens=1_000_000, output_tokens=0, feedback=1)
        self.make(latency_ms=1500, feedback=-1)
        self.make(status="error", latency_ms=200)
        self.make(status="blocked", guardrail="emergency", latency_ms=1)
        self.make(status="rule_based", role="patient", latency_ms=5)
        s = metrics.summarize(AIInteraction.objects.all())
        self.assertEqual(s["total"], 5)
        self.assertEqual(s["gemini_calls"], 3)
        self.assertAlmostEqual(s["success_rate"], 2 / 3)
        self.assertAlmostEqual(s["blocked_rate"], 1 / 5)
        self.assertEqual(s["p50_latency_ms"], 500)  # only successful Gemini calls count
        self.assertEqual(s["helpful_rate"], 0.5)
        in_rate, _ = metrics.cost_rates()
        self.assertAlmostEqual(s["est_cost"], in_rate)

    def test_percentile(self):
        self.assertEqual(metrics.percentile(list(range(1, 101)), 95), 95)
        self.assertIsNone(metrics.percentile([], 50))

    def test_error_alert_fires_above_threshold(self):
        for _ in range(8):
            self.make()
        for _ in range(2):
            self.make(status="error")
        data = metrics.dashboard(AIInteraction.objects.all())
        self.assertTrue(any("error rate" in a["title"] for a in data["alerts"]))

    def test_no_alerts_for_healthy_traffic(self):
        for _ in range(10):
            self.make()
        self.assertEqual(metrics.dashboard(AIInteraction.objects.all())["alerts"], [])

    def test_range_and_source_filters(self):
        old = self.make()
        AIInteraction.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=10))
        self.make(is_synthetic=True)
        self.make()
        self.assertEqual(metrics.filter_interactions("7d").count(), 2)
        self.assertEqual(metrics.filter_interactions("30d").count(), 3)
        self.assertEqual(metrics.filter_interactions("30d", source="live").count(), 2)
        self.assertEqual(metrics.filter_interactions("30d", source="demo").count(), 1)

    def test_customer_vs_employee_split(self):
        self.make(role="patient")
        self.make(role="anonymous")
        self.make(role="doctor", feature="visit_prep")
        data = metrics.dashboard(AIInteraction.objects.all())
        self.assertEqual(data["audience"]["customer"]["total"], 2)
        self.assertEqual(data["audience"]["employee"]["total"], 1)


class DashboardViewTests(TestCase):
    def setUp(self):
        self.client.force_login(make_user("ai_engineer"))

    def test_empty_state(self):
        response = self.client.get(reverse("aiops:index"))
        self.assertContains(response, "No AI activity recorded yet")

    def test_shows_feature_rows_and_alerts(self):
        call_command("seed_ai_activity", count=200, days=7, stdout=io.StringIO())
        response = self.client.get(reverse("aiops:index"))
        self.assertContains(response, "Alderwick Assist (patient chat)")
        self.assertContains(response, "Performance by AI feature")
        self.assertContains(response, "synthetic demo interactions")

    def test_every_range_renders(self):
        call_command("seed_ai_activity", count=50, days=30, stdout=io.StringIO())
        for r in metrics.RANGES:
            with self.subTest(range=r):
                self.assertEqual(self.client.get(reverse("aiops:index"), {"range": r}).status_code, 200)

    def test_api_key_is_never_shown(self):
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "super-secret-value"}):
            response = self.client.get(reverse("aiops:index"))
        self.assertContains(response, "Configured")
        self.assertNotContains(response, "super-secret-value")

    def test_csv_export(self):
        tracking.record(None, "find_doctor", user_input="pediatrician", output="Here are 3")
        response = self.client.get(reverse("aiops:interactions"), {"format": "csv"})
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn("find_doctor", response.content.decode())

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_health_check_records_interaction(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client(fake_response("OK"))):
            self.client.post(reverse("aiops:health_check"))
        i = AIInteraction.objects.get()
        self.assertEqual((i.feature, i.status), ("health_check", "success"))

    def test_seed_command_reset_only_touches_demo_rows(self):
        tracking.record(None, "patient_assistant")
        call_command("seed_ai_activity", count=20, stdout=io.StringIO())
        call_command("seed_ai_activity", clear=True, stdout=io.StringIO())
        self.assertEqual(AIInteraction.objects.count(), 1)


class FeedbackTests(TestCase):
    def post(self, pk, value):
        return self.client.post(reverse("ai:feedback", args=[pk]), json.dumps({"value": value}), content_type="application/json")

    def test_owner_can_rate(self):
        patient = make_user("patient")
        interaction = tracking.record(None, "patient_assistant", user=patient)
        self.client.force_login(patient)
        self.assertEqual(self.post(interaction.pk, -1).status_code, 200)
        interaction.refresh_from_db()
        self.assertEqual(interaction.feedback, -1)

    def test_other_user_cannot_rate(self):
        interaction = tracking.record(None, "patient_assistant", user=make_user("patient"))
        self.client.force_login(make_user("patient"))
        self.assertEqual(self.post(interaction.pk, 1).status_code, 403)

    def test_anonymous_cannot_rate_another_session(self):
        interaction = tracking.record(None, "patient_assistant")  # no session
        self.assertEqual(self.post(interaction.pk, 1).status_code, 403)

    def test_invalid_value_rejected(self):
        patient = make_user("patient")
        interaction = tracking.record(None, "patient_assistant", user=patient)
        self.client.force_login(patient)
        self.assertEqual(self.post(interaction.pk, 5).status_code, 400)


class PatientAssistantInstrumentationTests(TestCase):
    """The existing Alderwick Assist chat reports to the dashboard."""

    url = "/ai/assistant/"

    def setUp(self):
        from clinic.models import PolicyDocument

        PolicyDocument.objects.create(
            title="Cancellation policy", slug="cancellation", category="patient_policy",
            summary="How to cancel.", body="## Cancel\n- Cancel at least 24 hours before your appointment.",
            effective_date=datetime.date(2026, 1, 1),
        )

    def chat(self, message):
        return self.client.post(self.url, json.dumps({"message": message}), content_type="application/json")

    def test_emergency_is_blocked_before_gemini(self):
        with mock.patch.object(gemini, "generate_text") as gen:
            data = self.chat("I have chest pain").json()
        gen.assert_not_called()
        self.assertIn("911", data["reply"])
        i = AIInteraction.objects.get()
        self.assertEqual((i.status, i.guardrail), ("blocked", "emergency"))

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"})
    def test_gemini_answer_recorded_once_and_rateable_by_same_visitor(self):
        with mock.patch.object(gemini.genai, "Client", return_value=fake_client(fake_response("We have 6 specialties."))):
            data = self.chat("What is the cancellation policy?").json()
        self.assertEqual(AIInteraction.objects.count(), 1)
        i = AIInteraction.objects.get()
        self.assertEqual((i.status, i.role, i.data_scope), ("success", "anonymous", "public"))
        self.assertEqual(data["interaction_id"], i.pk)
        response = self.client.post(reverse("ai:feedback", args=[i.pk]), json.dumps({"value": 1}), content_type="application/json")
        self.assertEqual(response.status_code, 200)

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""})
    def test_fallback_when_gemini_unavailable(self):
        data = self.chat("What is the cancellation policy?").json()
        self.assertIn("appointment request", data["reply"])
        self.assertEqual(AIInteraction.objects.get().status, "error")
