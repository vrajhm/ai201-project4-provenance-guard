import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from werkzeug.exceptions import TooManyRequests

try:
    from groq import Groq
except ImportError:  # Keeps local fallback usable before dependencies are installed.
    Groq = None

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
except ImportError:  # Lets syntax checks pass before requirements are installed.
    Limiter = None
    get_remote_address = None


load_dotenv()

DATA_DIR = Path("data")
AUDIT_LOG_PATH = DATA_DIR / "audit_log.jsonl"
CONTENT_STORE_PATH = DATA_DIR / "content_store.json"

LABELS = {
    "likely_ai": "Provenance Guard: This submission shows strong signals of AI-generated text. We are showing this as likely AI-assisted, with an option for the creator to appeal.",
    "likely_human": "Provenance Guard: This submission shows strong signals of human-written text. No AI-generated label is applied.",
    "uncertain": "Provenance Guard: This submission has mixed attribution signals. We are not labeling it as AI-generated unless further review provides more context.",
}

app = Flask(__name__)
_rate_limit_hits = {}
if Limiter is not None:
    limiter = Limiter(
        get_remote_address,
        app=app,
        default_limits=[],
        storage_uri="memory://",
    )
else:
    limiter = None


def submit_limit(route):
    if limiter is None:
        @wraps(route)
        def limited_route(*args, **kwargs):
            now = time.time()
            client_id = request.remote_addr or "local"
            hits = _rate_limit_hits.setdefault(client_id, [])
            recent_hits = [hit for hit in hits if now - hit < 86400]
            minute_hits = [hit for hit in recent_hits if now - hit < 60]
            if len(minute_hits) >= 10 or len(recent_hits) >= 100:
                return jsonify(
                    {
                        "error": "rate_limit_exceeded",
                        "message": "10 per minute;100 per day",
                    }
                ), 429
            recent_hits.append(now)
            _rate_limit_hits[client_id] = recent_hits
            return route(*args, **kwargs)

        return limited_route
    return limiter.limit("10 per minute;100 per day")(route)


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat()


def clamp_score(value):
    return max(0.0, min(1.0, round(float(value), 3)))


def append_audit_entry(entry):
    DATA_DIR.mkdir(exist_ok=True)
    with AUDIT_LOG_PATH.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(entry, sort_keys=True) + "\n")


def read_audit_entries(limit=25):
    if not AUDIT_LOG_PATH.exists():
        return []

    entries = []
    with AUDIT_LOG_PATH.open("r", encoding="utf-8") as log_file:
        for line in log_file:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries[-limit:]


def load_content_store():
    if not CONTENT_STORE_PATH.exists():
        return {}
    with CONTENT_STORE_PATH.open("r", encoding="utf-8") as store_file:
        try:
            return json.load(store_file)
        except json.JSONDecodeError:
            return {}


def save_content_store(store):
    DATA_DIR.mkdir(exist_ok=True)
    with CONTENT_STORE_PATH.open("w", encoding="utf-8") as store_file:
        json.dump(store, store_file, indent=2, sort_keys=True)


def local_llm_fallback(text):
    lower_text = text.lower()
    ai_phrases = [
        "it is important to note",
        "furthermore",
        "moreover",
        "in conclusion",
        "transformative",
        "stakeholders",
        "responsible deployment",
        "ethical implications",
    ]
    human_phrases = [
        "honestly",
        "lol",
        "kinda",
        "probably",
        "won't",
        "can't",
        "?",
    ]
    first_person_terms = {"i", "me", "my", "mine", "we", "our", "us"}
    words = tokenize(text)

    ai_hits = sum(1 for phrase in ai_phrases if phrase in lower_text)
    human_hits = sum(1 for marker in human_phrases if marker in lower_text)
    human_hits += sum(1 for word in words if word in first_person_terms)
    sentence_count = max(1, len(re.findall(r"[.!?]+", text)))
    word_count = max(1, len(re.findall(r"\b[\w']+\b", text)))
    average_sentence_length = word_count / sentence_count

    score = 0.45
    score += min(0.50, ai_hits * 0.10)
    score -= min(0.30, human_hits * 0.06)
    if average_sentence_length > 23:
        score += 0.12
    if average_sentence_length < 10:
        score -= 0.08

    return {
        "score": clamp_score(score),
        "source": "local_fallback",
        "rationale": "Local fallback used because Groq is not configured or unavailable.",
    }


