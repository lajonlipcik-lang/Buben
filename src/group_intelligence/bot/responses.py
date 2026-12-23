"""Rule-based, evidence-grounded replies. No ML/LLM and no invented chat facts."""
from __future__ import annotations

import re
import random
import logging
from collections import Counter, deque

from ..analysis import ConversationAnalyzer
from ..analysis.lexicon import classify_phrase
from ..analysis.vocabulary import classify_word, extract_word_observations, normalize_word
from ..analysis.local_nlu import (
    Utterance, build_context_text, choose_best_answer, detect_intent,
    make_clarification, normalize_text, rank_learned_candidates, stem, tokenize,
)
from ..training import choose_reply
from ..ids import make_group_id

log = logging.getLogger(__name__)


_IDENTITY_NON_NAMES = {
    "это", "этот", "эта", "эти", "кто", "что", "где", "как", "когда",
    "зачем", "почему", "он", "она", "они", "оно", "я", "ты", "мы", "вы",
    "меня", "тебя", "его", "ее", "её", "их", "мне", "тебе", "ему", "ей",
    "нам", "вам", "нет", "да", "ну", "вот", "так", "там", "тут", "здесь",
    "уже", "еще", "ещё", "тоже", "просто", "вообще", "конечно", "наверное",
    "наверно", "возможно", "может", "вроде", "похоже", "правда", "точно",
    "реально", "серьезно", "серьёзно", "думаю", "кажется", "помню", "знаю",
    "вижу", "слышал", "слышала", "сказал", "сказала", "сказали", "говорит",
    "говорил", "говорила", "значит", "получается", "выходит", "ясно",
    "понятно", "надеюсь", "считаю", "полагаю", "чувствую", "верю", "уверен",
    "уверена", "согласен", "согласна", "можно", "нельзя", "надо", "нужно",
    "есть", "был", "была", "было", "были", "будет", "буду", "будешь", "сам",
    "сама", "само", "сами", "свой", "своя", "свои", "мой", "моя", "мои",
    "твой", "твоя", "твои", "наш", "наша", "наши", "ваш", "ваша", "ваши",
    "все", "всё", "вся", "какой", "какая", "какое", "какие", "такой", "такая",
    "такое", "такие", "тот", "та", "те", "слушай", "смотри", "знаешь",
    "понимаешь", "видишь", "скажешь", "скажу", "сказать", "сделаешь",
    "сделаю", "можешь", "хочешь", "станешь", "придешь", "придёшь", "пойдешь",
    "пойдёшь", "знает", "знают", "думает", "думают", "говорю", "говоришь",
    "думаешь", "знаешь", "помнишь", "веришь", "умеешь", "любишь", "живешь",
    "идешь", "работаешь", "отдыхаешь", "общаешься", "спрашиваешь",
    "отвечаешь", "читаешь", "пишешь", "смотришь", "слушаешь", "поймешь",
    "поймёшь", "делаешь", "делать", "делал", "делала", "делали", "дела",
    "ребята", "ребят", "девчата", "мужики", "народ", "люди", "команда", "бро",
    "братан", "дружище", "блин", "черт", "чёрт", "боже", "господи", "ого",
    "вау", "ахах", "хах", "лол", "кстати", "короче", "оказывается", "походу",
    "типа", "ага", "угу", "хм", "человек", "парень", "мужик", "чувак",
    "брат", "друг", "кореш", "участник", "бот", "ии", "нейросеть",
}


def _clean_query(text: str, names: list[str]) -> str:
    value = text.casefold().replace("ё", "е").strip()
    for name in sorted(names, key=len, reverse=True):
        value = re.sub(rf"^\s*{re.escape(name.casefold().replace('ё', 'е'))}\b[,:;.!?—–-]*\s*", "", value)
    return " ".join(value.split()).strip(" ,.!?;:")


