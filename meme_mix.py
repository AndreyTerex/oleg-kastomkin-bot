"""Из чего Олежка делает мем: настоящие факты про людей из чата и очередь без повторов.

Разнообразие решает код, а не модель: героя, тип зацепки и формат выбираем сами по истории последних мемов
сервера (что давно не было — то и берём), а нейросети отдаём уже готовые «про кого», «про что» и «как».
Факты только настоящие: реплики из свежего чата, цифры кастомок, запись на сбор, потные и заечки, память Олежки.
"""
from __future__ import annotations

import hashlib
import random
import re
import time
from dataclasses import dataclass, field

HISTORY_SIZE = 12

# Тип зацепки → форматы, в которых она смешнее всего (порядок не важен — решает очередь).
KIND_FORMATS: dict[str, tuple[str, ...]] = {
    "chat": ("quote", "chat", "dialog", "macro"),
    "stats": ("statcard", "demotivator", "versus", "news"),
    "series": ("news", "statcard", "demotivator", "drake"),
    "sweat": ("statcard", "drake", "demotivator", "macro", "versus"),
    "lobby": ("news", "dialog", "versus", "drake"),
    "memory": ("macro", "dialog", "drake", "demotivator", "versus", "news"),
    "quiz": ("demotivator", "news", "macro"),
    "order": ("demotivator", "macro", "versus", "dialog", "news", "drake"),
}

_ASKS_OLEG = re.compile(r"(?<!\w)(?:олег|олеж|мем)", re.IGNORECASE)
_LETTER_WORD = re.compile(r"[^\W\d_]{2,}")


@dataclass(frozen=True)
class Fact:
    kind: str
    hero_id: int
    hero: str
    text: str
    quotes: tuple[str, ...] = ()
    window: tuple[tuple[str, str], ...] = ()
    rows: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> str:
        digest = hashlib.blake2s(f"{self.kind}|{self.hero_id}|{self.text.casefold()}".encode(), digest_size=6)
        return digest.hexdigest()

    def formats(self) -> tuple[str, ...]:
        allowed = []
        for fmt in KIND_FORMATS.get(self.kind, KIND_FORMATS["order"]):
            if (fmt == "quote" and not self.quotes) or (fmt == "chat" and len(self.window) < 2) or (
                    fmt == "statcard" and not self.rows):
                continue
            allowed.append(fmt)
        return tuple(allowed) or ("demotivator",)


@dataclass
class Person:
    """Всё, что известно о человеке из чата. Заполняет ког, здесь — только чистая логика."""
    id: int
    name: str
    said: list[str] = field(default_factory=list)
    record: object | None = None
    results: list[bool] = field(default_factory=list)  # катки по порядку: True — победа
    today: tuple[int, int] = (0, 0)  # (побед, каток) за последние сутки
    nemesis: str = ""
    sweat: str = ""
    chill: bool = False
    lobby: str = ""
    memory: list[str] = field(default_factory=list)


def quotable(text: str) -> bool:
    """Реплика годится в цитату: живые слова, не просьба к Олежке, не ссылка и не «[картинка]»."""
    text = text.strip()
    if not text or text.startswith("[") or "http" in text or _ASKS_OLEG.search(text):
        return False
    return len(_LETTER_WORD.findall(text)) >= 2 and 8 <= len(text) <= 160


def _streak(results: list[bool]) -> int:
    """>0 — побед подряд сейчас, <0 — поражений подряд."""
    if not results:
        return 0
    last, count = results[-1], 0
    for won in reversed(results):
        if won != last:
            break
        count += 1
    return count if last else -count


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _series(streak: int) -> str:
    noun = (_plural(streak, "победа", "победы", "побед") if streak > 0
            else _plural(streak, "поражение", "поражения", "поражений"))
    return f"{abs(streak)} {noun} подряд"


