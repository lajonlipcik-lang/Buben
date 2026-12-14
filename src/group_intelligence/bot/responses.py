"""Rule-based, evidence-grounded replies. No ML/LLM and no invented chat facts."""
from __future__ import annotations

import re
from collections import Counter

from ..analysis import ConversationAnalyzer
from ..analysis.lexicon import classify_phrase
from ..ids import make_group_id


def _clean_query(text: str, names: list[str]) -> str:
    value = text.casefold().replace("ё", "е").strip()
    for name in sorted(names, key=len, reverse=True):
        value = re.sub(rf"^\\s*{re.escape(name.casefold().replace('ё', 'е'))}\\b[,:;.!?—–-]*\\s*", "", value)
    return " ".join(value.split()).strip(" ,.!?;:")


class ResponseEngine:
    """Small deterministic responder backed by the group's persisted history."""

    def __init__(self, repository):
        self.repository = repository
        self.analyzer = ConversationAnalyzer(repository)

    def respond(self, chat_id: int, text: str, names: list[str]) -> str:
        group_id = make_group_id(chat_id)
        query = _clean_query(text, names)
        entry = classify_phrase(query)
        if entry is not None:
            replies = {
                "greeting.hello": "Привет! Я на связи. Что разберём?",
                "greeting.check_in": "Всё спокойно. Я читаю историю чата и отвечаю только по тому, что могу подтвердить. А у вас как?",
                "question.what_are_you_doing": "Сейчас разбираю сообщения группы: ищу темы, повторения и явные ответы. Без нейросетей и догадок.",
                "greeting.return": "С возвращением! Я продолжаю собирать историю чата.",
                "complaint.what_is_this": "Похоже, что-то пошло не так. Напиши, что именно проверить — посмотрю по сообщениям.",
                "farewell.goodbye": "Пока! Буду здесь, когда понадоблюсь.",
                "gratitude.thanks": "Пожалуйста 🙂",
                "agreement.yes": "Принял.",
                "disagreement.no": "Понял, не буду считать это согласием.",
                "confusion.clarification": "Уточни, что именно разобрать: участника, тему или конкретное сообщение?",
                "apology.sorry": "Всё нормально, продолжаем.",
            }
            return replies.get(entry.intent, "Понял.")

        if re.search(r"\\b(сколько|количество)\\b.*\\b(сообщени|сообщений|сообщения)\\b", query):
            count = sum(1 for _ in self.repository.iter_messages(group_id))
            return f"В сохранённой истории {count} сообщений."

        if re.search(r"\\b(кто|какой участник)\\b.*\\b(самый активн|больше всего пишет|чаще пишет)\\b", query):
            result = self.analyzer.analyze_group(group_id)
            if not result.participants:
                return "В сохранённой истории пока нет сообщений с определёнными авторами."
            people = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            top = result.participants[0]
            return f"Больше всего сообщений у {people.get(top.participant_id) or 'участника без имени'} — {top.message_count}."

        if re.search(r"\\b(что обсуждали|о чем говорили|про что говорили|какие темы)\\b", query):
            result = self.analyzer.analyze_group(group_id)
            if not result.topics:
                return "Пока не могу выделить повторяющиеся темы: в истории мало совпадающих слов."
            return "По повторяющимся словам вижу такие темы: " + "; ".join(
                f"{topic.label} ({len(topic.message_ids)} сообщений)" for topic in result.topics[:5]
            ) + ". Это группировка по словам, не понимание смысла."

        match = re.search(r"\\b(?:найди|поищи|что писали про|кто писал про)\\s+(.+)$", query)
        if match:
            needle = match.group(1).strip(" ?!.,")
            if len(needle) < 2:
                return "Укажи слово или фразу подлиннее."
            found = [m for m in self.repository.iter_messages(group_id)
                     if needle.casefold().replace("ё", "е") in m.text.casefold().replace("ё", "е")]
            if not found:
                return f"В сохранённой истории не нашёл «{needle}»."
            people = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            lines = []
            for message in found[-5:]:
                author = people.get(message.participant_id) or message.author_name or "Без имени"
                lines.append(f"{author}: {message.text[:180]}")
            return f"Нашёл {len(found)} совпадений. Последние:\\n" + "\\n".join(lines)

        if re.search(r"\\b(последние сообщения|что писали последним|о чем последнее)\\b", query):
            found = list(self.repository.iter_messages(group_id))[-5:]
            if not found:
                return "История пока пустая."
            return "Последние сообщения:\\n" + "\\n".join(
                f"{m.author_name or 'Без имени'}: {m.text[:180]}" for m in found
            )

        return ("Я пока не смог точно распознать запрос. Не хочу выдумывать ответ. "
                "Могу проверить активность, повторяющиеся темы или найти сообщения по слову.")
