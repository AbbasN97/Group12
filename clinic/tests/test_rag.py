"""RAG for the patient chat: indexing, retrieval, prompt building, and the chat view.

Gemini is mocked, so these run without an API key:
    python manage.py test clinic.tests.test_rag
"""

import datetime
import json
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase

from clinic import gemini, rag
from clinic.models import PolicyDocument
from clinic.testing import make_office, make_patient, make_provider


def make_policy(title, body, *, slug, is_public=True):
    return PolicyDocument.objects.create(
        title=title, slug=slug, category="patient_policy", summary=f"About {title.lower()}.",
        body=body, effective_date=datetime.date(2026, 1, 1), is_public=is_public,
    )


class RagRetrievalTests(TestCase):
    def setUp(self):
        make_policy("Cancellations", "## Late cancellations\n- Cancel 24 hours ahead or pay a $35 fee.", slug="cancel")
        make_policy("Refills", "## Prescription refills\n- Request refills through the portal; allow 3 business days.", slug="refills")
        make_policy("Staff only", "## Secret\n- internal parking codes", slug="internal", is_public=False)

    def test_policy_split_into_sections(self):
        titles = [c.title for c in rag.build_chunks() if c.kind == "policy"]
        self.assertIn("Cancellations: Late cancellations", titles)

    def test_non_public_documents_are_never_indexed(self):
        self.assertFalse(any("parking codes" in c.text for c in rag.build_chunks()))

    def test_relevant_chunk_ranked_first(self):
        top = rag.retrieve("What is the fee for cancelling late?")
        self.assertEqual(top[0].url, "/patient-resources/cancel/")

    def test_plural_and_stopword_handling(self):
        self.assertEqual(rag.tokenize("How do I request refills?"), ["request", "refill"])

    def test_irrelevant_question_returns_nothing(self):
        self.assertEqual(rag.retrieve("quantum chromodynamics lagrangian"), [])

    def test_locations_and_providers_are_indexed(self):
        office = make_office(name="Alderwick Sandy Clinic", slug="sandy")
        make_provider(office=office, with_user=False)
        kinds = {c.kind for c in rag.build_chunks()}
        self.assertTrue({"location", "provider"} <= kinds)
        self.assertEqual(rag.retrieve("Sandy clinic phone")[0].kind, "location")

    def test_patient_data_is_never_indexed(self):
        patient = make_patient(with_user=False, first_name="Zebulon", last_name="Quillfeather")
        self.assertFalse(any(patient.last_name in c.text for c in rag.build_chunks()))

    def test_prompt_numbers_passages_and_sources_are_deduplicated(self):
        chunks = rag.retrieve("cancel fee")
        prompt = rag.build_prompt("cancel fee", chunks)
        self.assertIn("[1]", prompt)
        self.assertIn("Visitor question: cancel fee", prompt)
        urls = [s.url for s in rag.sources_for(chunks + chunks)]
        self.assertEqual(len(urls), len(set(urls)))


class RagChatViewTests(TestCase):
    url = "/ai/assistant/"

    def setUp(self):
        make_policy("Cancellations", "## Late cancellations\n- Cancel 24 hours ahead or pay a $35 fee.", slug="cancel")

    def chat(self, message):
        return self.client.post(self.url, json.dumps({"message": message}), content_type="application/json")

    def test_answer_is_grounded_in_retrieved_context_and_returns_sources(self):
        with mock.patch.object(gemini, "generate_text", return_value="Cancel 24 hours ahead [1].") as gen:
            data = self.chat("What is the late cancellation fee?").json()
        prompt = gen.call_args.args[0]
        self.assertIn("$35 fee", prompt)  # retrieved text reached the model
        self.assertIn("ONLY", gen.call_args.kwargs["system_instruction"])
        self.assertEqual(data["sources"], [{"title": "Cancellations: Late cancellations", "url": "/patient-resources/cancel/"}])

    def test_no_context_tells_gemini_there_is_nothing_to_use(self):
        with mock.patch.object(gemini, "generate_text", return_value="I don't have that.") as gen:
            data = self.chat("quantum chromodynamics lagrangian").json()
        self.assertIn("No relevant passages", gen.call_args.args[0])
        self.assertEqual(data["sources"], [])

    def test_cancellation_policy_question_reaches_rag_not_appointment_lookup(self):
        with mock.patch.object(gemini, "generate_text", return_value="$35 [1]") as gen:
            data = self.chat("What is the late cancellation fee?").json()
        gen.assert_called_once()
        self.assertNotIn("Sign in", data["reply"])

    def test_emergency_guardrail_still_runs_before_retrieval(self):
        with mock.patch.object(rag, "retrieve") as retrieve:
            data = self.chat("I have chest pain").json()
        retrieve.assert_not_called()
        self.assertIn("911", data["reply"])

    @mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k"})
    def test_retrieval_details_recorded_for_dashboard(self):
        from aiops.models import AIInteraction

        fake = SimpleNamespace(text="ok", usage_metadata=None)
        client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: fake))
        with mock.patch.object(gemini.genai, "Client", return_value=client):
            self.chat("late cancellation fee")
        meta = AIInteraction.objects.get().metadata
        self.assertEqual(meta["rag_chunks"], 1)
        self.assertEqual(meta["rag_sources"], ["Cancellations: Late cancellations"])
