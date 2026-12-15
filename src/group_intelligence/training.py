"""Deterministic TXT training: adjacent utterances become ranked prompt/reply examples."""
from __future__ import annotations

import re
from collections import Counter

from .analysis.lexicon import classify_phrase, normalize_phrase

_TOKEN = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_SPEAKER = re.compile(r"^\s*[^:]{1,48}:\s*(.*)$")


def _utterance(line: str) -> str:
    line = line.strip()
    match = _SPEAKER.match(line)
    if match:
        line = match.group(1).strip()
    return re.sub(r"\s+", " ", line).strip(" \t-–—")


def extract_pairs(text: str, *, max_pairs: int = 5000) -> list[tuple[str, str, str]]:
    """Treat consecutive non-empty lines as alternating conversational turns."""
    lines = [_utterance(line) for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if 2 <= len(line) <= 500]
    pairs = []
    # Pair every adjacent turn, not fixed even/odd lines: real chats do not
    # guarantee that a transcript starts on the same speaker or has two-line blocks.
    for prompt, reply in zip(lines, lines[1:]):
        if normalize_phrase(prompt) == normalize_phrase(reply):
            continue
        intent = ""
        entry = classify_phrase(prompt)
        if entry is not None:
            intent = entry.intent
        pairs.append((prompt, reply, intent))
        if len(pairs) >= max_pairs:
            break
    return pairs


def _tokens(text: str) -> set[str]:
    return {token.replace("ё", "е") for token in _TOKEN.findall(text.casefold())
            if len(token) > 1}


def choose_reply(text: str, examples: list[dict], *, context: str = "") -> str | None:
    """Rank exact/semantic matches; use recent chat context for short references."""
    normalized = normalize_phrase(text)
    if not normalized:
        return None
    incoming = _tokens(text)
    entry = classify_phrase(text)
    intent = entry.intent if entry else ""
    context_tokens = _tokens(context)
    is_followup = len(incoming) <= 3 and bool(re.search(
        r"\b(он|она|оно|они|это|этот|эта|тот|его|ее|их|там|туда|такой|такая)\b",
        text.casefold(),
    ))
    ranked = []
    for item in examples:
        prompt = str(item.get("prompt") or "")
        reply = str(item.get("reply") or "").strip()
        if not reply:
            continue
        candidate = normalize_phrase(prompt)
        count = int(item.get("occurrences") or 1)
        if candidate == normalized:
            score = 2.0
        else:
            words = _tokens(prompt)
            overlap = len(incoming & words) / max(1, len(incoming | words))
            same_intent = bool(intent and item.get("intent") == intent)
            contextual = (min(0.75, 1.5 * len(context_tokens & words) / max(1, len(words)))
                          if is_followup else 0.0)
            score = max(overlap, contextual, 0.72 if same_intent else 0.0)
        ranked.append((score, count, reply))
    if not ranked:
        return None
    score, _, reply = max(ranked, key=lambda row: (row[0], row[1], len(row[2])))
    return reply if score >= 0.45 else None
