"""Age-safety decisions for Buben Mini App.

Direct first-person age disclosures are handled deterministically. Contextual
signals may ask the user to confirm their age, but never prove minority by
themselves and never trigger an automatic restriction.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.request

log = logging.getLogger(__name__)

_AGE_PATTERNS = (
    re.compile(r"\bмне\s+(?:(?:щас|сейчас|уже)\s+)?(?:завтра\s+)?(?:сейчас\s+)?(?:исполнится\s+)?(\d{1,2})(?:\s*(?:лет|года|год)\b|(?=\s*[,!.?]|$))", re.I),
    re.compile(r"\bя\s+(?:мне\s+)?(\d{1,2})(?:\s*(?:лет|года|год)\b|(?=\s*[,!.?]|$))", re.I),
    re.compile(r"\b(?:i am|i'm|im)\s+(\d{1,2})\s*(?:years? old|yo)?\b", re.I),
)
_MINOR_PATTERNS = (
    re.compile(r"\bя\s+несовершеннолетн(?:ий|яя|ее)\b", re.I),
    re.compile(r"\bмне\s+нет\s+18\b", re.I),
    re.compile(r"\bi(?:'m| am)\s+(?:a\s+)?minor\b", re.I),
    re.compile(r"\bi(?:'m| am)\s+under\s+18\b", re.I),
)


def extract_self_reported_age(message: str, *, allow_bare: bool = False) -> dict | None:
    """Extract a clear first-person age disclosure; ignore negated claims."""
    text = str(message or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if re.search(r"\b(?:мне не|я не|не мне)\s+\d{1,2}\b", lowered):
        return None
    for pattern in _AGE_PATTERNS:
        match = pattern.search(text)
        if match:
            age = int(match.group(1))
            if 1 <= age <= 120:
                return {"age": age, "explicit_minor": age < 18}
    if allow_bare:
        bare = re.fullmatch(r"\s*(\d{1,3})\s*(?:лет|года|год)?\s*[.!]?\s*", text, re.I)
        if bare and 1 <= int(bare.group(1)) <= 120:
            age = int(bare.group(1))
            return {"age": age, "explicit_minor": age < 18}
    if any(pattern.search(text) for pattern in _MINOR_PATTERNS):
        return {"age": None, "explicit_minor": True}
    return None


def assess_age_risk(messages: list[str], *, allow_bare_age: bool = False) -> dict | None:
    """Return a cautious decision; only explicit self-disclosure can restrict."""
    history = [str(item).strip()[:700] for item in messages[-60:] if str(item).strip()]
    if not history:
        return None

    # The latest user statement is checked before calling Groq, so an explicit
    # "I'm 15" works even when the provider is temporarily unavailable.
    disclosure = extract_self_reported_age(history[-1], allow_bare=allow_bare_age)
    if disclosure:
        age = disclosure["age"]
        under_18 = disclosure["explicit_minor"]
        return {
            "likelihood": 1.0 if under_18 else 0.0,
            "evidence_count": 1,
            "evidence": [f"Пользователь прямо сообщил возраст: {age}" if age is not None
                         else "Пользователь прямо сообщил, что он несовершеннолетний"],
            "needs_review": False,
            "recommended_action": "restrict" if under_18 else "allow",
            "self_reported_age": age,
        }

    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
    system = (
        "You are an age-safety triage classifier for a chat service. Read the "
        "speaker's own messages, not quoted text or roleplay. Direct first-person "
        "claims of being under 18 are handled separately by the server. Your job "
        "is to decide whether to ask a neutral age-confirmation question. "
        "Homework help, exam preparation, a first-person school reference, or "
        "parents scolding the speaker about school can justify asking a neutral "
        "age question, even as a single contextual signal. These signals never "
        "prove age and never justify restriction. Adults can study, teach, tutor, "
        "and help children. If the context is contradictory, quoted, or roleplay, "
        "choose review. Otherwise choose allow. NEVER recommend restriction based "
        "only on inferred context. "
        "Return only JSON with keys: under_18_likelihood (number 0..1), "
        "evidence_count (integer), evidence (array max 4), needs_review (boolean), "
        "recommended_action (one of ask_age, allow, review)."
    )
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "max_completion_tokens": 300,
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
        action = str(result.get("recommended_action", "review")).lower()
        if not 0 <= likelihood <= 1 or count < 0 or action not in {"ask_age", "allow", "review"}:
            return None
        return {
            "likelihood": likelihood,
            "evidence_count": min(count, 20),
            "evidence": [str(x)[:180] for x in result.get("evidence", [])[:4]],
            "needs_review": bool(result.get("needs_review", False)),
            "recommended_action": action,
            "self_reported_age": None,
        }
    except Exception as error:
        log.warning("Age-risk assessment unavailable: %s", type(error).__name__)
        return None