def stat_rows(person: Person) -> tuple[tuple[str, str], ...]:
    record = person.record
    if record is None or not getattr(record, "games", 0):
        return ()
    rows = [("Каток", str(record.games)), ("Винрейт", f"{record.winrate:.0%}"),
            ("Победы / поражения", f"{record.wins} / {record.losses}"), ("Elo", f"{record.elo:.0f}")]
    streak = _streak(person.results)
    if abs(streak) >= 2:
        rows.append(("Серия", _series(streak)))
    if person.results:
        rows.append(("Последние катки", " ".join("W" if won else "L" for won in person.results[-5:])))
    if getattr(record, "mvp", 0):
        rows.append(("MVP", f"×{record.mvp}"))
    if person.nemesis:
        rows.append(("Неудобный соперник", person.nemesis))
    return tuple(rows[:6])


def build_facts(people: list[Person], chat: list[tuple[str, str]], *, order: str = "",
                order_hero: int | None = None, order_kind: str = "order",
                heroes: list[Person] | None = None) -> list[Fact]:
    """Все настоящие зацепки про людей. chat — свежая переписка [(ник, текст)], сверху старое."""
    facts: list[Fact] = []
    for person in people:
        name = person.name
        said = [line for line in person.said if quotable(line)]
        if said:
            quotes = tuple(dict.fromkeys(said[-6:]))
            said_text = " / ".join(f"«{quote}»" for quote in quotes)
            facts.append(Fact("chat", person.id, name, f"{name} в чате: {said_text}", quotes=quotes,
                              window=_window(chat, name)))
        rows = stat_rows(person)
        record = person.record
        if record is not None and getattr(record, "games", 0) >= 3:
            rival = f"; неудобный соперник — {person.nemesis} (в скобках счёт их очных встреч)" if person.nemesis else ""
            facts.append(Fact("stats", person.id, name, f"{name} в кастомках: {record.describe()}{rival}", rows=rows))
        streak = _streak(person.results)
        wins, played = person.today
        if abs(streak) >= 3 or played >= 3:
            parts = []
            if abs(streak) >= 3:
                parts.append(_series(streak) + " в кастомках")
            if played >= 3:
                parts.append(f"за последние сутки {wins} {_plural(wins, 'победа', 'победы', 'побед')} из {played} каток")
            facts.append(Fact("series", person.id, name, f"{name}: " + ", ".join(parts), rows=rows))
        if person.sweat:
            facts.append(Fact("sweat", person.id, name,
                              f"{name} — потный по меркам сервера («{person.sweat}», винрейт {record.winrate:.0%} "
                              "в кастомках, где играют ради кайфа и LP не дают)", rows=rows))
        elif person.chill and record is not None:
            facts.append(Fact("sweat", person.id, name,
                              f"{name} играет по кайфу: винрейт {record.winrate:.0%} в кастомках, и ему норм", rows=rows))
        if person.lobby:
            facts.append(Fact("lobby", person.id, name, f"{name} {person.lobby}"))
        for item in person.memory[-3:]:
            facts.append(Fact("memory", person.id, name, f"Олежка помнит про {name}: {item}"))
    if order:
        heroes = people if heroes is None else heroes
        hero = next((p for p in heroes if p.id == order_hero), heroes[0] if heroes else None)
        if hero is not None:
            facts.append(Fact(order_kind, hero.id, hero.name, order))
    return facts


def _window(chat: list[tuple[str, str]], hero: str, size: int = 4) -> tuple[tuple[str, str], ...]:
    """Кусок переписки вокруг последней «цитатной» реплики героя — для «скриншота»."""
    lines = [(who, text) for who, text in chat if not text.startswith("[") and not _ASKS_OLEG.search(text)]
    index = next((i for i in range(len(lines) - 1, -1, -1) if lines[i][0] == hero and quotable(lines[i][1])), None)
    if index is None:
        return ()
    start = max(0, index - 2)
    window = lines[start:start + size]
    return tuple(window) if len(window) >= 2 else ()


# --- очередь ------------------------------------------------------------------------

def _age(value, used: list) -> int:
    """Сколько мемов назад это было (0 — в прошлом); не было — очень давно."""
    for back, item in enumerate(reversed(used)):
        if item == value:
            return back
    return 10 ** 6


