# Provenance Guard Planning

## Product Goal

Provenance Guard is a backend service for writing platforms that need to give readers attribution context without pretending AI detection is perfect. A submitted text is scored by multiple independent signals, mapped into a confidence-aware label, saved to an audit log, and made appealable by the creator.

The system is intentionally conservative because a false positive against a human writer is more harmful than missing some AI-assisted work. High-confidence AI labels require both signals to point strongly toward AI generation. Borderline cases are labeled as uncertain and can be appealed.

## Architecture

```text
Submission flow
POST /submit
  -> validate JSON {text, creator_id}
  -> LLM signal
       raw text -> Groq classifier -> llm_score, rationale
  -> Stylometric signal
       raw text -> local metrics -> stylometric_score, metrics
  -> Confidence scoring
       signal scores -> combined ai_likelihood, confidence, attribution
  -> Transparency label
       attribution + confidence -> exact reader-facing label text
  -> Audit log
       decision + scores + label + status -> data/audit_log.jsonl
  -> Response
       content_id, attribution, confidence, label, signals, status

Appeal flow
POST /appeal
  -> validate JSON {content_id, creator_reasoning}
  -> find original decision
  -> update content status to under_review
  -> Audit log
       appeal + original decision + creator reasoning -> data/audit_log.jsonl
  -> Response
       appeal_id, content_id, status, message

Log review flow
GET /log
  -> read latest structured audit entries
  -> return JSON for grading evidence and local debugging
```

A submission moves from the API layer into two detection components: one semantic classifier and one structural classifier. Their scores are combined into a calibrated AI-likelihood score, which is translated into one of three reader-facing transparency labels before the decision is written to the audit log. Appeals do not reclassify automatically; they mark the content as under review and append the creator's reasoning next to the original decision.

## API Surface

| Endpoint | Method | Request | Response |
| --- | --- | --- | --- |
| `/submit` | POST | `{"text": "...", "creator_id": "..."}` | `content_id`, `creator_id`, `attribution`, `confidence`, `label`, `signals`, `status` |
| `/appeal` | POST | `{"content_id": "...", "creator_reasoning": "..."}` | `appeal_id`, `content_id`, `status`, `message` |
| `/log` | GET | none | `{"entries": [...]}` with recent structured audit events |
| `/health` | GET | none | service status |

## Detection Signals

### Signal 1: LLM-Based Attribution Classifier

- Measures: semantic and stylistic cues that a model can identify holistically, such as generic phrasing, overly balanced structure, repetitive transitional language, and lack of personal specificity.
- Tool: Groq `llama-3.3-70b-versatile` when `GROQ_API_KEY` is configured.
- Output: `llm_score`, a float from `0.0` to `1.0`, where `1.0` means the text reads strongly AI-generated and `0.0` means it reads strongly human-written.
- Blind spots: the LLM can over-trust polished formal human writing, and it may under-detect heavily edited AI text. If the API key is missing or the API fails, the implementation uses a transparent local fallback so the app still runs for grading.

### Signal 2: Stylometric Heuristics

- Measures: structural properties of the writing that can be computed locally: sentence length variance, type-token ratio, punctuation density, generic transition phrase density, and first-person specificity.
- Output: `stylometric_score`, a float from `0.0` to `1.0`, where higher means the text has more uniform, generic, AI-like structure.
- Why it helps: generated prose often has smoother sentence lengths, more balanced punctuation, and more generic transitions. Human casual writing often has irregular sentence lengths, contractions, fragments, and personal details.
- Blind spots: poems, formal essays, non-native English writing, very short excerpts, and intentionally polished human prose can look structurally uniform.

## Confidence Scoring

The system combines the two signals into one AI-likelihood score:

```text
ai_likelihood = (0.60 * llm_score) + (0.40 * stylometric_score)
```

The LLM signal receives more weight because it can evaluate semantic context, but the stylometric signal is large enough to move borderline cases. If the LLM is unavailable and the local fallback is used, the response includes `source: "local_fallback"` in the LLM signal details.

The confidence score returned to users is confidence in the final attribution category, not confidence that the text is AI. For example, an AI likelihood of `0.92` maps to high confidence in `likely_ai`, while `0.52` maps to low confidence and therefore an uncertain label.

