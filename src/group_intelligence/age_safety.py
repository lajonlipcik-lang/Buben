"""Context-aware age checks for the Buben Mini App.

Groq may request an age clarification, but only an explicit first-person
self-report can trigger a restriction. Contextual clues are never proof.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.request

log = logging.getLogger(__name__)

_AGE_PATTERNS = (
    re.compile(r"\bмне\s+(?:(?:щас|сейчас|уже)\s+)?(?:завтра\s+)?(?:сейчас\s+)?(?:исполнится\s+)?(\d{1,3})(?:\s*(?:лет|года|год)\b|(?=\s*(?:будет|исполнится|[,!.?]|$)))", re.I),
    re.compile(r"\bя\s+(?:мне\s+)?(\d{1,3})(?:\s*(?:лет|года|год)\b|(?=\s*[,!.?]|$))", re.I),
    re.compile(r"\b(?:i am|i'm|im)\s+(\d{1,3})\s*(?:years? old|yo)?\b", re.I),
)
_MINOR_PATTERNS = (
    re.compile(r"\bя\s+несовершеннолетн(?:ий|яя|ее)\b", re.I),
    re.compile(r"\bмне\s+нет\s+18\b", re.I),
    re.compile(r"\bi(?:'m| am)\s+(?:a\s+)?minor\b", re.I),
    re.compile(r"\bi(?:'m| am)\s+under\s+18\b", re.I),
)
_REPORTED_BY_OTHER = re.compile(
    r"\b(?:он|она|они|друг|подруга|брат|сестра|сын|дочь|персонаж|герой)\b"
    r".{0,45}\b(?:сказал|сказала|сказали|написал|написала|говорит|ответил|ответила)\b",
    re.I,
)
_QUOTE_MARKS = ('"', "'", "«", "»", "“", "”")


def extract_self_reported_age(message: str, *, allow_bare: bool = False) -> dict | None:
    """Extract an unambiguous first-person age statement or an answer to a pending question."""
    text = str(message or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if _REPORTED_BY_OTHER.search(lowered):
        return None

    for pattern in _AGE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        # Do not treat a quoted example or hypothetical as the user's own age.
        before = text[:match.start()]
        after = text[match.end():]
        quoted = (
            ('"' in before and '"' in after)
            or ("'" in before and "'" in after)
            or ("«" in before and "»" in after)
            or ("“" in before and "”" in after)
        )
        if quoted:
            continue
        if re.search(r"\b(?:если бы|допустим|представим|цитирую|например)\b", before, re.I):
            continue
        age = int(match.group(1))
        if 1 <= age <= 120:
            # "Мне завтра исполнится 18" means the user is still 17 today.
            future_eighteenth = age == 18 and (
                re.search(r"\bмне\s+(?:завтра|скоро|через\s+\w+)\b.{0,35}\b(?:исполнится|будет)\s+18\b", text, re.I)
                or re.search(r"\bмне\s+18\s+(?:исполнится|будет)\s+(?:завтра|скоро|через\s+\w+)\b", text, re.I)
            )
            if future_eighteenth:
                return {"age": 17, "explicit_minor": True}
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
    """Ask Groq to assess context; server-side code alone enforces restrictions."""
    history = [str(item).strip()[:700] for item in messages[-60:] if str(item).strip()]
    if not history:
        return None

    disclosure = extract_self_reported_age(history[-1], allow_bare=allow_bare_age)
    if disclosure:
        age = disclosure["age"]
        under_18 = disclosure["explicit_minor"]
        return {
            "likelihood": 1.0 if under_18 else 0.0,
            "evidence_count": 1,
            "evidence": [
                f"Пользователь прямо сообщил возраст: {age}" if age is not None
                else "Пользователь прямо сообщил, что он несовершеннолетний"
            ],
            "needs_review": False,
            "recommended_action": "restrict" if under_18 else "allow",
            "self_reported_age": age,
            "explicit_minor_disclosure": under_18 and age is None,
        }

    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
    system = (
        "You are the contextual age-check decision-maker for a chat service. "
        "Read up to 60 messages written by the same user and reason about the "
        "overall conversation, not isolated keywords. Your task is to decide "
        "whether there is a reasonable possibility that the speaker is under 18. "
        "If there is any meaningful contextual reason to suspect this, choose "
        "ask_age now; do not wait for multiple clues or a numeric threshold. "
        "MANDATORY RULE: if the speaker says or clearly implies that they "
        "personally study in a school grade, choose ask_age immediately, even "
        "when this is the only contextual clue. This includes short contextual "
        "replies such as '7 класс' when the surrounding dialogue makes clear "
        "they are answering about their own school level, and statements such "
        "as 'я в 7 классе' or 'учусь в седьмом'. Do not continue tutoring or "
        "ask what exact exercise they need before asking their age. The next "
        "assistant response must be the neutral age question. Examples that "
        "can justify asking also include the speaker describing their own "
        "school lessons, homework, exams, parents supervising schoolwork, or "
        "being treated as a school-age child. A single homework request with "
        "no other context is not enough by itself. Adults can study, teach, "
        "tutor, help children, and discuss school. These clues NEVER prove age "
        "and NEVER justify restriction. If a grade or school context refers "
        "to another person, fiction, or a hypothetical, do not treat it as "
        "the speaker's own context. "
        "Distinguish the speaker's own life from quoted text, jokes, fiction, "
        "roleplay, hypothetical examples, and stories about other people. "
        "If the context is ambiguous or contradictory, choose review, not "
        "restriction. Only a clear first-person statement of the user's own "
        "age is handled by the server outside this classifier. Never infer an "
        "exact age from writing style, grammar, interests, or a single topic. "
        "Return JSON only with keys: under_18_likelihood (number 0..1), "
        "evidence_count (integer), evidence (array max 4 short explanations), "
        "needs_review (boolean), recommended_action (ask_age, allow, or review), "
        "self_reported_age (integer or null), age_answer_confidence (number 0..1). "
        "Do not return restrict; only the server may enforce a restriction after "
        "a clear self-reported age under 18."
    )
    if allow_bare_age:
        system += (
            "IMPORTANT: the user is replying to a direct age question from the assistant. "
            "Interpret the latest message as a natural conversational answer, not as a "
            "strict numeric form. Examples of clear answers include 'Ну 17', '17 мне', "
            "'мне 17', '17 лет', 'мне семнадцать', 'мне уже 18', and similar natural "
            "wording. Use the surrounding messages to determine whether the age refers "
            "to the speaker. If the latest message clearly states the speaker's age, "
            "return that integer in self_reported_age and set age_answer_confidence "
            "to at least 0.9. If it is a quote, joke, hypothetical, refers to someone "
            "else, or remains unclear, return null and confidence 0. Do not guess. "
            "This age-answer interpretation applies only because an age question is "
            "pending; never extract a number from an unrelated message."
        )
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "max_completion_tokens": 350,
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
        if (not 0 <= likelihood <= 1 or count < 0
                or action not in {"ask_age", "allow", "review"}):
            return None
        evidence = result.get("evidence", [])
        reported_age = result.get("self_reported_age")
        answer_confidence = float(result.get("age_answer_confidence", 0) or 0)
        if allow_bare_age and reported_age is not None:
            if (isinstance(reported_age, bool) or not isinstance(reported_age, int)
                    or not 1 <= reported_age <= 120
                    or not 0.9 <= answer_confidence <= 1):
                return None
            under_18 = reported_age < 18
            return {
                "likelihood": 1.0 if under_18 else 0.0,
                "evidence_count": 1,
                "evidence": [f"Пользователь подтвердил возраст: {reported_age}"],
                "needs_review": False,
                "recommended_action": "restrict" if under_18 else "allow",
                "self_reported_age": reported_age,
                "explicit_minor_disclosure": under_18,
            }
        if not isinstance(evidence, list):
            return None
        return {
            "likelihood": likelihood,
            "evidence_count": min(count, 20),
            "evidence": [str(item)[:180] for item in evidence[:4]],
            "needs_review": bool(result.get("needs_review", False)),
            "recommended_action": action,
            "self_reported_age": None,
            "explicit_minor_disclosure": False,
        }
    except Exception as error:
        log.warning("Age-risk assessment unavailable: %s", type(error).__name__)
        return None
