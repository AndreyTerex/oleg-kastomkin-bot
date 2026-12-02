"""Локальная викторина, выбор вопросов без повторов и проверка ответов."""
from __future__ import annotations

import random
import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

import quiz_bank

TOPICS = {"science": "Наука", "games": "Игры", "culture": "Культура",
          "geography": "География", "lol": "League of Legends"}


@dataclass(frozen=True)
class Question:
    topic: str
    text: str
    answer: str
    hint: str
    explanation: str
    source: tuple[str, str]
    aliases: tuple[str, ...] = ()
    traps: tuple[tuple[tuple[str, ...], str], ...] = ()

    @property
    def history_key(self) -> str:
        # Старые записи quiz.json используют эту же форму ключа.
        return f"{self.topic}:{normalize(self.answer)}"

    def accepts(self, guess: str) -> bool:
        return is_correct(guess, self.answer, self.aliases)

    def wrong_reaction(self, guess: str) -> str | None:
        for answers, reaction in self.traps:
            if is_correct(guess, answers[0], answers[1:]):
                return reaction
        return None

    @classmethod
    def from_record(cls, card: dict) -> Question:
        return cls(card["topic"], card["text"], card["answer"], card["hint"], card["explanation"],
                   tuple(card["source"]), tuple(card["aliases"]),
                   tuple((tuple(guesses), reaction) for guesses, reaction in card["traps"]))


def normalize(text: str) -> str:
    """Исторический ключ без разделителей."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return re.sub(r"[^0-9a-zа-я]", "", folded)


TYPO_WORD_MIN = 6
# В «гамма-излучение» дефис может быть разделителем слов, в «a-b» он значим.
WORD_HYPHEN = re.compile(r"(?<=[^\W\d_]{2})-(?=[^\W\d_]{2})")
TYPOGRAPHY = str.maketrans({"’": "'", "‐": "-", "‑": "-"})
# These unit symbols use case-sensitive prefixes, e.g. MW and mW.
UNIT_SYMBOL = (r"(?i:(?:[кмнгтпµμkmgtnpu]|мк)?"
               r"(?:Вт|Гц|Па|Дж|Ом|Б|бит|г|м|с|л|В|А|W|Hz|Pa|J|Ω|B|bit|g|m|s|L|V|A))")
_MEASURE_SYMBOL = re.compile(rf"[+−-]?\d+(?:[.,/]\d+)?\s*({UNIT_SYMBOL})")


def _unit_symbol(text: str) -> str | None:
    match = _MEASURE_SYMBOL.fullmatch(_surface_text(text))
    return match[1] if match else None


def _surface_text(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text)
    folded = folded.translate(TYPOGRAPHY).strip().rstrip(".!?…").strip()
    if folded.startswith("«") and folded.endswith("»") or folded.startswith('"') and folded.endswith('"'):
        folded = folded[1:-1]
    return " ".join(WORD_HYPHEN.sub(" ", folded).replace("−", "-").split())


def _answer_text(text: str) -> str:
    return _surface_text(text).casefold().replace("ё", "е")


def _clear_typo(typed: str, word: str) -> bool:
    if len(word) < TYPO_WORD_MIN or not word.isalpha() or not typed.isalpha() or re.fullmatch("[ivxlcdm]+", word):
        return False
    # Первая разница после общего префикса, включая дубль самой последней буквы.
    i = next((i for i, (a, b) in enumerate(zip(typed, word)) if a != b), min(len(typed), len(word)))
    if len(typed) == len(word) + 1:
        return i > 0 and typed[i] == typed[i - 1] and typed[i + 1:] == word[i:]
    return (len(typed) == len(word) and i + 1 < len(word)
            and typed[i:i + 2] == word[i:i + 2][::-1] and typed[i + 2:] == word[i + 2:])


def is_correct(guess: str, answer: str, aliases: tuple[str, ...] = ()) -> bool:
    """Сверяет весь ответ. Допускает одну явную опечатку в одном длинном слове."""
    if len(guess) > 240:
        return False
    attempt = _answer_text(guess).split()
    if not attempt:
        return False
    attempt_unit = _unit_symbol(guess)
    for option in (answer, *aliases):
        if attempt_unit != _unit_symbol(option):
            continue
        target = _answer_text(option).split()
        if attempt == target or (attempt_unit and "".join(attempt) == "".join(target)):
            return True
        if len(attempt) == len(target):
            differences = [(a, b) for a, b in zip(attempt, target) if a != b]
            if len(differences) == 1 and _clear_typo(*differences[0]):
                return True
    return False


def least_recent(keys: Collection[str], history: Sequence[str]) -> str:
    """Случайный ещё не сыгранный вариант, а после полного круга — самый давний."""
    positions = {key: i for i, key in enumerate(history)}
    oldest = min(positions.get(key, -1) for key in keys)
    return random.choice([key for key in keys if positions.get(key, -1) == oldest])


LOCAL_QUESTIONS = {
    topic: tuple(Question(topic, text, answer, hint, explanation, source, tuple(aliases))
                 for text, answer, hint, explanation, source, *aliases in cards)
    for topic, cards in quiz_bank.CARDS.items()
}


def local_question(recent: Sequence[str] = (), *, topic: str = "mixed",
                   extra: Iterable[Question] = ()) -> Question | None:
    used = set(recent)
    remaining = {key: [q for q in cards if q.history_key not in used]
                 for key, cards in LOCAL_QUESTIONS.items()}
    for q in extra:
        if q.history_key not in used:
            remaining[q.topic].append(q)
    if topic == "mixed":
        topics = [key for key, cards in remaining.items() if cards]
        if not topics:
            return None
        topic = least_recent(topics, [key.partition(":")[0] for key in recent])
    return random.choice(remaining[topic]) if remaining[topic] else None
