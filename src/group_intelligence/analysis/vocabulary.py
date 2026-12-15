"""Lightweight Russian word observation and category lexicon for group chats."""
from __future__ import annotations

import re
from collections import Counter

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = frozenset("""
а без бы был была были быть в вам вас весь во вот все всё вы где да даже для до его ее её если есть ещё же за здесь и из или им их к как ко когда кто ли либо мне может мы на над надо наш не него нее нее нет ни них но ну о об один она они оно от по под после потому при про раз с сам своя свой себя так такой там тут те тем то того той только том ты у уже хотя чем через что чтобы эта эти это я какой какая какие какого какую зачем почему сколько чего куда откуда можешь можно расскажи рассказывать скажи сказать покажи показать объясни объяснить подскажи помоги найди ищи исследуй изучи разбери напиши напиши дай слово слова пожалуйста думаешь
""".split())

# Curated roots: broad enough for ordinary inflections, conservative enough
# not to turn every incidental substring into a category.
_ROOTS = {
    "приветствие": ("привет", "здравств", "даров", "здоров", "салют", "хай"),
    "эмоции": ("рад", "груст", "зл", "бес", "скуч", "ненавид", "устал", "кайф", "смеш", "страш", "обид"),
    "общение и сленг": ("кринж", "имба", "рофл", "лол", "ахах", "хз", "чел", "бро", "чувак", "чувств", "движ", "тус", "изи", "ща", "щас"),
    "мат и ругань": ("бля", "пизд", "хуй", "еба", "ебл", "сука", "нахуй", "нахер"),
    "работа и учёба": ("работ", "учеб", "урок", "экзам", "офис", "началь", "коллег", "домашк", "универ"),
    "деньги и покупки": ("деньг", "зарплат", "оплат", "куп", "цен", "рубл", "сом", "заказ", "магаз"),
    "еда и напитки": ("ед", "куш", "обед", "ужин", "завтрак", "вкус", "пицц", "кофе", "чай", "вод"),
    "игры и развлечения": ("игр", "катк", "пабг", "дот", "майнкрафт", "стрим", "кино", "фильм", "музык", "песн"),
    "технологии": ("телефон", "комп", "ноут", "код", "бот", "интернет", "сайт", "прилож", "нейросет", "айфон"),
    "отношения": ("отнош", "девуш", "парен", "любов", "свидан", "жен", "муж", "семь", "друж"),
    "время": ("сегодня", "завтра", "вчера", "сейчас", "потом", "утр", "вечер", "ноч", "минут", "час"),
    "погода и природа": ("погод", "дожд", "снег", "ветер", "солнеч", "холод", "жар", "мороз", "облач"),
    "места и перемещения": ("дом", "город", "улиц", "школ", "универ", "ехать", "пошел", "пошла", "гуля", "приех"),
    "действия": ("дела", "делаешь", "смотр", "слуш", "чита", "пиш", "сплю", "спать", "спал", "бег", "игра", "готов"),
    "вопросы": ("кто", "что", "где", "когда", "почему", "зачем", "как", "сколько", "какой", "какая"),
    "согласие": ("ага", "угу", "окей", "соглас", "конечно", "точно"),
    "несогласие": ("неа", "нет", "против", "вряд"),
}
_ROOT_LOOKUP = tuple(
    sorted(((root, category) for category, roots in _ROOTS.items() for root in roots),
           key=lambda item: len(item[0]), reverse=True)
)


def normalize_word(value: str) -> str:
    return re.sub(r"[^\w-]", "", str(value).casefold().replace("ё", "е"), flags=re.UNICODE)


def classify_word(word: str) -> str:
    """Return a human-readable category, or 'прочее' when evidence is weak."""
    value = normalize_word(word)
    if not value:
        return "прочее"
    for root, category in _ROOT_LOOKUP:
        if value.startswith(root):
            return category
    return "прочее"


def extract_word_observations(text: str, *, limit: int = 40) -> list[tuple[str, str]]:
    """Copy meaningful words from a message, preserving normalized forms and categories."""
    counts = Counter(
        normalize_word(token) for token in _TOKEN.findall(str(text).casefold())
    )
    result = []
    for word, _ in counts.most_common():
        if len(word) < 2 or word in _STOP or word.isdigit():
            continue
        result.append((word, classify_word(word)))
        if len(result) >= max(1, limit):
            break
    return result
