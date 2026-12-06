# AI Operations Dashboard

**Owner:** Vinh Lam · **URL:** `/staff/ai-operations/` · **Who can open it:** AI engineers only (e.g. `nikhil.rao` / `AIEngineer2026!`)

The dashboard gives Alderwick's AI engineering team one place to see how every AI feature is used and how well it performs: how much it is used, whether Gemini is answering successfully, how fast, what it costs, whether patients find the answers helpful, how often safety guardrails fire, and what data each feature was allowed to use.

## 1. How it works

```
Patient / staff request
        │
        ▼
Feature view (e.g. public.views.assistant_chat)
   ├─ guardrail / rule-based path ──► aiops.tracking.record(status="blocked" | "rule_based")
   └─ clinic.gemini.generate_text(feature=..., request=..., user_input=..., data_scope=...)
            ├─ success ──► AIInteraction(status="success", latency, tokens)
            └─ failure ──► AIInteraction(status="error", error_type)
        │
        ▼
aiops_aiinteraction table ──► aiops.metrics ──► Dashboard, Interaction log, CSV export
```

| Piece | File | Purpose |
|---|---|---|
| Telemetry model | `aiops/models.py` (`AIInteraction`) | One row per AI request: feature, user + role, outcome, model, latency, input/output tokens, guardrail, data scope, feedback, redacted previews, request ID |
| Tracking helper | `aiops/tracking.py` | `record()` stores a row (and never breaks the page if storing fails); `redact()` strips identifiers |
| Gemini hook | `clinic/gemini.py` | `generate_text(..., feature=...)` records every call, success or failure, automatically. Calls without `feature` behave exactly as before |
| Feature registry | `aiops/features.py` | Display name, audience (customer- / employee-facing) and description per feature slug |
| Metrics | `aiops/metrics.py` | KPIs, percentiles, timelines, per-feature and per-role breakdowns, alert rules. Pure Python, unit-tested |
| Views | `aiops/views.py`, `aiops/urls.py` | Dashboard, interaction log, detail page, CSV export, health check, patient feedback endpoint |
| Demo data | `aiops/management/commands/seed_ai_activity.py` | ~600 synthetic interactions, flagged `is_synthetic`, so the dashboard can be demonstrated before real traffic exists |
| Tests | `aiops/tests.py` | 32 tests; Gemini is mocked, so they run without a key |

## 2. What the dashboard shows, and why

Filters at the top apply to everything: **time range** (24h / 7d / 30d / 90d), **feature**, and **data source** (live, demo, or both).

