# Evan Zaccardi — Patient AI Assistant Feature Justification

For my part of the project, I worked on the patient-facing AI assistant and the Find the Right Doctor feature. I wanted to make the healthcare website easier to use, especially for people who are not sure where to start. Instead of searching through different pages, patients can ask the chatbot a question and get help finding appointment information or the right section of the website.

I also improved the doctor-finding feature so it uses specialties that are actually listed in our application's provider directory. For example, someone looking for skin-related care can be directed to available dermatology providers rather than getting a made-up recommendation. Patients can still filter providers by insurance, location, and other preferences.

Another important part of my work was making the assistant safer. It does not diagnose medical problems, it directs emergencies to appropriate help, and users must sign in to see their own appointments. The chatbot also reports activity to our AI Engineer Dashboard so the team can monitor how it performs.

Overall, this makes our application more convenient, helpful, and responsible.

**Word count: 182** (excluding heading and this line).

## Verification

- Branch: `evan/patient-assistant-improvements`
- Changes: `public/views.py`, `templates/layouts/public.html`
- Tests added: `public/test_assistant.py`
- Run in Codespaces after updating the branch: `python manage.py migrate` then `python manage.py test public.test_assistant public.tests aiops.tests`
- Gemini API calls need `GEMINI_API_KEY` to test live responses.
- Tests have been added but have not yet been executed in a Python environment; merge only after they pass.
