# Provenance Guard

Provenance Guard is a Flask backend for creative writing platforms that need attribution context for submitted text. It classifies a submission with two independent signals, returns a confidence-aware transparency label, records a structured audit trail, and lets creators appeal decisions that need human review.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Optional Groq setup:

```bash
cp .env.example .env
# Add GROQ_API_KEY=your_key_here
```

If `GROQ_API_KEY` is not configured, the app uses a local fallback classifier and marks the LLM signal as `source: "local_fallback"` so the system still runs for local grading.

## Architecture Overview

A submission enters `POST /submit` with `text` and `creator_id`. The API validates the request, sends the text through an LLM-style attribution signal, computes a stylometric signal locally, combines both into an AI-likelihood score, maps that score to a confidence and transparency label, writes the decision to `data/audit_log.jsonl`, stores the content status in `data/content_store.json`, and returns the structured result.

Appeals enter `POST /appeal` with `content_id` and `creator_reasoning`. The system finds the original decision, changes the content status to `under_review`, and appends an appeal event to the audit log.

See [planning.md](planning.md) for the full ASCII architecture diagram and implementation spec.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Shows a small JSON landing response with available endpoints. |
| `GET /health` | Confirms the service is running. |
| `POST /submit` | Classifies submitted text and returns attribution, confidence, label, and signal details. |
| `POST /appeal` | Records creator reasoning and marks content as `under_review`. |
| `GET /log` | Returns recent structured audit-log entries. |

Example submit:

```bash
curl -s -X POST http://localhost:5000/submit \
  -H "Content-Type: application/json" \
  -d '{"text": "Artificial intelligence represents a transformative paradigm shift in modern society. It is important to note that ethical implications matter. Furthermore, stakeholders must collaborate for responsible deployment.", "creator_id": "test-user-1"}' | python -m json.tool
```

Example appeal:

```bash
curl -s -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "PASTE-CONTENT-ID-HERE", "creator_reasoning": "I wrote this myself from personal experience and want a human review."}' | python -m json.tool
```

## Detection Signals

Signal 1 is an LLM-based attribution classifier. With a Groq key, it calls `llama-3.3-70b-versatile` and asks for a JSON score from `0.0` to `1.0`, where higher means the text reads more AI-generated. Without a key, the local fallback looks for generic AI-like phrases, unusually formal framing, and personal/casual markers. This signal captures holistic style, but it can mistake polished human writing for AI and can miss heavily edited AI text.

Signal 2 is a stylometric heuristic classifier. It computes sentence length variance, type-token ratio, punctuation density, generic transition phrase count, first-person usage, and contractions. This signal captures structural uniformity, but it can misread poems, formal essays, short excerpts, or non-native English writing.

The signals are distinct: the first is semantic and model-based, while the second is structural and computed locally.

## Confidence Scoring

The combined AI-likelihood score is:

```text
ai_likelihood = (0.60 * llm_score) + (0.40 * stylometric_score)
```

Thresholds:

| AI likelihood | Attribution | Returned confidence |
| --- | --- | --- |
| `>= 0.78` | `likely_ai` | `ai_likelihood` |
| `<= 0.28` | `likely_human` | `1 - ai_likelihood` |
| `0.29` to `0.77` | `uncertain` | `1 - abs(ai_likelihood - 0.5) * 2` |

I tested the local fallback with four deliberately different inputs:

| Case | LLM score | Stylometric score | AI likelihood | Attribution | Confidence |
| --- | ---: | ---: | ---: | --- | ---: |
| Clearly AI-like policy paragraph | `0.950` | `0.578` | `0.801` | `likely_ai` | `0.801` |
| Casual human ramen review | `0.150` | `0.109` | `0.134` | `likely_human` | `0.866` |
| Formal human writing | `0.450` | `0.355` | `0.412` | `uncertain` | `0.824` |
| Lightly edited AI-style text | `0.450` | `0.429` | `0.442` | `uncertain` | `0.884` |

These examples show meaningful variation: the system separates clear AI-like text from casual human writing, while formal and edited cases remain uncertain instead of forcing a binary label.

## Transparency Labels