| Section | What it shows | Why an AI engineer needs it |
|---|---|---|
| **Health alerts** | Rule-based alerts when a feature's error rate > 5%, p95 latency > 6s, thumbs-down > 30%, or guardrail blocks > 20% (minimum 5 calls). Thresholds are in `metrics.THRESHOLDS` | Turns numbers into an action list: what is broken right now |
| **AI requests** | Total requests, signed-in users, sessions | Adoption: are patients and staff actually using AI? |
| **Gemini success rate** | Successful Gemini calls ÷ all Gemini calls | Reliability of the model integration (quota, timeouts, key/config problems) |
| **Latency (p95, median, avg)** | Response time of successful Gemini calls | A chat that takes 8s feels broken; p95 catches the slow tail that averages hide |
| **Estimated cost** | Input/output tokens × configurable rates (`AI_COST_INPUT_PER_M`, `AI_COST_OUTPUT_PER_M`) | Keeps spend against the class Google Cloud credit visible; shows which feature is most expensive |
| **Rated helpful** | 👍 ÷ rated answers, from buttons in the patient chat | The only direct measure of answer *quality* from the people using it |
| **Guardrail blocks** | Requests refused or redirected (emergency, medical advice, other patient's data, sensitive data) | Shows the safety layer is working, and whether it is too strict |
| **Answered without Gemini** | Rule-based answers, e.g. a patient's own appointments read straight from the database | Shows how much traffic is served deterministically (cheaper, faster, no hallucination risk) |
| **Customer vs employee** | Patient/visitor requests vs staff requests | Maps directly to the project's customer-facing and employee-facing features |
| **Requests per day/hour, by outcome** | Stacked columns: Gemini answered, answered without Gemini, blocked, error. Hover for counts | Trends and spikes (e.g. an outage shows as a red band) |
| **Performance by AI feature** | Per feature: requests, outcome mix, success %, p95 latency, tokens, cost, helpful % | Compare features side by side; click a feature to filter the whole dashboard |
| **Latency distribution** | Histogram of response times | Shows whether slowness is widespread or a few outliers |
| **Usage by user type** | Requests, blocks, helpful % per role | Which audiences rely on AI and how satisfied each one is |
| **Guardrails triggered** | Count per guardrail | Which risky requests users actually send |
| **Data access scope** | Count per scope: `public`, `own_record`, `assigned_patients`, `office_queue`… | Monitoring evidence that each feature used only the data its user may see |
| **Recent errors / Recent thumbs-down** | Latest failures and unhelpful answers, linked to details | Starting point for debugging prompts or retrieval |
| **Gemini configuration + health check** | Whether the key is set (value never shown), model, endpoint, cost rates, last health check; button sends a one-word prompt to Gemini | Answers "is the integration live?" in one click |
| **Interaction log** | Every request, filterable by range, feature, outcome, role, feedback, source; CSV export; detail page per request | Drill-down and offline analysis; `request_id` links each row to `logs/alderwick.log` |

## 3. Privacy and access control

- **Access is enforced in Django**, not in the template: every dashboard view uses `role_required(User.Role.AI_ENGINEER)`. Other roles get HTTP 403 and an `access_denied` audit event; anonymous users are sent to sign-in.
- **No full prompts are stored.** Features pass only what the user typed as `user_input`; system instructions and any records added to the prompt are stored as a character count only.
- **Previews are redacted and truncated to 300 characters**: emails, MRNs (`AFH######`), dates, phone numbers, SSNs, and long ID numbers (insurance/member/card) are replaced with tags like `[email]`.
- **Clinical assistant interactions suppress both previews** and retain operational metadata only. The clinician assistant is for synthetic demo records; never send real patient information to Gemini.
- **The API key is never displayed**, only whether it is configured. It lives in the `GEMINI_API_KEY` Codespaces secret.
- **Feedback can only be given by the person who received the answer**: the signed-in owner, or for visitors the same browser session (stored as a SHA-256 hash). Anyone else gets 403.
- AI engineers see usage metadata, not patient charts; they still cannot open the portal, front-office, or clinician workspaces.

## 4. How other features plug in

```python
from clinic import gemini
from aiops import tracking

# Gemini call: recorded automatically
reply = gemini.generate_text(prompt, system_instruction=system,
                             feature="visit_prep", request=request,
                             user_input=question, data_scope="assigned_patients")
interaction_id = request.ai_interaction.pk          # return this to the browser for 👍/👎

# Answer without Gemini, or a guardrail refusal
tracking.record(request, "visit_prep", status="blocked", guardrail="not_care_team",
                user_input=question, output=refusal, data_scope="assigned_patients")
```

Then add the slug to `aiops/features.py`. The patient chat (Alderwick Assist) is already instrumented this way, including an emergency guardrail that answers with 911/988 guidance *before* any Gemini call, and 👍/👎 buttons under each answer.

The clinician assistant uses the same Gemini tracking hook with `sensitive=True`. It only summarizes the assigned patient's chart and secure message; it must not make treatment or refill decisions. Its AI previews are suppressed in AI operations. The doctor's approval/denial is stored in the audit log and a refill review record; replies are drafts until the doctor explicitly sends them. The app does not connect to email, e-prescribing, or pharmacies.

## 5. Testing

Run `python manage.py test aiops` (32 tests, ~3 seconds) or `python manage.py test` (whole app, 216 tests). Gemini is mocked with `unittest.mock`, so results are repeatable and need no key.

| Area | What is tested |
|---|---|
| Access control | AI engineer can open every page; patient, front office, doctor and admin get 403 on every page and CSV export; denials are audited; anonymous users are redirected; health check requires POST |
| Gemini tracking | Success stores latency, tokens and a redacted preview but not the full prompt; API failures are recorded and still raise `GeminiError`; a missing key is recorded; calls without `feature` are not recorded; a database failure in tracking never breaks the caller |
| Redaction | MRN, date, phone, email and long ID numbers are removed; previews are truncated |
| Metrics | Success/blocked/helpful rates, p50, cost math, percentile edge cases, error alert fires above threshold and not for healthy traffic, range and live/demo filters, customer vs employee split |
| Views | Empty state, seeded dashboard, every time range, API key never rendered, CSV export, health check records a row, `--clear` removes only demo rows |
| Feedback | Owner can rate; another patient or another visitor session gets 403; invalid values get 400 |
| Patient chat | Emergency message is blocked without calling Gemini; a Gemini answer is recorded exactly once and can be rated by the same visitor; fallback reply when Gemini is unavailable |

**What testing found:** the first run caught two real bugs, both fixed: (1) the dashboard crashed if a successful row had no latency value; (2) a long insurance ID was half-redacted because the phone-number pattern matched part of it first. Visual review in a browser also caught a CSS name clash (`.stack`) that broke the stacked chart.

## 6. Manual demo script (for the professor / TA)

1. In the Codespace: `python manage.py seed_ai_activity` then `python manage.py runserver 0.0.0.0:8000`.
2. Sign in as `nikhil.rao` / `AIEngineer2026!` → the dashboard opens with demo data and alerts.
3. Click **Run health check** → green message with Gemini's reply and latency (requires the `GEMINI_API_KEY` secret).
4. In a private window, open the public site and ask Alderwick Assist a question, click 👍 or 👎, then type "I have chest pain".
5. Back on the dashboard choose **Live traffic only**: the chat request, the feedback, and the emergency block appear. Open the **Interaction log** to see each one.
6. Sign in as a patient or doctor and open `/staff/ai-operations/` → 403.

## 7. Limitations and what could go wrong

- **Cost is an estimate.** Rates are configurable defaults; update them to the current Gemini price list for the model in use.
- **Regex redaction is not perfect.** It can miss free-text identifiers such as a name or address typed into chat. That is why previews are short, why the chat tells users not to share private details, and why only AI engineers can read them. A production system would add a DLP service and a retention policy (e.g. delete previews after 30 days).
- **Feedback is optional,** so the helpful rate reflects the minority who click; treat it as a signal, not a score.
- **Keyword guardrails** (e.g. "emergency") can misfire on phrases like "not an emergency"; the guardrail panel exists to spot this.
- **SQLite and in-request aggregation** are fine for this app's scale; at production volume the metrics would move to scheduled rollups or a time-series store.
- **Demo data** is clearly flagged and can be excluded with the source filter or removed with `--clear`.

## 8. AI tools used

Claude (Anthropic) was used as a coding assistant to design and write the telemetry model, metrics, dashboard templates, tests and this documentation; every change was reviewed and tested locally.
