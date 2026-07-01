import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, request

try:
    from groq import Groq
except ImportError:  # Keeps local fallback usable before dependencies are installed.
    Groq = None


load_dotenv()

DATA_DIR = Path("data")
AUDIT_LOG_PATH = DATA_DIR / "audit_log.jsonl"

app = Flask(__name__)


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
    human_markers = [
        "honestly",
        "i ",
        "my ",
        "me ",
        "lol",
        "kinda",
        "probably",
        "won't",
        "can't",
        "?",
    ]

    ai_hits = sum(1 for phrase in ai_phrases if phrase in lower_text)
    human_hits = sum(1 for marker in human_markers if marker in lower_text)
    sentence_count = max(1, len(re.findall(r"[.!?]+", text)))
    word_count = max(1, len(re.findall(r"\b[\w']+\b", text)))
    average_sentence_length = word_count / sentence_count

    score = 0.45
    score += min(0.35, ai_hits * 0.08)
    score -= min(0.30, human_hits * 0.06)
    if average_sentence_length > 23:
        score += 0.10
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


def attribution_from_llm_score(score):
    if score >= 0.65:
        return "likely_ai"
    if score <= 0.35:
        return "likely_human"
    return "uncertain"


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


@app.post("/submit")
def submit():
    payload = request.get_json(silent=True)
    validation_error = validate_submit_payload(payload)
    if validation_error:
        return jsonify({"error": validation_error}), 400

    text = payload["text"].strip()
    creator_id = payload["creator_id"].strip()
    content_id = str(uuid.uuid4())
    llm_signal = classify_with_groq(text)
    attribution = attribution_from_llm_score(llm_signal["score"])
    confidence = llm_signal["score"] if attribution == "likely_ai" else 1 - llm_signal["score"]
    confidence = clamp_score(confidence)

    response = {
        "content_id": content_id,
        "creator_id": creator_id,
        "attribution": attribution,
        "confidence": confidence,
        "label": "Placeholder label; full transparency labels are implemented in Milestone 5.",
        "signals": {
            "llm": llm_signal,
        },
        "status": "classified",
    }

    append_audit_entry(
        {
            "timestamp": utc_timestamp(),
            "event_type": "submission_classified",
            "content_id": content_id,
            "creator_id": creator_id,
            "attribution": attribution,
            "confidence": confidence,
            "llm_score": llm_signal["score"],
            "llm_source": llm_signal["source"],
            "status": "classified",
        }
    )

    return jsonify(response), 200


@app.get("/log")
def log():
    return jsonify({"entries": read_audit_entries()})


if __name__ == "__main__":
    app.run(debug=True)
