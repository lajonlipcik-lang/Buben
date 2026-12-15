"""Deterministic TXT training: extract clean adjacent-turn examples without fuzzy intent guesses."""
from __future__ import annotations

import re
import base64
import random

from .analysis.lexicon import classify_phrase, normalize_phrase

_TOKEN = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_SPEAKER = re.compile(r"^\s*([A-Za-zА-Яа-яЁё][\wА-Яа-яЁё .'-]{0,30}):\s*(.*)$")
_FOLLOWUP = re.compile(
    r"\b(он|она|оно|они|это|этот|эта|эти|тот|та|те|его|ее|её|их|там|туда|такой|такая|такое|а этот|а эта|а тот)\b",
    re.IGNORECASE,
)
_STOPWORDS = {
    "а", "без", "бы", "был", "была", "были", "быть", "в", "вам", "вас",
    "ведь", "во", "вот", "все", "всё", "вы", "где", "да", "даже", "для", "какая", "какие", "какой", "какое", "какого", "какому", "какую", "который",
    "до", "его", "ее", "её", "если", "же", "за", "и", "из", "или", "им",
    "их", "к", "как", "ко", "когда", "кто", "ли", "мне", "много", "мы",
    "на", "над", "надо", "нам", "нас", "не", "него", "нее", "неё", "нет",
    "ни", "но", "ну", "о", "об", "один", "она", "они", "оно", "он", "от",
    "очень", "по", "под", "при", "про", "с", "сам", "сама", "себя", "со",
    "так", "там", "те", "то", "тоже", "ты", "у", "уж", "уже", "хотя",
    "чего", "чем", "что", "чтобы", "эта", "эти", "это", "этот", "я",
}


def _speaker_and_utterance(line: str) -> tuple[str | None, str]:
    line = line.strip().lstrip("\ufeff")
    match = _SPEAKER.match(line)
    if match:
        speaker = " ".join(match.group(1).casefold().split())
        line = match.group(2).strip()
    else:
        speaker = None
    return speaker, re.sub(r"\s+", " ", line).strip(" \t-–—")


def _is_dialogue_boundary(line: str) -> bool:
    value = line.strip().lstrip("#").strip()
    return bool(
        re.fullmatch(r"[-_=*~]{3,}", value)
        or re.match(r"^(?:диалог|разговор|сцена)\s*#?\d+\b", value, re.I)
    )


def _is_separator_or_metadata(line: str) -> bool:
    value = line.strip()
    if not value:
        return True
    if value.startswith(("#", "//", "```")):
        return True
    if re.fullmatch(r"[-_=*~]{3,}", value):
        return True
    if re.match(r"^(?:диалог|разговор|сцена)\s*#?\d+\s*[:.]?\s*$", value, re.I):
        return True
    if re.match(r"^(?:тема|описание|участники|примечание)\s*:", value, re.I):
        return True
    return False


def sanitize_shared_text(text: str) -> str:
    """Remove common direct contact identifiers before text enters the shared corpus."""
    value = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+", "[ссылка скрыта]", text, flags=re.I)
    value = re.sub(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}", "[почта скрыта]", value)
    value = re.sub(r"(?<!\w)@[A-Za-z0-9_]{3,}", "[имя скрыто]", value)
    value = re.sub(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)", "[номер скрыт]", value)
    return re.sub(r"\s+", " ", value).strip()



def _encode_context_intent(intent: str, context: str) -> str:
    context = sanitize_shared_text(context)
    if not context:
        return intent
    encoded = base64.urlsafe_b64encode(context.encode("utf-8")).decode("ascii").rstrip("=")
    return "ctx1:" + encoded + ":" + intent


def _decode_context_intent(value: str) -> tuple[str, str]:
    if not value.startswith("ctx1:"):
        return "", value
    try:
        _, encoded, intent = value.split(":", 2)
        encoded += "=" * (-len(encoded) % 4)
        context = base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8")
        return context, intent
    except (ValueError, UnicodeError):
        return "", value