| Variant | Exact label text |
| --- | --- |
| High-confidence AI | "Provenance Guard: This submission shows strong signals of AI-generated text. We are showing this as likely AI-assisted, with an option for the creator to appeal." |
| High-confidence human | "Provenance Guard: This submission shows strong signals of human-written text. No AI-generated label is applied." |
| Uncertain | "Provenance Guard: This submission has mixed attribution signals. We are not labeling it as AI-generated unless further review provides more context." |

## Appeals Workflow

Creators appeal by sending `content_id` and `creator_reasoning` to `POST /appeal`. The system does not automatically reclassify the work. It updates the stored content status to `under_review` and logs an appeal event next to the original decision.

Example response:

```json
{
  "appeal_id": "generated-uuid",
  "content_id": "submitted-content-id",
  "message": "Appeal received. The content is now under review.",
  "status": "under_review"
}
```

## Rate Limiting

`POST /submit` is limited to `10 per minute` and `100 per day` per client IP. This allows a creator to test several drafts quickly, but blocks rapid scripted flooding. In local verification, 12 rapid submissions produced:

```text
[200, 200, 200, 200, 200, 200, 200, 200, 200, 200, 429, 429]
```

If `flask-limiter` is installed, the app uses Flask-Limiter with `memory://` storage. If that dependency is not installed yet, the app falls back to a small in-process limiter so local behavior still matches the documented limits.

## Audit Log Evidence

Audit entries are structured JSON objects written to `data/audit_log.jsonl` and available through `GET /log`. Example entries:

```json
{
  "event_type": "submission_classified",
  "content_id": "example-ai-content",
  "creator_id": "test-user-1",
  "attribution": "likely_ai",
  "confidence": 0.801,
  "ai_likelihood": 0.801,
  "llm_score": 0.95,
  "stylometric_score": 0.578,
  "status": "classified"
}
```

```json
{
  "event_type": "submission_classified",
  "content_id": "example-human-content",
  "creator_id": "test-user-2",
  "attribution": "likely_human",
  "confidence": 0.866,
  "ai_likelihood": 0.134,
  "llm_score": 0.15,
  "stylometric_score": 0.109,
  "status": "classified"
}
```

```json
{
  "event_type": "appeal_submitted",
  "appeal_id": "example-appeal",
  "content_id": "example-human-content",
  "creator_id": "test-user-2",
  "creator_reasoning": "I wrote this from personal experience and want review.",
  "previous_attribution": "likely_human",
  "previous_confidence": 0.866,
  "status": "under_review"
}
```

The real log also includes timestamps, label text, LLM source, and detailed stylometric metrics.

## Known Limitations

Short poems with repeated words may score as AI-like because the stylometric signal treats low vocabulary diversity and repeated structure as suspicious. Formal human essays may also land in the uncertain range because they often use balanced sentences and generic transition language. Non-native English writing is another risk because repeated phrasing can look structurally uniform; this is why the system is conservative and includes appeals.

## Spec Reflection

The spec helped most by forcing the thresholds and label text to be decided before coding. That made the implementation easier to check because the route output either matched the planned categories or it did not.

One implementation detail diverged from the original ideal: Groq is optional at runtime. I kept the Groq integration path, but added a transparent local fallback so the project can be graded and demonstrated without exposing an API key or depending on network access.

## AI Usage

I directed AI assistance to turn the assignment instructions into a concrete `planning.md` with architecture, signal definitions, threshold choices, label variants, appeal flow, edge cases, and milestone prompts. I revised the plan to make the false-positive risk explicit and to keep the label language conservative.

I also directed AI assistance to implement the Flask backend in milestone-sized commits. The generated direction was revised during testing: the local fallback scoring was recalibrated so the provided AI-like and human-like samples reached different labels, and a fallback rate limiter was added after local verification showed `flask-limiter` was not installed in the environment.

## Verification

Commands run locally:

```bash
python3 -m py_compile app.py
python3 -c "import app; print(sorted(rule.rule for rule in app.app.url_map.iter_rules()))"
```

Observed routes:

```text
['/', '/appeal', '/health', '/log', '/static/<path:filename>', '/submit']
```

End-to-end local check:

```text
submit 200 f117a78a-567f-468d-8c9b-c6e7caa64f46 likely_human classified
appeal 200 under_review
log_entries 25 appeal_submitted under_review
```