def _freshest(options, used: list, rng):
    options = list(options)
    oldest = max(_age(option, used) for option in options)
    return rng.choice([option for option in options if _age(option, used) == oldest])


def choose(facts: list[Fact], history: list[dict], *, hero_id: int | None = None,
           kind: str | None = None, rng=random) -> tuple[Fact, str]:
    """Герой, зацепка и формат, которых давно не было. hero_id / kind — заказ, их не меняем."""
    pool = [f for f in facts if hero_id is None or f.hero_id == hero_id] or list(facts)
    if kind is not None:
        pool = [f for f in pool if f.kind == kind] or pool
    hero = _freshest(sorted({f.hero_id for f in pool}), [h.get("hero") for h in history], rng)
    pool = [f for f in pool if f.hero_id == hero]
    last = history[-1] if history else {}
    used_keys = {h.get("key") for h in history}
    kinds = _without(sorted({f.kind for f in pool}), {last.get("kind")})
    # Сначала зацепки, про которые мемов ещё не было, — иначе тот же факт вернётся через пару мемов.
    kinds = _without(kinds, {k for k in kinds if all(f.key in used_keys for f in pool if f.kind == k)})
    chosen_kind = _freshest(kinds, [h.get("kind") for h in history], rng)
    pool = [f for f in pool if f.kind == chosen_kind]
    fact = rng.choice([f for f in pool if f.key not in used_keys] or pool)
    formats = _without(fact.formats(), {last.get("format")})
    formats = _without(formats, {h.get("format") for h in history if h.get("key") == fact.key})
    fmt = _freshest(formats, [h.get("format") for h in history], rng)
    return fact, fmt


def _without(options, unwanted) -> list:
    """Варианты без нежелательных — если после этого хоть что-то остаётся."""
    kept = [option for option in options if option not in unwanted]
    return kept or list(options)


def remember(history: list[dict], fact: Fact, fmt: str, caption: str) -> list[dict]:
    history.append({"hero": fact.hero_id, "kind": fact.kind, "format": fmt, "key": fact.key,
                    "top": caption[:120], "at": int(time.time())})
    del history[:-HISTORY_SIZE]
    return history


# --- выбор лучшего варианта ----------------------------------------------------------

CLICHES = ("киберспорт", "элитн", "истинный фанат", "заказной контент", "легенда", "когда ты", "мем про")


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w{4,}", text.casefold().replace("ё", "е")))


def score(plan, fact: Fact, recent: list[str]) -> float:
    """Эвристика «смешнее»: опирается на факт, коротко, без штампов и без повторов прошлых подписей."""
    parts = [plan.top, plan.bottom, *(text for _who, text in plan.lines)]
    text = " ".join(part for part in parts if part)
    words = _words(text)
    value = 0.0
    numbers = set(re.findall(r"\d+", fact.text))
    if numbers & set(re.findall(r"\d+", text)):
        value += 1.5
    fact_words = _words(fact.text) - _words(fact.hero)
    value += min(2, len(words & fact_words)) * 0.75
    value -= max(0, len(text) - 110) / 40
    if plan.top and plan.bottom:
        top, bottom = _words(plan.top), _words(plan.bottom)
        if top and bottom and len(top & bottom) >= 0.6 * min(len(top), len(bottom)):
            value -= 1
    lowered = text.casefold()
    value -= 1.5 * sum(cliche in lowered for cliche in CLICHES)
    for old in recent:
        old_words = _words(old)
        if old_words and words and len(words & old_words) / len(words | old_words) >= 0.4:
            value -= 2
    return value


def pick_best(plans: list, best: int | None, fact: Fact, recent: list[str]):
    """Лучший из вариантов: оценка эвристики плюс голос модели за свой любимый."""
    if not plans:
        return None
    scored = [score(plan, fact, recent) + (1.0 if index == best else 0.0) for index, plan in enumerate(plans)]
    return plans[max(range(len(plans)), key=lambda index: scored[index])]