def extract_pairs(text: str, *, max_pairs: int = 50000) -> list[tuple[str, str, str]]:
    """Extract adjacent turns; skip metadata, repeated same-speaker turns and bad limits."""
    if max_pairs < 1:
        raise ValueError("max_pairs должен быть не меньше 1")
    segments: list[list[tuple[str | None, str]]] = []
    current: list[tuple[str | None, str]] = []
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        # In Claude's corpus, a blank line separates independent dialogues.
        # Never create a training pair across that boundary.
        if not raw_line.strip() or _is_dialogue_boundary(raw_line):
            if current:
                segments.append(current)
                current = []
            continue
        if _is_separator_or_metadata(raw_line):
            continue
        speaker, utterance = _speaker_and_utterance(raw_line)
        # Lines such as "Участник 1: *завтра" are spelling corrections,
        # not conversational turns. Treat them as a boundary so the turn
        # before the correction is not paired with a later unrelated reply.
        if re.match(r"^\*\s*\S", utterance):
            if current:
                segments.append(current)
                current = []
            continue
        if 2 <= len(utterance) <= 500:
            current.append((speaker, utterance))
    if current:
        segments.append(current)

    pairs: list[tuple[str, str, str]] = []
    for lines in segments:
        for index in range(len(lines) - 1):
            prompt_speaker, prompt = lines[index]
            reply_speaker, reply = lines[index + 1]
            if prompt_speaker and reply_speaker and prompt_speaker == reply_speaker:
                continue
            if normalize_phrase(prompt) == normalize_phrase(reply):
                continue
            previous_context = lines[index - 1][1] if index > 0 else ""
            entry = classify_phrase(prompt)
            intent = _encode_context_intent(entry.intent if entry else "", previous_context)
            pairs.append((prompt, reply, intent))
            if len(pairs) >= max_pairs:
                return pairs
    return pairs


def _tokens(text: str) -> set[str]:
    return {
        token.replace("ё", "е")
        for token in _TOKEN.findall(text.casefold())
        if len(token) > 1 and token.replace("ё", "е") not in _STOPWORDS
    }


def choose_reply(text: str, examples: list[dict], *, context: str = "") -> str | None:
    """Choose only a close lexical match or a context-supported short follow-up."""
    normalized = normalize_phrase(text)
    if not normalized:
        return None
    incoming = _tokens(text)
    context_tokens = _tokens(context)
    is_followup = bool(_FOLLOWUP.search(text))
    ranked: list[tuple[float, int, int, str]] = []

    for item in examples:
        prompt = str(item.get("prompt") or "").strip()
        reply = str(item.get("reply") or "").strip()
        if not prompt or not reply:
            continue
        candidate = normalize_phrase(prompt)
        count = max(1, int(item.get("occurrences") or 1))
        words = _tokens(prompt)
        # Very short/generic prompts ("что?", "чего?", "как дела?",
        # "привет") are ambiguous in a synthetic multi-speaker corpus.
        # Do not let one arbitrary adjacent reply become a universal answer.
        if len(words) < 2:
            continue
        if candidate == normalized:
            ranked.append((2.0, count, len(reply), reply))
            continue

        if not words:
            continue

        # Similarity must come from actual content words. An intent label alone
        # is deliberately never enough to select a reply. A pronoun-only
        # follow-up may have no content tokens, so its score starts at zero.
        score = 0.0
        shared = incoming & words
        if incoming and shared:
            overlap = len(shared) / max(1, len(incoming | words))
            coverage = len(shared) / max(1, min(len(incoming), len(words)))
            lexical_score = 0.65 * overlap + 0.35 * coverage
            if lexical_score >= 0.62 and len(shared) >= min(2, len(incoming)):
                score = lexical_score

        if is_followup and context_tokens:
            context_shared = context_tokens & words
            # A short pronoun-based follow-up may use one distinctive word from
            # the recent conversation, but not a generic intent category.
            contextual_score = len(context_shared) / max(1, len(words))
            if context_shared and contextual_score >= 0.50:
                score = max(score, min(0.74, contextual_score))

        if score:
            ranked.append((score, count, len(reply), reply))

    if not ranked:
        return None
    score, _, _, reply = max(ranked, key=lambda row: (row[0], row[1], row[2]))
    return reply if score >= 0.45 else None