def classify_with_groq(text):
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key or Groq is None:
        return local_llm_fallback(text)

    prompt = (
        "Assess whether this submitted writing reads as AI-generated or human-written. "
        "Return only JSON with keys score and rationale. score must be a number from "
        "0.0 to 1.0 where 1.0 means strongly AI-generated and 0.0 means strongly human-written.\n\n"
        f"Text:\n{text}"
    )

    try:
        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {
                    "role": "system",
                    "content": "You are a cautious attribution classifier. Return strict JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            max_tokens=180,
        )
        content = completion.choices[0].message.content
        parsed = json.loads(content)
        return {
            "score": clamp_score(parsed.get("score", 0.5)),
            "source": "groq",
            "rationale": str(parsed.get("rationale", "No rationale returned.")),
        }
    except Exception as exc:
        fallback = local_llm_fallback(text)
        fallback["rationale"] = f"Groq classification failed; using local fallback. Error: {exc}"
        return fallback


def tokenize(text):
    return re.findall(r"\b[\w']+\b", text.lower())


def split_sentences(text):
    sentences = [sentence.strip() for sentence in re.split(r"[.!?]+", text) if sentence.strip()]
    return sentences or [text.strip()]


def score_stylometry(text):
    words = tokenize(text)
    sentences = split_sentences(text)
    word_count = max(1, len(words))
    unique_words = len(set(words))
    sentence_lengths = [len(tokenize(sentence)) for sentence in sentences]
    average_sentence_length = sum(sentence_lengths) / max(1, len(sentence_lengths))
    variance = sum((length - average_sentence_length) ** 2 for length in sentence_lengths) / max(
        1, len(sentence_lengths)
    )
    type_token_ratio = unique_words / word_count
    punctuation_density = len(re.findall(r"[,;:]", text)) / word_count

    transition_phrases = [
        "it is important to note",
        "furthermore",
        "moreover",
        "in addition",
        "as a result",
        "therefore",
        "in conclusion",
    ]
    first_person_terms = {"i", "me", "my", "mine", "we", "our", "us"}
    contraction_count = len(re.findall(r"\b\w+'\w+\b", text.lower()))

    transition_hits = sum(1 for phrase in transition_phrases if phrase in text.lower())
    first_person_hits = sum(1 for word in words if word in first_person_terms)

    uniform_sentence_score = 1 - min(1.0, variance / 80)
    vocabulary_score = 1 - min(1.0, max(0.0, type_token_ratio - 0.45) / 0.35)
    punctuation_score = min(1.0, punctuation_density / 0.08)
    transition_score = min(1.0, transition_hits / 3)
    personal_detail_score = max(0.0, 1 - min(1.0, (first_person_hits + contraction_count) / 5))

    score = (
        uniform_sentence_score * 0.25
        + vocabulary_score * 0.20
        + punctuation_score * 0.15
        + transition_score * 0.20
        + personal_detail_score * 0.20
    )

    return {
        "score": clamp_score(score),
        "source": "local_heuristics",
        "metrics": {
            "word_count": word_count,
            "sentence_count": len(sentences),
            "average_sentence_length": round(average_sentence_length, 2),
            "sentence_length_variance": round(variance, 2),
            "type_token_ratio": round(type_token_ratio, 3),
            "punctuation_density": round(punctuation_density, 3),
            "transition_hits": transition_hits,
            "first_person_hits": first_person_hits,
            "contraction_count": contraction_count,
        },
    }


def score_attribution(llm_score, stylometric_score):
    ai_likelihood = clamp_score((0.60 * llm_score) + (0.40 * stylometric_score))

    if ai_likelihood >= 0.78:
        attribution = "likely_ai"
        confidence = ai_likelihood
    elif ai_likelihood <= 0.28:
        attribution = "likely_human"
        confidence = 1 - ai_likelihood
    else:
        attribution = "uncertain"
        confidence = 1 - abs(ai_likelihood - 0.5) * 2

    return {
        "ai_likelihood": ai_likelihood,
        "attribution": attribution,
        "confidence": clamp_score(confidence),
    }