def retrieve_shared_knowledge(repository, query: str, history=()):
    """Retrieve only deliberately shared, cross-group knowledge for a private chat."""
    utterances = [
        Utterance(
            text=str(content or "")[:500],
            author="Пользователь" if role == "user" else "Бубен",
            is_bot=(role == "assistant"),
        )
        for role, content in list(history)[-10:] if str(content or "").strip()
    ]
    get_examples = getattr(repository, "get_shared_learned_replies", None)
    examples = get_examples(limit=5000) if callable(get_examples) else []
    ranked = rank_learned_candidates(
        query, examples, context=utterances, limit=6, source="shared"
    )
    relevant_examples = [
        {"prompt": item.prompt, "reply": item.reply, "intent": item.intent,
         "occurrences": int(item.meta.get("occurrences") or 0)}
        for item in ranked
    ]
    get_words = getattr(repository, "get_shared_word_knowledge", None)
    words = []
    if callable(get_words):
        terms = list(dict.fromkeys(tokenize(query)))[:20]
        words = get_words(terms, limit=12)
    observations = [
        f"Общее наблюдение Бубена: слово «{item['word']}» относится к категории "
        f"«{item['category']}»; встречалось примерно {item['occurrences']} раз "
        f"в {item['group_count']} группах."
        for item in words
    ]
    return relevant_examples, observations, utterances


