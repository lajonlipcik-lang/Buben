"""Детерминированная аналитика групповых переписок без ML/LLM.

Все выводы основаны на частотах, совпадениях слов, явных reply и реакциях,
сохранённых в экспорте. Лексические группы не являются семантическим пониманием.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable
from uuid import UUID

from ..interfaces import MessageRepository
from ..models import Message
from .lexicon import PhraseEntry, classify_phrase as classify_lexicon_phrase

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_STOPWORDS = frozenset("""
а без более бы был была были быть в вам вас весь во вот все всего всех вы где да даже для до его ее если есть ещё же за здесь и из или им их к как ко когда кто ли либо мне может мы на над надо наш не него нее нет ни них но ну о об один она они оно от по под после потому что при про раз с сам своя свой себя так такой там те тем то того той только том ты у уже хотя чем через что чтобы эта эти это я
the a an and are as at be been but by for from had has have he her hers him his i if in into is it its me my of on or our she that the their them then there they this to was we were what when where which who will with you your
""".split())


@dataclass(frozen=True, slots=True)
class AnalysisConfig:
    inactivity_gap: timedelta = timedelta(minutes=30)
    topic_similarity: float = 0.35
    min_topic_messages: int = 2
    max_topics: int = 20
    min_phrase_frequency: int = 3
    max_phrase_words: int = 4
    min_author_messages: int = 5
    min_pattern_frequency: int = 3

    def __post_init__(self) -> None:
        if self.inactivity_gap.total_seconds() <= 0:
            raise ValueError("inactivity_gap должен быть положительным")
        if not 0 < self.topic_similarity <= 1:
            raise ValueError("topic_similarity должен быть в диапазоне (0, 1]")
        for name in ("min_topic_messages", "max_topics", "min_phrase_frequency",
                     "max_phrase_words", "min_author_messages",
                     "min_pattern_frequency"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} должен быть не меньше 1")


@dataclass(frozen=True, slots=True)
class ActivityDay:
    day: date
    message_count: int
    participant_count: int


@dataclass(frozen=True, slots=True)
class ConversationWindow:
    start: datetime
    end: datetime
    message_count: int
    participant_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class TopicCluster:
    label: str
    terms: tuple[str, ...]
    message_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class PhraseFrequency:
    phrase: str
    message_count: int


@dataclass(frozen=True, slots=True)
class ParticipantStatistics:
    participant_id: UUID
    message_count: int
    word_count: int
    average_words_per_message: float
    active_days: int
    replies_received: int
    reactions_received: int
    top_received_reactions: tuple[tuple[str, int], ...]
    top_terms: tuple[str, ...]
    stable_phrases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GroupAnalysis:
    group_id: UUID
    message_count: int
    period_start: datetime | None
    period_end: datetime | None
    activity_by_day: tuple[ActivityDay, ...]
    conversation_windows: tuple[ConversationWindow, ...]
    topics: tuple[TopicCluster, ...]
    recurring_phrases: tuple[PhraseFrequency, ...]
    participants: tuple[ParticipantStatistics, ...]
    limitations: tuple[str, ...]


def _tokens(text: str) -> list[str]:
    return [word.replace("ё", "е") for word in _TOKEN.findall(text.casefold())]


def _content_tokens(text: str) -> list[str]:
    return [word for word in _tokens(text) if word not in _STOPWORDS and len(word) > 1]


def _ngrams(words: list[str], maximum: int):
    for size in range(2, min(maximum, len(words)) + 1):
        for index in range(len(words) - size + 1):
            phrase = words[index:index + size]
            if any(word not in _STOPWORDS for word in phrase):
                yield " ".join(phrase)


class ConversationAnalyzer:
    """Анализатор поверх read-only MessageRepository."""

    def __init__(self, repository: MessageRepository,
                 config: AnalysisConfig | None = None) -> None:
        self.repository = repository
        self.config = config or AnalysisConfig()

    @staticmethod
    def classify_phrase(text: str) -> PhraseEntry | None:
        """Classify an exact curated phrase without guessing by loose similarity.

        Exposes the reviewed phrase lexicon through the analysis engine so
        callers use the same normalization and intent labels.
        """
        return classify_lexicon_phrase(text)

    def analyze_group(self, group_id: UUID, *,
                      start: datetime | None = None,
                      end: datetime | None = None) -> GroupAnalysis:
        messages = list(self.repository.iter_messages(
            group_id, start=start, end=end, batch_size=1000))
        return self.analyze_messages(group_id, messages)

    def analyze_messages(self, group_id: UUID,
                         messages: Iterable[Message]) -> GroupAnalysis:
        ordered = sorted((m for m in messages if m.group_id == group_id),
                         key=lambda m: m.sort_key)
        if not ordered:
            return GroupAnalysis(group_id, 0, None, None, (), (), (), (), (), (
                "Нет сообщений в выбранном диапазоне.",
            ))

        days = self._activity(ordered)
        windows = self._windows(ordered)
        topics = self._topics(ordered)
        phrases = self._recurring_phrases(ordered)
        participants = self._participants(ordered)
        return GroupAnalysis(
            group_id=group_id,
            message_count=len(ordered),
            period_start=ordered[0].timestamp,
            period_end=ordered[-1].timestamp,
            activity_by_day=days,
            conversation_windows=windows,
            topics=topics,
            recurring_phrases=phrases,
            participants=participants,
            limitations=(
                "Темы группируются по пересечению слов, а не по смыслу.",
                "Учитываются только явные reply, сохранённые в архиве.",
                "Реакции показывают реакции на сообщения автора; кто именно поставил реакцию, неизвестно.",
                "Выводы зависят от полноты и качества импортированной истории.",
            ),
        )

    @staticmethod
    def _activity(messages: list[Message]) -> tuple[ActivityDay, ...]:
        counts: dict[date, list] = {}
        for message in messages:
            bucket = counts.setdefault(message.timestamp.date(), [0, set()])
            bucket[0] += 1
            if message.participant_id is not None:
                bucket[1].add(message.participant_id)
        return tuple(ActivityDay(day, value[0], len(value[1]))
                     for day, value in sorted(counts.items()))

    def _windows(self, messages: list[Message]) -> tuple[ConversationWindow, ...]:
        groups: list[list[Message]] = []
        for message in messages:
            if (not groups or message.timestamp - groups[-1][-1].timestamp
                    > self.config.inactivity_gap):
                groups.append([message])
            else:
                groups[-1].append(message)
        return tuple(ConversationWindow(
            group[0].timestamp, group[-1].timestamp, len(group),
            tuple(sorted({m.participant_id for m in group
                          if m.participant_id is not None}, key=str)))
            for group in groups)

    def _topics(self, messages: list[Message]) -> tuple[TopicCluster, ...]:
        # Inverted index avoids scanning every existing cluster for a message
        # with no shared terms. Distinct member-term sets avoid repeated work
        # when thousands of messages use the same vocabulary.
        clusters: list[dict] = []
        term_to_clusters: dict[str, set[int]] = defaultdict(set)
        for message in messages:
            terms = frozenset(_content_tokens(message.text))
            if not terms:
                continue
            candidates: set[int] = set()
            for term in terms:
                candidates.update(term_to_clusters.get(term, ()))
            best_index, best_score = None, -1.0
            for index in sorted(candidates):
                cluster = clusters[index]
                pair_scores = []
                for known in cluster["member_terms"]:
                    union = terms | known
                    pair_scores.append(len(terms & known) / len(union) if union else 0.0)
                score = min(pair_scores, default=0.0)
                if score >= self.config.topic_similarity and score > best_score:
                    best_index, best_score = index, score
            if best_index is not None:
                cluster = clusters[best_index]
                cluster["ids"].append(message.id)
                cluster["member_terms"].add(terms)
                cluster["counts"].update(terms)
                for term in terms:
                    term_to_clusters[term].add(best_index)
            else:
                index = len(clusters)
                clusters.append({"ids": [message.id], "member_terms": {terms},
                                 "terms": set(terms), "counts": Counter(terms)})
                for term in terms:
                    term_to_clusters[term].add(index)
        clusters = [c for c in clusters
                    if len(c["ids"]) >= self.config.min_topic_messages]
        clusters.sort(key=lambda c: (-len(c["ids"]), tuple(sorted(c["terms"]))))
        result = []
        for cluster in clusters[:self.config.max_topics]:
            terms = tuple(word for word, _ in sorted(
                cluster["counts"].items(), key=lambda item: (-item[1], item[0]))[:5])
            result.append(TopicCluster(" · ".join(terms[:3]), terms,
                                       tuple(cluster["ids"])))
        return tuple(result)

    def _recurring_phrases(self, messages: list[Message]) -> tuple[PhraseFrequency, ...]:
        counts: Counter[str] = Counter()
        for message in messages:
            counts.update(set(_ngrams(_tokens(message.text), self.config.max_phrase_words)))
        found = [(phrase, count) for phrase, count in counts.items()
                 if count >= self.config.min_phrase_frequency]
        found.sort(key=lambda item: (-item[1], item[0]))
        return tuple(PhraseFrequency(phrase, count) for phrase, count in found[:100])

    def _participants(self, messages: list[Message]) -> tuple[ParticipantStatistics, ...]:
        by_id: dict[UUID, list[Message]] = defaultdict(list)
        by_message = {message.id: message for message in messages}
        replies = Counter()
        for message in messages:
            if message.reply_to_message_id in by_message:
                parent = by_message[message.reply_to_message_id]
                if parent.participant_id is not None:
                    replies[parent.participant_id] += 1

        for message in messages:
            if message.participant_id is not None:
                by_id[message.participant_id].append(message)

        result = []
        for participant_id, authored in by_id.items():
            word_counts: Counter[str] = Counter()
            phrase_counts: Counter[str] = Counter()
            total_words = 0
            active_days = set()
            reactions = 0
            reaction_values: Counter[str] = Counter()
            for message in authored:
                words = _content_tokens(message.text)
                total_words += len(_tokens(message.text))
                word_counts.update(words)
                phrase_counts.update(set(_ngrams(_tokens(message.text), 3)))
                active_days.add(message.timestamp.date())
                reactions += sum(reaction.count for reaction in message.reactions)
                reaction_values.update({reaction.value: reaction.count
                                        for reaction in message.reactions})
            count = len(authored)
            stable = tuple(phrase for phrase, frequency in sorted(
                phrase_counts.items(), key=lambda item: (-item[1], item[0]))
                if frequency >= self.config.min_pattern_frequency)[:10]
            if count < self.config.min_author_messages:
                stable = ()
            result.append(ParticipantStatistics(
                participant_id=participant_id,
                message_count=count,
                word_count=total_words,
                average_words_per_message=round(total_words / count, 2),
                active_days=len(active_days),
                replies_received=replies[participant_id],
                reactions_received=reactions,
                top_received_reactions=tuple(reaction_values.most_common(5)),
                top_terms=tuple(word for word, _ in word_counts.most_common(10)),
                stable_phrases=stable,
            ))
        result.sort(key=lambda item: (-item.message_count, str(item.participant_id)))
        return tuple(result)