Thresholds:

| AI likelihood | Attribution | Returned confidence | Label category |
| --- | --- | --- | --- |
| `>= 0.78` | `likely_ai` | AI likelihood | High-confidence AI |
| `<= 0.28` | `likely_human` | `1 - ai_likelihood` | High-confidence human |
| `0.29` to `0.77` | `uncertain` | `1 - abs(ai_likelihood - 0.5) * 2` | Uncertain |

An AI likelihood near `0.5` means the system is least able to separate AI from human authorship, so the final attribution should be `uncertain`. In that uncertain band, the returned confidence means confidence in the mixed-signal decision, not confidence that the text is AI-generated.

## Transparency Label Design

These exact strings must be returned by the API and documented in the README:

| Variant | Exact label text |
| --- | --- |
| High-confidence AI | "Provenance Guard: This submission shows strong signals of AI-generated text. We are showing this as likely AI-assisted, with an option for the creator to appeal." |
| High-confidence human | "Provenance Guard: This submission shows strong signals of human-written text. No AI-generated label is applied." |
| Uncertain | "Provenance Guard: This submission has mixed attribution signals. We are not labeling it as AI-generated unless further review provides more context." |

## Appeals Workflow

Any creator with the `content_id` can submit an appeal. The appeal requires `creator_reasoning`, which should explain why the creator believes the classification is wrong or missing context.

When an appeal is received, the system:

1. Looks up the original content decision by `content_id`.
2. Updates that content record's status to `under_review`.
3. Creates an appeal audit event with the appeal ID, content ID, creator reasoning, previous attribution, previous confidence, and timestamp.
4. Returns a confirmation message.

A human reviewer opening the appeal queue should see the original text excerpt, creator ID, original attribution, confidence score, both signal scores, label text, creator reasoning, and current status. This project stores that information in the audit log and content store; it does not implement a reviewer UI.

## Rate Limiting

The submit endpoint will use `10 per minute` and `100 per day` per client IP. This allows a normal creator to test several drafts quickly while blocking scripts that try to flood the detector. Appeals and log review are not rate-limited in this local grading version.

## Audit Log

The audit log will be a JSON Lines file at `data/audit_log.jsonl`. Each submission event records:

- timestamp
- event type
- content ID
- creator ID
- attribution
- confidence
- AI likelihood
- individual signal scores and details
- label text
- status

Each appeal event records:

- timestamp
- event type
- appeal ID
- content ID
- creator reasoning
- previous attribution
- previous confidence
- status

## Anticipated Edge Cases

- Short poems with repetition: stylometric metrics may treat repetition and low vocabulary diversity as AI-like even when the form is intentionally poetic.
- Formal human essays: polished academic or policy writing may use balanced sentences and generic transitions, making it look more AI-like than casual writing.
- Non-native English writing: direct phrasing and repeated sentence structures may be misread as generated text, so uncertain labels and appeals are important.
- Heavily edited AI output: a creator could add personal details and irregular structure to reduce both signals, causing a false negative.

## AI Tool Plan

### M3: Submission Endpoint and First Signal

- Spec sections to provide: Architecture, API Surface, Signal 1.
- Request: generate a Flask skeleton, `/submit` route stub, JSON validation, Groq classifier function, and structured audit helper.
- Verification: run `/health`, call the signal function directly with two inputs, submit text with `curl`, confirm response includes `content_id`, attribution, placeholder confidence or first signal score, and inspect `/log`.

### M4: Second Signal and Confidence Scoring

- Spec sections to provide: Detection Signals, Confidence Scoring, Architecture.
- Request: generate stylometric scoring function, combined scoring function, and tests or sample commands for four inputs.
- Verification: check that clearly AI-like text scores higher than casual human text, borderline examples land in the uncertain range, and audit entries include both individual signal scores.

### M5: Production Layer

- Spec sections to provide: Transparency Label Design, Appeals Workflow, Rate Limiting, Audit Log, Architecture.
- Request: generate label mapping, `/appeal` route, status update logic, Flask-Limiter setup, and final log shape.
- Verification: confirm all three label variants are reachable, appeal changes status to `under_review`, `/log` shows submission and appeal events, and rapid submission requests trigger HTTP 429.
