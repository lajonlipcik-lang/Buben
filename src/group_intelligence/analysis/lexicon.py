"""Curated, deterministic Russian phrase lexicon.

This is a seed dictionary, not a semantic model. Entries are intentionally
separated by communicative intent so that similar-looking phrases with
different meanings are not collapsed into one category.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def normalize_phrase(value: str) -> str:
    """Normalize case, ё/е, punctuation and whitespace for exact lookup."""
    return " ".join(
        token.replace("ё", "е")
        for token in _WORD.findall(value.casefold())
    )


@dataclass(frozen=True, slots=True)
class PhraseEntry:
    intent: str
    canonical: str
    variants: tuple[str, ...]


# Add variants only when they express the same conversational function.
# Keep complaints separate from neutral questions about someone's wellbeing.
_ENTRIES = (
    PhraseEntry("greeting.check_in", "как дела", (
        "как дела", "ну как дела", "ну что как дела", "ну че как дела",
        "ну чё как дела", "как делишки", "ну как делишки",
        "ну че как делишки", "ну чё как делишки", "как поживаешь",
        "как поживаете", "как ты", "ну как ты", "ты как",
        "как жизнь", "ну как жизнь", "как сам", "как сама",
        "как оно", "ну как оно", "как твои дела", "как ваши дела",
        "че нового", "чё нового", "что нового", "ну что нового",
        "как настрой", "как настроение", "как самочувствие",
        "как ты поживаешь", "как поживаешь там", "ну как сам",
        "ну как сама", "ты как поживаешь", "как у тебя дела",
        "как у вас дела", "ну как у тебя дела", "ну как у вас дела",
    )),
    PhraseEntry("greeting.hello", "привет", (
        "привет", "приветик", "прив", "здравствуй", "здравствуйте",
        "доброе утро", "добрый день", "добрый вечер", "доброго дня",
        "доброго вечера", "хай", "салют", "здорово", "дарова",
        "дратути", "ку", "йо",
    )),
    PhraseEntry("question.what_are_you_doing", "что делаешь", (
        "что делаешь", "че делаешь", "чё делаешь", "ну что делаешь",
        "ну че делаешь", "ну чё делаешь", "что сейчас делаешь",
        "что делаешь сейчас", "что ты делаешь", "ну что ты делаешь",
        "че ты делаешь", "чё ты делаешь", "ты че делаешь", "ты чё делаешь",
        "чем занимаешься", "ну чем занимаешься", "чем ты занимаешься",
        "ты чем занимаешься", "чем занят", "чем занята",
        "ну чем занят", "ну чем занята", "что творишь", "ну что творишь",
        "как проводишь время", "чем сейчас занимаешься",
    )),
    PhraseEntry("greeting.return", "давно не виделись", (
        "давно не виделись", "давно не общались", "сто лет не виделись",
        "куда пропал", "куда пропала", "давно тебя не было",
        "давно тебя не слышно",
    )),
    PhraseEntry("complaint.what_is_this", "что за дела", (
        "что за дела", "ну что за дела", "ну что за дела а",
        "это что за дела", "что происходит", "что тут происходит",
        "вы что творите", "ну и дела",
    )),
    PhraseEntry("farewell.goodbye", "пока", (
        "пока", "давай", "до свидания", "до встречи", "увидимся",
        "до скорого", "счастливо", "бывай", "спокойной ночи",
        "доброй ночи", "я пошел", "я пошла", "мне пора",
    )),
    PhraseEntry("gratitude.thanks", "спасибо", (
        "спасибо", "спс", "пасиб", "пасиба", "благодарю",
        "огромное спасибо", "большое спасибо", "спасибо большое",
        "респект", "мерси",
    )),
    PhraseEntry("agreement.yes", "согласие", (
        "да", "ага", "угу", "конечно", "точно", "верно",
        "согласен", "согласна", "без проблем", "ок", "окей",
        "хорошо", "договорились", "так и есть",
    )),
    PhraseEntry("disagreement.no", "несогласие", (
        "нет", "неа", "не", "нифига", "не согласен",
        "не согласна", "не думаю", "вряд ли", "неправда",
        "это не так", "совсем нет",
    )),
    PhraseEntry("confusion.clarification", "уточнение", (
        "что", "чего", "в смысле", "что ты имеешь в виду",
        "что имеешь в виду", "не понял", "не поняла",
        "можешь пояснить", "можно подробнее", "поясни",
        "объясни", "как это понимать",
    )),
    PhraseEntry("apology.sorry", "извинение", (
        "извини", "извините", "сорри", "прости", "простите",
        "прошу прощения", "виноват", "виновата", "мой косяк",
    )),
    PhraseEntry("question.presence", "ты здесь", (
        "ты тут", "ты здесь", "бубен ты тут", "бубен ты здесь",
        "ты на месте", "есть кто",
    )),
    PhraseEntry("question.where", "где ты", (
        "ты где", "где ты", "где пропал", "куда пропал", "куда пропала",
        "ты куда", "куда идешь", "куда идёшь", "ты дома",
    )),
    PhraseEntry("invitation.join", "погнали", (
        "го", "погнали", "пошли", "го гулять", "пошли гулять",
        "го играть", "погнали играть", "го в игру", "пошли вместе",
    )),
    PhraseEntry("emotion.positive", "положительная реакция", (
        "круто", "класс", "кайф", "имба", "топ", "огонь", "зачет",
        "зачёт", "молодец", "красавчик", "красавица", "супер", "отлично",
    )),
    PhraseEntry("emotion.negative", "негативная реакция", (
        "жесть", "капец", "пиздец", "блин", "черт", "чёрт", "хреново",
        "ужас", "кошмар", "достало", "бесит",
    )),
    PhraseEntry("support.encouragement", "поддержка", (
        "держись", "не переживай", "не парься", "все будет хорошо",
        "всё будет хорошо", "удачи", "ты справишься", "не сдавайся",
    )),
    PhraseEntry("reaction.surprise", "удивление", (
        "серьезно", "серьёзно", "да ладно", "неужели", "ого",
        "ничего себе", "вот это да", "офигеть",
    )),
    PhraseEntry("reaction.laughter", "смех", (
        "ахах", "ахаха", "ахахах", "хаха", "хахаха", "лол", "кек", "ору", "угар",
    )),
    PhraseEntry("reaction.shared_experience", "узнавание", (
        "жиза", "жизненно", "у меня так же", "тоже самое", "то же самое",
        "вот именно", "жизнь такая",
    )),
    PhraseEntry("uncertainty.unknown", "неуверенность", (
        "хз", "без понятия", "не знаю", "понятия не имею",
    )),
    PhraseEntry("acknowledgement.understood", "понимание", (
        "понял", "поняла", "ясно", "понятно", "бывает", "принял",
        "приняла", "теперь понятно",
    )),
)

PHRASE_LEXICON: tuple[PhraseEntry, ...] = _ENTRIES
_LOOKUP = {
    normalize_phrase(variant): entry
    for entry in _ENTRIES
    for variant in entry.variants
}


def classify_phrase(text: str) -> PhraseEntry | None:
    """Return an exact normalized lexicon match; never guess by loose overlap."""
    return _LOOKUP.get(normalize_phrase(text))


def phrase_variants(intent: str) -> tuple[str, ...]:
    """Return curated variants for an intent, or an empty tuple."""
    for entry in _ENTRIES:
        if entry.intent == intent:
            return entry.variants
    return ()