def validate_submit_payload(payload):
    if not isinstance(payload, dict):
        return "Request body must be a JSON object."

    text = payload.get("text", "")
    creator_id = payload.get("creator_id", "")

    if not isinstance(text, str) or not text.strip():
        return "text is required and must be a non-empty string."
    if not isinstance(creator_id, str) or not creator_id.strip():
        return "creator_id is required and must be a non-empty string."
    return None


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "provenance-guard"})


@app.get("/")
def index():
    return jsonify(
        {
            "service": "provenance-guard",
            "message": "Provenance Guard API is running.",
            "endpoints": {
                "health": "GET /health",
                "submit": "POST /submit",
                "appeal": "POST /appeal",
                "log": "GET /log",
            },
        }
    )


@app.post("/submit")
@submit_limit
def submit():
    payload = request.get_json(silent=True)
    validation_error = validate_submit_payload(payload)
    if validation_error:
        return jsonify({"error": validation_error}), 400

    text = payload["text"].strip()
    creator_id = payload["creator_id"].strip()
    content_id = str(uuid.uuid4())
    llm_signal = classify_with_groq(text)
    stylometric_signal = score_stylometry(text)
    scoring = score_attribution(llm_signal["score"], stylometric_signal["score"])
    attribution = scoring["attribution"]
    confidence = scoring["confidence"]
    label = LABELS[attribution]

    response = {
        "content_id": content_id,
        "creator_id": creator_id,
        "attribution": attribution,
        "confidence": confidence,
        "ai_likelihood": scoring["ai_likelihood"],
        "label": label,
        "signals": {
            "llm": llm_signal,
            "stylometric": stylometric_signal,
        },
        "status": "classified",
    }

    store = load_content_store()
    store[content_id] = {
        "content_id": content_id,
        "creator_id": creator_id,
        "text_excerpt": text[:240],
        "attribution": attribution,
        "confidence": confidence,
        "ai_likelihood": scoring["ai_likelihood"],
        "label": label,
        "signals": response["signals"],
        "status": "classified",
        "created_at": utc_timestamp(),
    }
    save_content_store(store)

    append_audit_entry(
        {
            "timestamp": utc_timestamp(),
            "event_type": "submission_classified",
            "content_id": content_id,
            "creator_id": creator_id,
            "attribution": attribution,
            "confidence": confidence,
            "ai_likelihood": scoring["ai_likelihood"],
            "llm_score": llm_signal["score"],
            "llm_source": llm_signal["source"],
            "stylometric_score": stylometric_signal["score"],
            "stylometric_metrics": stylometric_signal["metrics"],
            "label": label,
            "status": "classified",
        }
    )

    return jsonify(response), 200


@app.get("/log")
def log():
    return jsonify({"entries": read_audit_entries()})


@app.post("/appeal")
def appeal():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    content_id = str(payload.get("content_id", "")).strip()
    creator_reasoning = str(payload.get("creator_reasoning", "")).strip()
    if not content_id:
        return jsonify({"error": "content_id is required."}), 400
    if not creator_reasoning:
        return jsonify({"error": "creator_reasoning is required."}), 400

    store = load_content_store()
    content_record = store.get(content_id)
    if content_record is None:
        return jsonify({"error": "No classified content found for that content_id."}), 404

    appeal_id = str(uuid.uuid4())
    content_record["status"] = "under_review"
    content_record["appeal"] = {
        "appeal_id": appeal_id,
        "creator_reasoning": creator_reasoning,
        "submitted_at": utc_timestamp(),
    }
    store[content_id] = content_record
    save_content_store(store)

    append_audit_entry(
        {
            "timestamp": utc_timestamp(),
            "event_type": "appeal_submitted",
            "appeal_id": appeal_id,
            "content_id": content_id,
            "creator_id": content_record["creator_id"],
            "creator_reasoning": creator_reasoning,
            "previous_attribution": content_record["attribution"],
            "previous_confidence": content_record["confidence"],
            "status": "under_review",
        }
    )

    return jsonify(
        {
            "appeal_id": appeal_id,
            "content_id": content_id,
            "status": "under_review",
            "message": "Appeal received. The content is now under review.",
        }
    )


@app.errorhandler(TooManyRequests)
def rate_limit_error(error):
    return jsonify({"error": "rate_limit_exceeded", "message": str(error.description)}), 429


if __name__ == "__main__":
    app.run(debug=True)
