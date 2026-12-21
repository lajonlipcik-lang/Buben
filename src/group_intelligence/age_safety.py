"""Privacy-conscious age-risk assessment for Buben Mini App.

This is a probabilistic safety signal, not proof of a person's age. The classifier
must rely on repeated, explicit school-age context across messages; homework help
alone is not sufficient evidence.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request

log = logging.getLogger(__name__)


def assess_age_risk(messages: list[str]) -> dict | None:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key or not messages:
        return None
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
    history = [str(item).strip()[:700] for item in messages[-60:] if str(item).strip()]
    system = (
        "You are a cautious age-safety classifier for a chat service. Estimate only "
        "whether the conversation contains strong, repeated evidence that the account "
        "holder is under 18. Do not infer age from writing style, grammar, interests, "
        "games, school questions, or a single request for homework help. Adults can "
        "study, teach, tutor, and help children. Strong evidence means multiple "
        "independent first-person statements or a consistent school-grade context "
        "clearly belonging to the speaker. Distinguish quoted text and roleplay from "
        "the speaker's own statements. Return only JSON with keys: "
        "under_18_likelihood (number 0..1), evidence_count (integer), "
        "evidence (array of short paraphrases, max 4), needs_review (boolean). "
        "If uncertain, use a low likelihood and needs_review=false."
    )
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "max_completion_tokens": 250,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(history, ensure_ascii=False)},
        ],
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "BubenTelegramBot/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            body = json.loads(response.read().decode("utf-8"))
        raw = body["choices"][0]["message"].get("content", "")
        result = json.loads(raw)
        likelihood = float(result.get("under_18_likelihood", 0))
        count = int(result.get("evidence_count", 0))
        if not 0 <= likelihood <= 1 or count < 0:
            return None
        return {
            "likelihood": likelihood,
            "evidence_count": min(count, 20),
            "evidence": [str(x)[:180] for x in result.get("evidence", [])[:4]],
            "needs_review": bool(result.get("needs_review", False)),
        }
    except Exception as error:
        log.warning("Age-risk assessment unavailable: %s", type(error).__name__)
        return None
