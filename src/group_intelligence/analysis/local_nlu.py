"""Local NLU/retrieval core for Buben.

No external AI, no network. Uses lightweight normalization, intent heuristics,
BM25-like scoring and dialogue context to select or compose an answer from
existing group knowledge (learned replies, shared examples, message history).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Sequence

_TOKEN = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)

# Common Russian/Ukrainian chat stopwords; keep short question words that carry intent.
_STOPWORDS = {
    "а", "бы", "в", "во", "вот", "да", "до", "же", "за", "и", "из", "или",
    "к", "ко", "ли", "на", "над", "не", "но", "ну", "о", "об", "от", "по",
    "под", "при", "про", "с", "со", "та", "так", "там", "то", "тоже", "ты",
    "у", "уж", "уже", "я", "мы", "вы", "он", "она", "они", "оно", "мне",
    "меня", "тебе", "тебя", "ему", "ей", "нам", "вам", "их", "им", "мой",
    "моя", "мои", "твой", "твоя", "твои", "наш", "ваш", "его", "ее", "её",
    "этот", "эта", "это", "эти", "тот", "та", "те", "сам", "сама", "само",
    "сами", "тут", "здесь", "там", "где", "когда", "кто", "как", "чем",
    "чего", "чему", "если", "для", "при", "без", "надо", "есть", "был",
    "была", "были", "быть", "будет", "только", "ещё", "еще", "же", "ж", "бы",
    "ведь", "просто", "короче", "типа", "ну", "ладно", "ок", "окей",
}

QUESTION_MARKERS = {
    "что", "чего", "че", "чё", "почему", "зачем", "как", "какой", "какая",
    "какие", "какое", "когда", "где", "куда", "откуда", "кто", "кому",
    "кем", "сколько", "ли", "можно", "нужен", "нужна", "нужно",
}

REQUEST_MARKERS = {
    "скажи", "подскажи", "объясни", "покажи", "дай", "найди", "поищи",
    "сделай", "помоги", "напиши", "кинь", "скинь", "расскажи",
}

AGREEMENT_MARKERS = {"да", "ага", "угу", "ок", "окей", "ладно", "хорошо", "понял", "поняла", "понятно", "верно", "точно"}
DISAGREEMENT_MARKERS = {"нет", "неа", "не", "вряд", "сомневаюсь"}


def normalize_text(text: str) -> str:
    value = (text or "").casefold().replace("ё", "е").strip()
    value = re.sub(r"\s+", " ", value)
    return value


def tokenize(text: str) -> list[str]:
    return [t.replace("ё", "е") for t in _TOKEN.findall((text or "").casefold()) if t]


_SYNONYMS = {
    "стартует": "начина", "старт": "начина", "начало": "начина", "начинается": "начина",
    "начнется": "начина", "начнётся": "начина",
    "встреча": "встреч", "встречу": "встреч", "собрание": "встреч", "митинг": "встреч",
    "когда": "время", "пароль": "парол", "пасс": "парол",
    "вайфай": "wifi", "вай-фай": "wifi", "wi-fi": "wifi", "сеть": "wifi",
    "документы": "документ", "доки": "документ", "файлы": "документ",
    "телефон": "телефон", "номер": "номер", "звонить": "звон",
    "адрес": "адрес", "место": "мест",
}

def stem(token: str) -> str:
    """Very small Russian suffix stripper for better recall without deps."""
    t = _SYNONYMS.get(token, token)
    if len(t) <= 4:
        return t
    for suf in (
        "иями", "ями", "ами", "иями", "его", "ого", "ему", "ому", "ыми", "ими",
        "иях", "ях", "ах", "ов", "ев", "ей", "ий", "ый", "ой", "ем", "им",
        "ам", "ом", "ю", "и", "ы", "а", "я", "е", "ь",
    ):
        if t.endswith(suf) and len(t) - len(suf) >= 3:
            return t[: -len(suf)]
    return t


def content_terms(text: str) -> list[str]:
    terms = []
    for tok in tokenize(text):
        mapped = _SYNONYMS.get(tok, tok)
        if len(mapped) <= 1 or (tok in _STOPWORDS and mapped == tok):
            continue
        terms.append(stem(tok))
    return terms


def term_set(text: str) -> set[str]:
    return set(content_terms(text))


@dataclass(slots=True)
class Utterance:
    text: str
    author: str = ""
    is_bot: bool = False
    reply_to_text: str = ""
    message_id: int | None = None


@dataclass(slots=True)
class Intent:
    kind: str  # question|request|greeting|farewell|agreement|disagreement|statement|insult|smalltalk|unknown
    confidence: float
    is_followup: bool = False
    asks_about_bot: bool = False


def detect_intent(text: str, *, context: Sequence[Utterance] = ()) -> Intent:
    norm = normalize_text(text)
    toks = tokenize(norm)
    terms = content_terms(norm)
    if not toks:
        return Intent("unknown", 0.0)
    first = toks[0]
    has_qmark = "?" in (text or "")
    q = has_qmark or first in QUESTION_MARKERS or any(t in QUESTION_MARKERS for t in toks[:3])
    req = first in REQUEST_MARKERS
    followup = bool(context) and (len(terms) <= 2 or bool({"это", "этот", "эта", "так", "там", "он", "она", "они", "почему", "зачем", "тогда"}.intersection(toks)))
    asks_bot = bool(re.search(r"\b(ты|тебя|тебе|тобой|бубен)\b", norm))
    if req:
        return Intent("request", 0.85, followup, asks_bot)
    if q:
        return Intent("question", 0.9 if has_qmark or first in QUESTION_MARKERS else 0.65, followup, asks_bot)
    if norm in AGREEMENT_MARKERS or (len(toks) <= 2 and toks[0] in AGREEMENT_MARKERS):
        return Intent("agreement", 0.8, followup, asks_bot)
    if norm in DISAGREEMENT_MARKERS or (len(toks) <= 2 and toks[0] in DISAGREEMENT_MARKERS):
        return Intent("disagreement", 0.8, followup, asks_bot)
    if re.search(r"\b(привет|здарова|здорово|хай|ку|салам)\b", norm):
        return Intent("greeting", 0.85, False, asks_bot)
    if re.search(r"\b(пока|спокойной ночи|до завтра|до связи)\b", norm):
        return Intent("farewell", 0.85, False, asks_bot)
    if re.search(r"\b(как дела|как ты|что делаешь|че делаешь|чё делаешь)\b", norm):
        return Intent("smalltalk", 0.8, followup, asks_bot)
    return Intent("statement", 0.45, followup, asks_bot)


def is_addressed_to_other(text: str, bot_names: Sequence[str], *, reply_to_bot: bool = False) -> bool:
    """Conservative: only True when clearly addressed to someone else."""
    if reply_to_bot:
        return False
    norm = normalize_text(text)
    # explicit @username mention that is not a bot name is handled by caller; here only textual cues.
    m = re.match(r"^([a-zа-яё0-9_]{2,30})[,:]\s+", norm)
    if m:
        name = m.group(1)
        bot = {normalize_text(n) for n in bot_names}
        if name not in bot:
            return True
    return False


@dataclass(slots=True)
class Candidate:
    prompt: str
    reply: str
    score: float
    source: str
    intent: str = ""
    meta: dict = field(default_factory=dict)


class BM25Index:
    def __init__(self, docs: Sequence[Sequence[str]], *, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.docs = [list(d) for d in docs]
        self.doc_lens = [len(d) for d in self.docs]
        self.avgdl = (sum(self.doc_lens) / len(self.doc_lens)) if self.doc_lens else 0.0
        self.df: Counter[str] = Counter()
        for doc in self.docs:
            for term in set(doc):
                self.df[term] += 1
        self.n = len(self.docs)

    def idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))

    def score(self, query_terms: Sequence[str], doc_index: int) -> float:
        if not self.docs:
            return 0.0
        doc = self.docs[doc_index]
        if not doc:
            return 0.0
        tf = Counter(doc)
        dl = self.doc_lens[doc_index]
        score = 0.0
        seen = set()
        for term in query_terms:
            if term in seen:
                continue
            seen.add(term)
            f = tf.get(term, 0)
            if f <= 0:
                continue
            idf = self.idf(term)
            denom = f + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1.0))
            score += idf * (f * (self.k1 + 1) / denom)
        return score


def _coverage(query: set[str], doc: set[str]) -> float:
    if not query:
        return 0.0
    return len(query & doc) / len(query)


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b)


def build_context_text(context: Sequence[Utterance], *, limit: int = 6) -> str:
    parts = []
    for u in list(context)[-limit:]:
        t = " ".join((u.text or "").split())
        if not t:
            continue
        who = "Бубен" if u.is_bot else (u.author or "Участник")
        parts.append(f"{who}: {t[:300]}")
    return "\n".join(parts)


def extract_focus_question(context: Sequence[Utterance]) -> str:
    """Find the latest user question in context for follow-up resolution."""
    for u in reversed(list(context)[-8:]):
        if u.is_bot:
            continue
        t = (u.text or "").strip()
        if not t:
            continue
        if "?" in t or detect_intent(t).kind in {"question", "request"}:
            return t
    for u in reversed(list(context)[-6:]):
        if not u.is_bot and (u.text or "").strip():
            return u.text.strip()
    return ""


def resolve_followup(query: str, context: Sequence[Utterance]) -> str:
    """For short follow-ups, append focus terms from context for retrieval only."""
    intent = detect_intent(query, context=context)
    q_terms = term_set(query)
    if not intent.is_followup and len(q_terms) > 2:
        return query
    # A short but complete question like «когда встреча?» or «где документы?»
    # is already self-contained; enriching it with the previous unrelated turn
    # breaks exact retrieval of learned answers.
    tokens = tokenize(query)
    lead = next((t for t in tokens if t not in {"а", "ну", "и", "так", "да", "же"}), "")
    if q_terms and lead in QUESTION_MARKERS:
        return query
    focus = extract_focus_question(context)
    if not focus:
        return query
    # Don't enrich with the same message.
    if normalize_text(focus) == normalize_text(query):
        return query
    q_set = term_set(query)
    f_set = term_set(focus)
    if q_set and f_set and (q_set == f_set or (q_set.issubset(f_set) and len(f_set) - len(q_set) <= 2)):
        return query
    focus_terms = [t for t in tokenize(focus) if stem(t) not in q_set]
    focus_terms = [t for t in focus_terms if stem(t) not in _STOPWORDS][:8]
    if not focus_terms:
        return query
    return query + " " + " ".join(focus_terms)


def rank_learned_candidates(
    query: str,
    examples: Sequence[dict],
    *,
    context: Sequence[Utterance] = (),
    limit: int = 8,
    source: str = "learned",
) -> list[Candidate]:
    norm_q = normalize_text(query)
    q_terms = content_terms(query)
    q_set = set(q_terms)
    if not q_terms and not norm_q:
        return []
    prompts = []
    clean_examples = []
    for item in examples:
        prompt = str(item.get("prompt") or "").strip()
        reply = str(item.get("reply") or "").strip()
        if not prompt or not reply:
            continue
        clean_examples.append(item)
        prompts.append(content_terms(prompt))
    if not clean_examples:
        return []
    bm25 = BM25Index(prompts)
    context_text = " ".join(u.text for u in context[-4:] if not u.is_bot)
    ctx_set = term_set(context_text)
    candidates: list[Candidate] = []
    for i, item in enumerate(clean_examples):
        prompt = str(item.get("prompt") or "").strip()
        reply = str(item.get("reply") or "").strip()
        prompt_norm = normalize_text(prompt)
        p_terms = set(prompts[i])
        if not p_terms:
            continue
        lexical = bm25.score(q_terms, i)
        # Normalize lexical score roughly by query size
        lexical_norm = lexical / (max(1, len(set(q_terms))) * 3.0)
        coverage = _coverage(q_set, p_terms)
        jac = _jaccard(q_set, p_terms)
        exact = 1.0 if prompt_norm == norm_q else 0.0
        prefix = 0.9 if prompt_norm and norm_q and (prompt_norm.startswith(norm_q) or norm_q.startswith(prompt_norm)) else 0.0
        # Context boost only as secondary signal
        ctx_boost = 0.08 * _coverage(ctx_set, p_terms) if ctx_set else 0.0
        # Intent compatibility: question prompts are better for question queries
        q_intent = detect_intent(query, context=context)
        p_intent = detect_intent(prompt)
        intent_boost = 0.05 if q_intent.kind == p_intent.kind and q_intent.kind != "unknown" else 0.0
        # Penalize overly generic short prompts unless near-exact
        generic_short = prompt_norm in {"привет", "как дела", "нормально", "да", "нет", "ок", "что", "ага", "угу"}
        generic_penalty = 0.20 if generic_short and exact < 1.0 else 0.0
        occurrences = int(item.get("occurrences") or 0)
        occ_boost = min(0.08, math.log1p(occurrences) * 0.02)
        score = (
            0.45 * min(1.0, lexical_norm)
            + 0.25 * coverage
            + 0.15 * jac
            + 0.15 * max(exact, prefix)
            + ctx_boost
            + intent_boost
            + occ_boost
            - generic_penalty
        )
        # Reject weak accidental overlaps
        shared = q_set & p_terms
        if exact < 1.0 and prefix < 0.9:
            if len(shared) < 1:
                continue
            if len(q_set) <= 2 and coverage < 0.5 and jac < 0.25:
                continue
            if len(q_set) >= 3 and coverage < 0.25 and jac < 0.12:
                continue
        candidates.append(Candidate(prompt=prompt, reply=reply, score=score, source=source,
                                   intent=str(item.get("intent") or ""),
                                   meta={"coverage": coverage, "jaccard": jac, "lexical": lexical_norm, "occurrences": occurrences}))
    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates[:limit]


def rank_message_candidates(
    query: str,
    messages: Sequence[object],
    *,
    context: Sequence[Utterance] = (),
    limit: int = 5,
) -> list[Candidate]:
    """Find relevant past messages (evidence) from group history."""
    q_norm = normalize_text(query)
    q_terms = content_terms(query)
    q_set = set(q_terms)
    if len(q_set) < 2:
        return []
    docs = []
    items = []
    for m in messages:
        text = str(getattr(m, "text", "") or "").strip()
        if len(text) < 3 or len(text) > 500:
            continue
        # Don't cite the query itself as evidence.
        t_norm = normalize_text(text)
        if not t_norm or t_norm == q_norm:
            continue
        if q_norm and (q_norm in t_norm or t_norm in q_norm) and abs(len(t_norm) - len(q_norm)) < 12:
            continue
        t_terms = set(content_terms(text))
        # Skip near-duplicate/self-echo messages.
        if t_terms and q_set:
            overlap = len(q_set & t_terms) / max(1, len(q_set | t_terms))
            if overlap >= 0.8:
                continue
        terms = content_terms(text)
        if len(terms) < 2:
            continue
        items.append(m)
        docs.append(terms)
    if not items:
        return []
    bm25 = BM25Index(docs)
    out: list[Candidate] = []
    for i, m in enumerate(items):
        terms = set(docs[i])
        lexical = bm25.score(q_terms, i) / (max(1, len(set(q_terms))) * 3.0)
        coverage = _coverage(q_set, terms)
        jac = _jaccard(q_set, terms)
        shared = q_set & terms
        if len(shared) < 2 or (coverage < 0.2 and jac < 0.1):
            continue
        score = 0.45 * min(1.0, lexical) + 0.35 * coverage + 0.20 * jac
        author = str(getattr(m, "author_name", "") or "Участник")
        out.append(Candidate(prompt=str(getattr(m, "text", ""))[:400], reply=str(getattr(m, "text", ""))[:400],
                             score=score, source="message", meta={"author": author}))
    out.sort(key=lambda c: c.score, reverse=True)
    return out[:limit]


def choose_best_answer(
    query: str,
    *,
    learned: Sequence[dict] = (),
    shared: Sequence[dict] = (),
    context: Sequence[Utterance] = (),
    messages: Sequence[object] = (),
) -> tuple[str | None, float, dict]:
    """Return (answer, confidence, debug)."""
    resolved = resolve_followup(query, context)
    candidates = []
    candidates.extend(rank_learned_candidates(resolved, learned, context=context, limit=8, source="learned"))
    candidates.extend(rank_learned_candidates(resolved, shared, context=context, limit=6, source="shared"))
    # de-dup by normalized reply+prompt
    seen = set()
    uniq = []
    for c in candidates:
        key = (normalize_text(c.prompt), normalize_text(c.reply))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(c)
    uniq.sort(key=lambda c: c.score, reverse=True)
    debug = {
        "resolved_query": resolved,
        "candidates": [
            {"score": round(c.score, 3), "source": c.source, "prompt": c.prompt[:120], "reply": c.reply[:120]}
            for c in uniq[:5]
        ],
    }
    if not uniq:
        # evidence fallback: summarize matching messages only when clearly relevant
        evidence = rank_message_candidates(resolved, messages, context=context, limit=3)
        if evidence:
            debug["evidence"] = [e.prompt[:120] for e in evidence]
            # don't fabricate an answer; return evidence as a cautious report
            lines = []
            for e in evidence:
                author = e.meta.get("author", "Участник")
                lines.append(f"{author}: {e.reply[:180]}")
            return ("По похожим сообщениям в группе нашёл вот что:\n" + "\n".join(lines), 0.55, debug)
        return (None, 0.0, debug)

    best = uniq[0]
    second = uniq[1].score if len(uniq) > 1 else 0.0
    confidence = best.score
    # require margin/threshold
    coverage = float(best.meta.get("coverage") or 0.0)
    jac = float(best.meta.get("jaccard") or 0.0)
    strong = confidence >= 0.62 or (coverage >= 0.6 and jac >= 0.25 and confidence >= 0.33)
    ambiguous = strong and second >= confidence - 0.05 and normalize_text(best.reply) != normalize_text(uniq[1].reply)
    debug["confidence"] = round(confidence, 3)
    debug["second"] = round(second, 3)
    if not strong:
        return (None, confidence, debug)
    if ambiguous:
        return (None, confidence, {"ambiguous": True, **debug})
    return (best.reply, confidence, debug)



def make_clarification(query: str, *, context: Sequence[Utterance] = ()) -> str:
    intent = detect_intent(query, context=context)
    if intent.kind == "question":
        return "Уточни, пожалуйста, что именно ты имеешь в виду? Я не хочу отвечать мимо."
    if intent.kind == "request":
        return "Понял просьбу не до конца. Можешь уточнить детали?"
    return "Не совсем понял, что ты имеешь в виду. Можешь пояснить?"

def mentioned_names(text: str, known_names: Sequence[str]) -> list[str]:
    norm = normalize_text(text)
    found: list[str] = []
    for name in known_names:
        n = normalize_text(str(name or ""))
        if len(n) < 2:
            continue
        if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", norm):
            found.append(str(name))
    return found


def resolve_pronoun_subject(text: str, *, context: Sequence[Utterance], bot_names: Sequence[str] = ()) -> str | None:
    """Best-effort local resolver for simple pronouns/names from recent context."""
    norm = normalize_text(text)
    bot = {normalize_text(n) for n in bot_names}
    names: list[str] = []
    for u in context:
        name = str(u.author or "").strip()
        if name and normalize_text(name) not in bot and name not in names:
            names.append(name)
    # explicit non-bot name mention
    for name in names:
        if re.search(rf"(?<!\w){re.escape(normalize_text(name))}(?!\w)", norm):
            return name
    if re.search(r"(?<!\w)(ты|тебя|тебе|тобой)(?!\w)", norm):
        return "Бубен"
    # "он/она" -> last non-bot participant mentioned in context
    if re.search(r"(?<!\w)(он|она|ему|ей|его|нее|неё)(?!\w)", norm):
        for u in reversed(list(context)):
            name = str(u.author or "").strip()
            if name and not u.is_bot and normalize_text(name) not in bot:
                return name
    return None