class ResponseEngine:
    """Small deterministic responder backed by the group's persisted history."""

    def __init__(self, repository):
        self.repository = repository
        self.analyzer = ConversationAnalyzer(repository)
        self.llm = None

    def respond_shared(self, text: str, history=()) -> str:
        """Answer a private Mini App turn from the shared offline knowledge base."""
        query = str(text or "").strip()
        normalized_query = normalize_text(query)
        aether_question = bool(re.search(
            r"\\b(?:aether|эфир)\\b|(?:кто|какая компания).{0,45}(?:создал|разработал|стоит за|компания)|"
            r"(?:кто создатель|кто разработчик|что за компания)",
            normalized_query,
        ))
        if aether_question:
            return (
                "Aether — компания-разработчик Buben. Buben является продуктом Aether. "
                "Другие корпоративные сведения, например страна регистрации, состав команды "
                "или дата основания, в моей подтверждённой базе пока не указаны."
            )
        # Recognize conversational greetings such as "привет говорю" before
        # learned-answer retrieval can turn them into an unrelated clarification.
        greeting_words = re.findall(r"[^\W_]+", normalized_query, re.UNICODE)
        if greeting_words and len(greeting_words) <= 4 and greeting_words[0] in {
            "привет", "прив", "приветик", "здравствуй", "здравствуйте",
            "хай", "салют", "здорово", "дарова", "ку", "йо",
        }:
            return "Привет! Я на связи. Что обсудим?"
        utterances = [
            Utterance(
                text=str(content or "")[:500],
                author="Пользователь" if role == "user" else "Бубен",
                is_bot=(role == "assistant"),
            )
            for role, content in list(history)[-10:] if str(content or "").strip()
        ]
        research = re.search(
            r"(?:исследуй|изучи|разбери)\s+(?:это\s+)?(?:слово\s+)?([a-zа-яё0-9-]+)|"
            r"(?:что значит|что за слово|значение слова)\s+(?:слово\s+)?([a-zа-яё0-9-]+)",
            query, re.I,
        )
        if research:
            word = normalize_word(next((part for part in research.groups() if part), ""))
            lookup = getattr(self.repository, "get_shared_word_knowledge", None)
            rows = lookup([word], limit=1) if callable(lookup) else []
            if rows:
                item = rows[0]
                return (
                    f"В общей базе Бубена слово «{word}» относится к категории "
                    f"«{item['category']}». Оно встречалось примерно {item['occurrences']} раз "
                    f"в {item['group_count']} группах."
                )
            return (f"В общей базе Бубена пока нет наблюдений о слове «{word}». "
                    f"По словарю оно относится к категории «{classify_word(word)}».")
        get_examples = getattr(self.repository, "get_shared_learned_replies", None)
        shared = get_examples(limit=5000) if callable(get_examples) else []
        answer, _confidence, _debug = choose_best_answer(
            query, shared=shared, context=utterances, messages=(),
        )
        if answer:
            return answer
        return make_clarification(query, context=utterances)

    @staticmethod
    def _insult_word(query: str) -> str | None:
        """Catch common direct insults and colloquial/morphological variants."""
        value = query.casefold().replace("ё", "е")
        insult = re.search(
            r"(?<![а-я])(?:даун\w*|дебил\w*|идиот\w*|туп\w*|дурак\w*|дура\w*|"
            r"мудак\w*|мудил\w*|кретин\w*|долбоеб\w*|долбоебин\w*|уеб\w*|"
            r"свин\w*|сука\w*|гандон\w*|чмо\w*|петух\w*|лох\w*|придур\w*|"
            r"пидор\w*|урод\w*|гнид\w*|сволоч\w*|твар\w*|мраз\w*|"
            r"кончен\w*|еблан\w*|шизик\w*)(?![а-я])",
            value,
        )
        return insult.group(0) if insult else None

    @staticmethod
    def _insult_comeback(query: str) -> str | None:
        word = ResponseEngine._insult_word(query)
        if not word:
            return None
        if word in {"даун", "дебил", "идиот", "тупой", "тупица", "тупарь",
                    "кретин", "долбоеб", "уебок", "придурок"}:
            replies = (
                "Сам ты мудак, блядь. Я тебе что сделал, чтобы ты сразу бычить начал?",
                "Чё ты сразу бычишь, придурок? Слова закончились или мозгов не хватило?",
                "О, аргументы закончились, пошли оскорбления? Давай, попробуй ещё раз, но уже с мыслью.",
            )
        elif word in {"свин", "лох", "петух", "чмо"}:
            replies = (
                "Сам ты мудак. Ты мне нормально сказать что-то можешь или только лаять умеешь?",
                "Серьёзно? Это всё, что ты смог выдавить? Жалкое выступление.",
                "Не проецируй на меня свои качества, дружище, и научись разговаривать."
            )
        else:
            replies = (
                "Сам ты мудак. Начал грубить — не ной, когда прилетает ответка.",
                "О, понеслась. Ты со мной разговариваешь или просто свой срыв сюда принёс?",
                "Да иди ты со своими предъявами. Есть что сказать — говори нормально."
            )
        return random.choice(replies)

    def _build_context(self, history: list, *, replied_to_text: str = "", bot_name: str = "", current_text: str = "", speaker_name: str = "") -> list[Utterance]:
        ctx = []
        current_norm = normalize_text(current_text)
        for message in history[-12:]:
            text = str(getattr(message, "text", "") or "").strip()
            if not text:
                continue
            # Exclude the current message itself from context.
            t_norm = normalize_text(text)
            if current_norm and t_norm == current_norm:
                continue
            if current_norm and current_norm in t_norm and len(t_norm) - len(current_norm) <= 40:
                continue
            author = str(getattr(message, "author_name", "") or "")
            is_bot = False
            if bot_name and author and normalize_text(author) == normalize_text(bot_name):
                is_bot = True
            ctx.append(Utterance(text=text, author=author, is_bot=is_bot,
                                 reply_to_text=str(getattr(message, "reply_to_text", "") or "")))
        if replied_to_text.strip():
            # Ensure the replied-to bot message is present as the freshest bot turn.
            if not ctx or normalize_text(ctx[-1].text) != normalize_text(replied_to_text):
                ctx.append(Utterance(text=replied_to_text.strip(), author=bot_name or "Бубен", is_bot=True))
        return ctx[-10:]

    @staticmethod
    def _identity_safe_reply(name: str) -> str:
        display = name[:1].upper() + name[1:] if name else name
        return f"Не уверен, кто такой {display}. Если пояснишь — отвечу по делу."

    def _sanitize_identity_guess(
        self, answer: str, *, query: str, speaker_name: str = "",
        known_names: list[str] | tuple[str, ...] = (),
        bot_names: list[str] | tuple[str, ...] = (),
    ) -> str:
        """Block unsupported model claims like «Масек — это ты» or «я Масек»."""
        if not isinstance(answer, str) or not answer.strip():
            return answer
        norm = answer.casefold().replace("ё", "е")
        qnorm = str(query or "").casefold().replace("ё", "е")
        bot = {
            str(name).strip().casefold().replace("ё", "е")
            for name in bot_names if str(name).strip()
        }
        bot.add("бубен")
        trusted_names = set(bot)
        for value in (*known_names, speaker_name):
            token = str(value or "").strip().casefold().replace("ё", "е")
            if token:
                trusted_names.add(token)
        # Names mentioned in the current message can be new to the chat history.
        # Include simple stems so «насчёт масека» matches the reply «ты Масек».
        query_names = set()
        for token in re.findall(r"[a-zа-я0-9_]{2,30}", qnorm):
            if token in _IDENTITY_NON_NAMES:
                continue
            query_names.add(token)
            query_names.add(stem(token))

        # "<name> — это ты/я/он/она"
        for match in re.finditer(
            r"(?<!\w)([a-zа-я0-9_]{2,30})\s*(?:[-–—,:]\s*)?это\s+(ты|я|он|она)(?!\w)",
            norm,
        ):
            name, pronoun = match.group(1), match.group(2)
            if name in _IDENTITY_NON_NAMES:
                continue
            if name in bot:
                if pronoun == "ты":
                    return "Да, я Бубен."
                continue
            return self._identity_safe_reply(name)

        # "ты Масек", "я — Масек" — only for known names / names from the query,
        # otherwise ordinary phrases like «ты молодец» would be blocked.
        for match in re.finditer(
            r"(?<!\w)(ты|я)\s*(?:[-–—,:]\s*)?(?:это\s+|и\s+есть\s+|именно\s+)?"
            r"([a-zа-я0-9_]{2,30})(?!\w)",
            norm,
        ):
            pronoun, name = match.group(1), match.group(2)
            if name in _IDENTITY_NON_NAMES:
                continue
            if name not in trusted_names:
                if name not in query_names and stem(name) not in query_names:
                    continue
            if name in bot:
                if pronoun == "ты":
                    return "Да, я Бубен."
                continue
            return self._identity_safe_reply(name)
        return answer

    def _record_feedback(self, group_id, query: str, reply: str, *, outcome: str,
                         confidence: float, user_id: int | None = None) -> None:
        fn = getattr(self.repository, "record_response_feedback", None)
        if not callable(fn):
            return
        try:
            if user_id is None:
                fn(group_id, prompt_text=query, reply_text=reply,
                   outcome=outcome, confidence=confidence)
            else:
                fn(group_id, prompt_text=query, reply_text=reply,
                   outcome=outcome, confidence=confidence, user_id=user_id)
        except Exception:
            log.debug("feedback record skipped", exc_info=True)

    def _local_answer(self, group_id, query: str, *, context: list[Utterance], history: list, speaker_name: str = "") -> tuple[str | None, float]:
        learned = self.repository.get_learned_replies(group_id) if hasattr(self.repository, "get_learned_replies") else []
        # Shared examples are stored for cross-group knowledge, but must not be
        # exposed as direct reply templates in another chat.
        answer, confidence, _debug = choose_best_answer(
            query,
            learned=learned,
            shared=(),
            context=context,
            messages=history[-200:],
        )
        return answer, confidence

    def research_word(self, chat_id: int, raw_word: str) -> str:
        """Explain how a word is categorized and how often it appears in this group."""
        group_id = make_group_id(chat_id)
        candidates = re.findall(r"[^\W_]+", str(raw_word).casefold(), re.UNICODE)
        if not candidates:
            return "Напиши одно слово, которое нужно исследовать."
        word = normalize_word(candidates[0])
        category = classify_word(word)
        records = self.repository.get_group_words(group_id, word=word) if hasattr(
            self.repository, "get_group_words"
        ) else []
        messages = list(self.repository.iter_messages(group_id))
        matching = []
        for message in messages:
            tokens = {normalize_word(token) for token in re.findall(r"[^\W_]+", message.text, re.UNICODE)}
            if word in tokens:
                matching.append(message)
        if records:
            category = records[0]["category"]
            count = int(records[0].get("occurrences") or 0)
        else:
            # Legacy archive without durable word rows: derive the count from
            # saved history until new observations are recorded.
            count = len(matching)
        if not records and not matching:
            return (f"Слово «{word}» пока не встречалось в сохранённой истории этой группы. "
                    f"По моему словарю категория: «{category}». Я продолжу отслеживать его в новых сообщениях.")
        lines = [f"Исследование слова «{word}»",
                 f"Категория: {category}.",
                 f"Встречалось примерно в {count} сообщениях этой группы."]
        if matching:
            lines.append("Примеры из переписки:")
            lines.extend(
                f"• {message.text[:150].replace(chr(10), ' ')}"
                for message in matching[-3:]
            )
        return "\n".join(lines)

    def respond(self, chat_id: int, text: str, names: list[str], *,
                reply_to_bot: bool = False, replied_to_text: str = "",
                use_llm: bool = True, speaker_name: str = "",
                user_id: int | None = None) -> str:
        group_id = make_group_id(chat_id)
        query = _clean_query(text, names)
        learned = self.repository.get_learned_replies(group_id) if hasattr(self.repository, "get_learned_replies") else []
        # Keep enough recent messages for the 30-participant roster and the
        # local retriever's 200-message evidence window.
        history = list(deque(self.repository.iter_messages(group_id), maxlen=201))
        previous = [message.text for message in history[:-1] if message.text][-12:]
        context = " ".join(previous)
        research_match = re.search(
            r"(?:исследуй|изучи|разбери)\s+(?:это\s+)?(?:слово\s+)?(.+)$|"
            r"(?:что значит|что за)\s+слово\s+(.+)$",
            query, re.I,
        )
        if research_match:
            requested = next((part for part in research_match.groups() if part), "")
            return self.research_word(chat_id, requested)
        # Exact repository-backed commands remain deterministic; ordinary
        # conversation is delegated to Groq so wording is not limited to a lexicon.
        local_data_request = bool(re.search(
            r"\b(?:сколько|количество)\b.*\b(?:сообщени|сообщений|сообщения)\b|"
            r"\b(?:кто|какой участник)\b.*\b(?:самый активн|больше всего пишет|чаще пишет)\b|"
            r"\b(?:найди|поищи|что писали про|кто писал про|последние сообщения|"
            r"что писали последним|о чем последнее)\b",
            query, re.I,
        ))
        insult_word = self._insult_word(query)
        insult_fallback = self._insult_comeback(query) if insult_word else None
        # Explicit insults go through the live Groq responder first. The local
        # comeback is only a safety net if Groq is unavailable or returns nothing.
        if use_llm and self.llm is not None and not local_data_request:
            try:
                observations = (
                    self.repository.get_teacher_observations(group_id, limit=8)
                    if hasattr(self.repository, "get_teacher_observations") else []
                )
                llm_context = []
                for msg in history[:-1][-10:]:
                    mtext = str(getattr(msg, "text", "") or "").strip()
                    if not mtext:
                        continue
                    author = str(getattr(msg, "author_name", "") or "Участник")
                    llm_context.append(f"{author}: {mtext[:500]}")
                if replied_to_text.strip():
                    llm_context.append("Бубен (ты): " + replied_to_text[:500])
                known_participants = []
                for msg in history[-30:]:
                    author = str(getattr(msg, "author_name", "") or "").strip()
                    if author and author not in known_participants:
                        known_participants.append(author)
                if speaker_name and speaker_name not in known_participants:
                    known_participants.append(speaker_name)
                answer = self.llm.generate_reply(
                    query,
                    context=llm_context,
                    learned_examples=learned[-8:],
                    observations=observations,
                    interaction_hint=(
                        "Пользователь прямо оскорбляет Бубена. Ответь ему коротко, резко и по-человечески, "
                        "в том же разговорном регистре. Не уходи в уточнения и не отвечай вежливым шаблоном."
                        if insult_word else ""
                    ),
                    speaker_name=speaker_name,
                    participants=known_participants,
                )
                if isinstance(answer, str) and answer.strip():
                    cleaned = answer.strip()
                    cleaned = self._sanitize_identity_guess(
                        cleaned,
                        query=query,
                        speaker_name=speaker_name,
                        known_names=known_participants,
                        bot_names=names,
                    )
                    if cleaned != answer.strip():
                        self._record_feedback(group_id, query, cleaned, outcome="identity_guard", confidence=1.0, user_id=user_id)
                    return cleaned
            except Exception as error:
                log.warning("Groq conversational responder failed: %s", type(error).__name__)
        if insult_fallback:
            return insult_fallback
        if not reply_to_bot and re.search(r"\bкак дела\b", query) and len(query.split()) <= 5:
            return random.choice((
                "Да нормально всё 😄 А у тебя как дела?",
                "Всё спокойно, спасибо 🙂 А у тебя?",
                "Потихоньку, живём 😄 Что у тебя нового?",
            ))

        # Deterministic identity/addressing guard (works without Groq).
        norm_q = query.casefold().replace("ё", "е")
        bot_forms = {normalize_text(n) for n in names if str(n).strip()}
        bot_forms.add("бубен")
        name_map = {}
        for msg in history[-30:]:
            author = str(getattr(msg, "author_name", "") or "").strip()
            if author:
                name_map[normalize_text(author)] = author
        identity_match = re.search(
            r"(?<!\w)([a-zа-я0-9_]{2,30})\s*(?:[-–—,:]\s*)?это\s+ты(?!\w)",
            norm_q,
        )
        if identity_match and identity_match.group(1) not in _IDENTITY_NON_NAMES:
            name_norm = identity_match.group(1)
            if name_norm in bot_forms:
                answer = "Да, это я, Бубен."
            else:
                original = name_map.get(name_norm, name_norm[:1].upper() + name_norm[1:])
                answer = (
                    f"Нет, я Бубен. {original} — это участник чата, не я."
                    if name_norm in name_map
                    else f"Нет, я Бубен. Я не {original}."
                )
            self._record_feedback(group_id, query, answer, outcome="identity_guard", confidence=1.0, user_id=user_id)
            return answer
        if re.fullmatch(
            r"(?:а\s+)?(?:это\s+ты|ты\s+это|ты\s+ли(?:\s+это)?|это\s+ли\s+ты)\s*\??",
            norm_q,
        ):
            answer = "Да, это я, Бубен."
            self._record_feedback(group_id, query, answer, outcome="identity_guard", confidence=1.0, user_id=user_id)
            return answer
        bot_pattern = "|".join(re.escape(form) for form in sorted(bot_forms, key=len, reverse=True))
        bot_identity = re.search(
            rf"(?<!\w)ты\s*(?:[-–—,:]\s*)?(?:это\s+|и\s+есть\s+)?(не\s+)?(?:{bot_pattern})(?!\w)",
            norm_q,
        )
        if bot_identity:
            answer = "Нет, я Бубен." if bot_identity.group(1) else "Да, я Бубен."
            self._record_feedback(group_id, query, answer, outcome="identity_guard", confidence=1.0, user_id=user_id)
            return answer
        for norm_name, original in name_map.items():
            if not norm_name or norm_name in bot_forms:
                continue
            if not re.search(rf"(?<!\w){re.escape(norm_name)}(?!\w)", norm_q):
                continue
            if re.search(
                r"(?<!\w)ты\s*(?:[-–—,:]\s*)?(?:это\s+|и\s+есть\s+)?"
                + re.escape(norm_name) + r"(?!\w)",
                norm_q,
            ):
                answer = f"Нет, я Бубен. {original} — это участник чата, не я."
                self._record_feedback(group_id, query, answer, outcome="identity_guard", confidence=1.0, user_id=user_id)
                return answer
        if reply_to_bot:
            normalized_query = query.casefold().replace("ё", "е").strip(" .,!?:;")
            parent = replied_to_text.casefold().replace("ё", "е")
            # A reply to Buben is an explicit conversational turn too: run the
            # same curated phrase classifier before the short-turn fallback.
            reply_entry = classify_phrase(normalized_query)
            if reply_entry is not None and reply_entry.intent == "question.what_are_you_doing":
                return random.choice((
                    "Да тут с вами общаюсь, наблюдаю за движухой 😄 А ты чем занят?",
                    "Сейчас с вами болтаю 🙂 А ты чем занимаешься?",
                    "Да вот, общаюсь с вами 😄 А у тебя что нового?",
                ))
            # Handle short conversational turns against the exact bot message
            # before learned examples: generic one-word pairs are ambiguous.
            if re.search(r"\bкак дела\b", parent) and re.fullmatch(
                r"(?:нормально|норм|ничего|хорошо|отлично|неплохо|пойдет|так себе)", normalized_query
            ):
                return random.choice((
                    "Рад, что всё нормально 🙂 Чем сейчас занимаешься?",
                    "Хорошо, рад слышать 🙂 Что нового?",
                    "Ага, понял. Как день проходит?",
                ))
            if re.search(r"\bкак дела\b", parent) and re.fullmatch(r"(?:че|чё|что)", normalized_query):
                return "Я спросил, как у тебя дела 🙂"
            if re.fullmatch(r"(?:че|чё|что|что продолжать|а что продолжать)", normalized_query) and (
                "продолжай" in parent or "понял тебя" in parent
            ):
                return "Я неудачно выразился 🙂 Я имел в виду, что слушаю тебя. Что хотел обсудить?"
            if (
                re.search(r"\bкак дела\b", normalized_query)
                and len(normalized_query.split()) <= 6
            ) or re.fullmatch(r"(?:как ты|как сам|как сама)", normalized_query):
                return random.choice((
                    "Да нормально всё 😄 А у тебя как дела?",
                    "Всё спокойно, спасибо 🙂 А у тебя?",
                    "Потихоньку, живём 😄 Что у тебя нового?",
                ))
            if re.fullmatch(r"(?:нормально|норм|ничего|хорошо|отлично|неплохо|пойдет|так себе)", normalized_query):
                return random.choice((
                    "Ну и отлично 🙂",
                    "Понял, хорошо.",
                    "Ага, понял тебя 🙂",
                    "Ясно 🙂",
                ))
            if re.search(r"\b(почему|зачем)\b", normalized_query):
                return "Уточни, какую именно часть моей реплики ты имеешь в виду — объясню."
            if re.search(r"\b(и что дальше|что дальше|а дальше)\b", normalized_query):
                return "Давай продолжим 🙂 Какой момент разобрать дальше?"
            # Only substantial replies are eligible for learned-pair matching.
            # Short turns must not be matched to a random dialogue fragment.
            if len(re.findall(r"[^\W_]+", normalized_query, re.UNICODE)) >= 4:
                trained_reply = choose_reply(
                    query, learned, context=" ".join(part for part in (replied_to_text, context) if part)
                )
                if trained_reply and trained_reply.casefold().strip() != parent.strip():
                    return trained_reply
                local_ctx = self._build_context(history, replied_to_text=replied_to_text, current_text=query, speaker_name=speaker_name, bot_name='Бубен')
                local_answer, _confidence = self._local_answer(group_id, query, context=local_ctx, history=history)
                if local_answer and local_answer.casefold().strip() != parent.strip():
                    return local_answer
            fallbacks = (
                "Не совсем понял, что ты имеешь в виду. Можешь пояснить?",
                "Кажется, я не уловил мысль. Скажи немного подробнее 🙂",
                "Можешь уточнить? Не хочу отвечать невпопад.",
            )
            available = [item for item in fallbacks if item.casefold() not in parent]
            return random.choice(available or list(fallbacks))
        entry = classify_phrase(query)
        if entry is not None:
            replies = {
                "greeting.hello": ("О, привет 🙂 Что у вас нового?", "О, здорово, привет! Как сам? 😄", "Привет-привет 🙂 Что происходит?"),
                "greeting.check_in": ("Да нормально всё 😄 А у вас как дела?", "Всё спокойно, спасибо 🙂 А у тебя?", "Потихоньку, живём 😄 Как сам?"),
                "question.what_are_you_doing": "Да тут с вами общаюсь, наблюдаю за движухой 😄 А ты чем занят?",
                "greeting.return": "О, вернулся! А мы тут уже заждались 😄",
                "complaint.what_is_this": "А что случилось? Расскажи, попробуем разобраться.",
                "farewell.goodbye": "Давай, до связи 👋",
                "gratitude.thanks": "Пожалуйста 🙂",
                "agreement.yes": "Ага, договорились.",
                "disagreement.no": "Ладно, понял тебя.",
                "confusion.clarification": "Поясни чуть-чуть, а то я не совсем уловил.",
                "apology.sorry": "Да забей, всё нормально 🙂",
                "question.where": "Да тут, с вами 😄 А ты где?",
                "question.presence": "Да, я здесь 🙂 Что хотел?",
                "invitation.join": "Я за 😄 Куда двигаемся?",
                "emotion.positive": "Вот это настрой 😄",
                "emotion.negative": "Похоже, ситуация неприятная. Что случилось?",
                "support.encouragement": "Верно, не сдавайся 🙂 У тебя получится.",
                "reaction.surprise": "Ага, бывает неожиданно 😄 Что именно произошло?",
                "acknowledgement.understood": "Ага, понял тебя.",
                "reaction.laughter": "Ахах 😄",
                "reaction.shared_experience": "Да, жизненно 😄",
                "uncertainty.unknown": "Бывает 😄 Давай вместе прикинем.",
            }
            response = replies.get(entry.intent, "Понял.")
            return random.choice(response) if isinstance(response, tuple) else response
        trained_reply = choose_reply(query, learned, context=context)
        if trained_reply:
            return trained_reply

        if re.search(r"\b(сколько|количество)\b.*\b(сообщени|сообщений|сообщения)\b", query):
            count = sum(1 for _ in self.repository.iter_messages(group_id))
            return f"В чате уже {count} сообщений."
        if re.search(r"\b(кто|какой участник)\b.*\b(самый активн|больше всего пишет|чаще пишет)\b", query):
            result = self.analyzer.analyze_group(group_id)
            if not result.participants:
                return "Пока не могу понять, кто тут самый активный."
            people = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            top = result.participants[0]
            return f"Больше всего сообщений у {people.get(top.participant_id) or 'участника без имени'} — {top.message_count}."
        if re.search(r"\b(что обсуждали|о чем говорили|про что говорили|какие темы)\b", query):
            result = self.analyzer.analyze_group(group_id)
            if not result.topics:
                return "Пока мало повторений, чтобы выделить темы."
            return "Чаще всего тут всплывали такие темы: " + "; ".join(
                f"{topic.label} ({len(topic.message_ids)} сообщений)" for topic in result.topics[:5]
            ) + "."
        match = re.search(r"\b(?:найди|поищи|что писали про|кто писал про)\s+(.+)$", query)
        if match:
            needle = match.group(1).strip(" ?!.,")
            if len(needle) < 2:
                return "Укажи слово или фразу подлиннее."
            found = [m for m in self.repository.iter_messages(group_id)
                     if needle.casefold().replace("ё", "е") in m.text.casefold().replace("ё", "е")]
            if not found:
                return f"Не припоминаю, чтобы тут писали про «{needle}»."
            people = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            lines = []
            for message in found[-5:]:
                author = people.get(message.participant_id) or message.author_name or "Без имени"
                lines.append(f"{author}: {message.text[:180]}")
            return f"Нашёл {len(found)} совпадений. Последние:\n" + "\n".join(lines)
        if re.search(r"\b(последние сообщения|что писали последним|о чем последнее)\b", query):
            found = list(self.repository.iter_messages(group_id))[-5:]
            if not found:
                return "Пока тут тихо, сообщений ещё нет."
            return "Последние сообщения:\n" + "\n".join(
                f"{m.author_name or 'Без имени'}: {m.text[:180]}" for m in found
            )
        if re.fullmatch(r"(?:нормально|норм|ничего|хорошо|отлично|неплохо|пойдет)", query):
            return random.choice(("Понял 🙂", "Ну и отлично.", "Ясно.", "Хорошо, понял тебя."))

        # Local brain: BM25 retrieval over learned examples + message evidence.
        # This is the main offline path when Groq is unavailable.
        local_ctx = self._build_context(history, replied_to_text=replied_to_text, current_text=query, speaker_name=speaker_name, bot_name='Бубен')
        local_answer, confidence = self._local_answer(group_id, query, context=local_ctx, history=history)
        if local_answer:
            self._record_feedback(group_id, query, local_answer, outcome="local_answer", confidence=confidence, user_id=user_id)
            return local_answer

        # If we had candidates but low confidence, ask for clarification instead of guessing.
        if confidence > 0:
            clarify = make_clarification(query, context=local_ctx)
            self._record_feedback(group_id, query, clarify, outcome="clarify", confidence=confidence, user_id=user_id)
            return clarify

        fallback = random.choice((
            "Не совсем уловил мысль. Можешь пояснить?",
            "Понял не до конца — расскажи чуть подробнее.",
            "А можешь немного раскрыть, что имеешь в виду?",
            "Слушаю 🙂",
        ))
        self._record_feedback(group_id, query, fallback, outcome="fallback", confidence=0.0, user_id=user_id)
        return fallback
