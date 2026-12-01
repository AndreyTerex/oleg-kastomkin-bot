"""Дешёвая проверка реплики Олега перед отправкой: не бред ли это.

Слабые бесплатные модели к вечеру (когда сильные выбрали суточный лимит) пишут невпопад: толкуют опечатку
в имени как вопрос («Олкг — это ритмичный способ…»), пересказывают переписку, обращаются не к тому,
вставляют выдуманные слова или комментируют сами себя. Такие ответы не отправляем — LLMClient переспрашивает
следующую, более сильную модель.

Проверки нарочно осторожные: ложный брак хуже слабой шутки — он оставляет человека без ответа.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Само имя Олега — как NAME в cogs/chat.py.
NAME = re.compile(r"(?<![\w-])(олег|олеж|кастомкин)\w*", re.IGNORECASE)
WORD = re.compile(r"[a-zа-яё]+", re.IGNORECASE)
_NAME_FORMS = ("олег", "олежа", "олежка", "олежек", "oleg", "olezha")

# Модель говорит о себе, о переписке или о задании вместо того, чтобы ответить.
META = re.compile(
    r"судя по (?:переписке|чату|контексту|сообщениям|истории)|в (?:переписке|контексте|истории чата) (?:выше|видно)|"
    r"^(?:пользователь|собеседник) (?:просит|хочет|спрашивает)\b|"
    r"согласно (?:системному )?промпту|вариант(?:ы|ов)? ответа|системн\w+ (?:сообщени|инструкц)|"
    r"как (?:ии|искусственный интеллект|нейросеть)[, ]|я (?:всего лишь )?(?:ии|языковая модель)\b|"
    r"(?:в|из) (?:блок|раздел|секци)\w* [«\"<]|\bмоя реплика\b",
    re.IGNORECASE,
)
# «А ещё Дениска думает…» в ответ на просьбу: модель продолжает свою прошлую мысль, а не отвечает.
CONTINUATION = re.compile(r"^\W*(?:а|и|ну и)\s+ещ[её]\b", re.IGNORECASE)
# Подряд столько согласных в русском слове почти не бывает («взбзд…» — исключение, которое мы переживём).
CONSONANTS = re.compile(r"[бвгджзйклмнпрстфхцчшщ]{6,}", re.IGNORECASE)
# Латинская буква внутри русского слова (или наоборот): «пoмoщь» с латинской «o», «Наутиlus».
# Латиница, а за ней русское окончание («VPN-ом», «ADCшник») — так пишут люди.
MIXED = re.compile(r"[а-яё][a-z]|[a-z][а-яё]+[a-z]", re.IGNORECASE)
# Буквы чужих письменностей посреди русской реплики: «уровень 6 у него приходит раньше, чем у тебя الجنود».
FOREIGN = re.compile(r"[\u0370-\u03ff\u0590-\u06ff\u0900-\u0dff\u0e00-\u0eff\u1100-\u11ff\u3040-\u30ff"
                     r"\u3130-\u318f\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
# С чего часто начинают реплику — это не обращение к человеку, даже если похоже на чей-то ник.
OPENERS = frozenset(
    "ладно слушай смотри короче окей давай блин кстати знаешь вообще честно погоди стоп ага угу эй так хм ой ах "
    "ох боже ура фу ну да нет ого вау привет пока спасибо прости извини поздравляю".split()
)
STOP = frozenset(
    "это этот эта эти того тому тебе тебя меня мне себя себе тоже чтобы когда если только очень просто сейчас "
    "потом будет было были есть даже вообще может можно нужно надо какой какая какие какое просто вот так там "
    "тут здесь всем всех всё все него неё нему ней ними него ещё уже хотя пока либо или чего чем где куда "
    "бери берите возьми давай лучше просто".split()
)


@dataclass
class ReplyContext:
    """Что видела модель: вопрос, его автор и переписка до него (строки «ник: текст»)."""
    question: str = ""
    author: str = ""
    history: list[str] = field(default_factory=list)
    called: bool = True
    help_mode: bool = False


def _distance(a: str, b: str) -> int:
    """Расстояние Дамерау — Левенштейна (с перестановкой соседних букв): «олкг» ↔ «олег» = 1."""
    rows = [list(range(len(b) + 1))]
    for i, ca in enumerate(a, 1):
        row = [i]
        for j, cb in enumerate(b, 1):
            cost = ca != cb
            value = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                value = min(value, rows[-2][j - 2] + 1)
            row.append(value)
        rows.append(row)
    return rows[-1][-1]


def is_name_typo(word: str) -> bool:
    """«Олкг», «Алег», «Олге», «Олеш» — опечатка в имени Олега, а не новое слово."""
    word = word.casefold().replace("ё", "е")
    if NAME.fullmatch(word) or not 3 <= len(word) <= 7 or word[0] not in "оаoa":
        return False
    return any(_distance(word, form) <= 1 for form in _NAME_FORMS)


def name_typos(text: str) -> list[str]:
    return [word for word in WORD.findall(text or "") if is_name_typo(word)]


def strip_call(text: str) -> str:
    """Текст без имени Олега и его опечаток: «Олег Олкг Олег» → «»."""
    text = NAME.sub(" ", text or "")
    return WORD.sub(lambda m: " " if is_name_typo(m.group(0)) else m.group(0), text)


def _stems(text: str) -> set[str]:
    words = (w.casefold().replace("ё", "е") for w in WORD.findall(NAME.sub(" ", text or "")))
    return {w[:5] for w in words if len(w) >= 4 and w not in STOP}


def _shingles(text: str, size: int = 5) -> set[tuple[str, ...]]:
    words = [w.casefold().replace("ё", "е") for w in WORD.findall(text or "")]
    return {tuple(words[i:i + size]) for i in range(len(words) - size + 1)}


def _speaker(line: str) -> tuple[str, str] | None:
    """«Гера ↪ Олег (ты): текст» → («Гера», «текст»). Олег и служебные строки — None."""
    head, sep, text = line.partition(": ")
    if not sep or head.startswith("Олег (ты)") or line.startswith("—"):
        return None
    return head.split(" ↪ ", 1)[0].strip(), text


def _name_tokens(name: str) -> set[str]:
    return {w.casefold() for w in WORD.findall(name or "") if len(w) >= 3}


def _matches(word: str, tokens: set[str]) -> bool:
    """Одно имя в разных падежах: «Гера» ↔ «Гере», «Дениска» ↔ «дениса»."""
    word = word.casefold()
    for token in tokens:
        common = 0
        for a, b in zip(word, token):
            if a != b:
                break
            common += 1
        if word == token or common >= max(3, min(len(word), len(token)) - 2):
            return True
    return False


def _gibberish(reply: str) -> str | None:
    if FOREIGN.search(reply):
        return "буквы чужой письменности"
    for token in re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", reply):
        for part in re.split(r"['’-]", token):
            if MIXED.search(part):
                return f"слово из двух алфавитов «{token}»"
            if CONSONANTS.search(part):
                return f"непроизносимое слово «{token}»"
    return None


def problem(reply: str, context: ReplyContext) -> str | None:
    """Почему реплику нельзя отправлять, или None — годится."""
    text = " ".join((reply or "").split())
    if not text:
        return None
    if META.search(text):
        return "комментирует задание или переписку"
    if reason := _gibberish(text):
        return reason
    typos = {t.casefold() for t in name_typos(context.question)}
    if typos and any(w.casefold() in typos for w in WORD.findall(text)):
        return "толкует опечатку в имени как вопрос"
    if context.called and CONTINUATION.search(text):
        return "продолжает свою прошлую мысль вместо ответа"

    others = [found for line in context.history if (found := _speaker(line))]
    # Пересказ переписки: дословные куски из двух и больше чужих сообщений.
    reply_shingles = _shingles(text)
    copied = sum(1 for _, line in others if line != context.question and reply_shingles & _shingles(line))
    if copied >= 2:
        return "пересказывает переписку"

    if context.called:
        vocative = re.match(r"@?([^\W\d_]{2,32})\s*[,!—:]", text)
        author = _name_tokens(context.author)
        asked = {w.casefold() for w in WORD.findall(context.question or "")}
        if (vocative and vocative.group(1).casefold() not in OPENERS
                and not _matches(vocative.group(1), author) and not _matches(vocative.group(1), asked)):
            if any(_matches(vocative.group(1), _name_tokens(name)) for name, _ in others if name != context.author):
                return f"обращается не к тому: «{vocative.group(1)}»"

    if context.help_mode:
        asked_stems = _stems(context.question)
        reply_stems = _stems(text)
        if len(asked_stems) >= 2 and not reply_stems & asked_stems:
            for name, line in others[-8:]:
                # Согласиться с чужим советом из чата можно; невпопад — когда ответ почти весь из чужой реплики.
                if line != context.question and len(reply_stems & (_stems(line) - asked_stems)) >= 4:
                    return f"отвечает на другое сообщение ({name})"
    return None
