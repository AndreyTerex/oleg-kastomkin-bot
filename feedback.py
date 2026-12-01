"""Петля обратной связи: Олежка запоминает, какие её реплики и мемы зашли компании, и подстраивается.

Сигналы:
- реакции на сообщение Олега: 😂 🤣 💀 👍 🔥 — плюс, 👎 🤡 😐 🙄 — минус;
- ответ на её сообщение со смехом («ахаха», «пхах», «лол», «ору») — плюс,
  с недоумением («???», «что он пишет», «втф», «какая в нём модель») — минус. Недоумение важнее смеха:
  «что он пишет ахахах» — это смех над бредом.
  Ответом считается и сообщение без «ответить» сразу после реплики Олега (см. cogs/feedback.py).

Хранится в chat.store (oleg.json) по серверу, компактно:
- sent — последние реплики Олега с тем, чем они были сделаны (настроение, приём, формат мема, тема) и счётом;
- stats — «ключ → [плюсы, минусы, когда обновлено]», ключи вида «tactic:провокатор», «format:quote»,
  «topic:кастомки». Счёт затухает вдвое за HALF_LIFE, так что старые вкусы компании забываются.

Как влияет:
- веса выбора приёма и настроения в cogs/chat.py и формат мема в cogs/memes.py сдвигаются в пределах
  [MIN_FACTOR, MAX_FACTOR]; с вероятностью EXPLORE отзывы не учитываются вовсе — чтобы не залипнуть;
- в промпт попадает пара своих реплик, которые зашли, и пара тех, на которые ответили «???».
"""
from __future__ import annotations

import random
import re
import time
from datetime import datetime

POSITIVE_EMOJI = frozenset({"😂", "🤣", "💀", "👍", "🔥", "😆", "😹"})
NEGATIVE_EMOJI = frozenset({"👎", "🤡", "😐", "🙄", "😑"})

LAUGH = re.compile(
    r"(?<!\w)(?:[ах]*х[ах]*а[ах]*х[ах]*|пх[ах]+|ору+|орнул\w*|ржу\w*|ржака|кек|xd|хд|lol|lmao)(?!\w)|"
    # «лол» — ещё и сама игра: «го в лол» не смех.
    r"(?<!в )(?<!на )(?<!про )(?<!\w)лол(?!\w)|😂|🤣|💀",
    re.IGNORECASE,
)
CONFUSED = re.compile(
    r"\?{2,}|что (?:он|она|олег|олежа|ты) (?:пишет|несёт|несет|пишешь|несёшь|несешь)|"
    r"(?<!\w)(?:втф|wtf|кринж\w*)(?!\w)|какая в (?:нём|нем|ней|тебе) модель|что за бред|бред какой|не смешно",
    re.IGNORECASE,
)

HALF_LIFE = 7 * 24 * 3600
KEEP_SENT = 7 * 24 * 3600
SENT_LIMIT = 150
TEXT_LIMIT = 160
# Сила сдвига: при счёте ±1 (только плюсы или только минусы) вес умножается на 1 ± STRENGTH.
STRENGTH = 0.7
# Пока голосов мало, сдвиг осторожный: столько «нейтральных голосов» разбавляет счёт.
PRIOR = 3.0
MIN_FACTOR = 0.4
MAX_FACTOR = 1.8
EXPLORE = 0.15
EXAMPLES = 2
# Тема «что зашло» в /oleg-status показывается, когда голосов (с затуханием) набралось хотя бы столько.
MIN_VOTES = 1.5

_LOBBY = re.compile(r"кастом|\bсбор|катк|драфт|капитан|запис|\baram\b|\bарам\b|флекс|flex", re.IGNORECASE)
_STATS = re.compile(r"винрейт|стат|лидерборд|лидер|\belo\b|\bэло\b|потн|заечк|mvp|мвп", re.IGNORECASE)
_GAME = re.compile(
    r"фид|тильт|тилт|мейн|ганк|сапп?орт|адк|\bлес|\bмид|\bтоп|\bбан|\bпик|ранг|рейтинг|\bгг\b|чемп|лига|лол\b",
    re.IGNORECASE,
)

KIND_TITLES = {"tactic": "приём", "mood": "настроение", "format": "формат мема", "topic": "тема"}


def signal_of_emoji(emoji: str) -> int:
    """+1, -1 или 0. Скин-тон и вариационный селектор не мешают: 👍🏻 — тоже плюс."""
    base = re.sub(r"[\U0001F3FB-\U0001F3FF️]", "", emoji or "")
    if base in POSITIVE_EMOJI:
        return 1
    if base in NEGATIVE_EMOJI:
        return -1
    return 0


def signal_of_text(text: str) -> int:
    """Смех — плюс, недоумение — минус (оно важнее: «что он пишет ахахах» — смех над бредом)."""
    text = text or ""
    if CONFUSED.search(text):
        return -1
    if LAUGH.search(text):
        return 1
    return 0


def topic_of(text: str) -> str:
    """Грубая тема реплики или мема — достаточно, чтобы понять, про что компании смешнее."""
    text = text or ""
    if _STATS.search(text):
        return "статистика"
    if _LOBBY.search(text):
        return "кастомки"
    if _GAME.search(text):
        return "игра"
    return "жизнь"


# --- хранение ------------------------------------------------------------------


def _guild(store, guild_id) -> dict:
    root = store.data.setdefault("feedback", {})
    return root.setdefault(str(guild_id), {"sent": {}, "stats": {}})


def _read(store, guild_id) -> dict | None:
    """Отзывы сервера только для чтения; нет хранилища (заглушка в тестах) — None."""
    data = getattr(store, "data", None)
    return data.get("feedback", {}).get(str(guild_id)) if isinstance(data, dict) else None


def _decayed(entry, now: float) -> tuple[float, float]:
    plus, minus, at = entry
    factor = 0.5 ** (max(0.0, now - at) / HALF_LIFE)
    return plus * factor, minus * factor


def remember(store, guild_id, message, *, kind: str, text: str, channel_id=None, now: float | None = None,
             **labels: str) -> bool:
    """Запомнить отправленную реплику Олега (kind: chat / meme), чтобы потом засчитать ей реакции.

    labels — чем сделана реплика: mood=…, tactic=…, format=…, topic=… (пустые не храним).
    """
    message_id = getattr(message, "id", None)
    if not isinstance(message_id, int) or guild_id is None or not isinstance(getattr(store, "data", None), dict):
        return False
    if now is None:
        created = getattr(message, "created_at", None)
        now = created.timestamp() if isinstance(created, datetime) else time.time()
    if channel_id is None:
        channel_id = getattr(getattr(message, "channel", None), "id", None)
    data = _guild(store, guild_id)
    sent = data["sent"]
    sent[str(message_id)] = {
        "kind": kind,
        "at": now,
        "channel": channel_id,
        "text": " ".join((text or "").split())[:TEXT_LIMIT],
        "labels": {key: value for key, value in labels.items() if value},
        "score": 0,
        "voters": [],
    }
    _prune(sent, now)
    return True


def _prune(sent: dict, now: float) -> None:
    for key in [key for key, entry in sent.items() if now - entry.get("at", 0) > KEEP_SENT]:
        del sent[key]
    if len(sent) > SENT_LIMIT:
        # Сначала уходят старые реплики без отзывов — с отзывами нужны для примеров в промпте.
        order = sorted(sent, key=lambda key: (sent[key].get("score", 0) != 0, sent[key].get("at", 0)))
        for key in order[: len(sent) - SENT_LIMIT]:
            del sent[key]


def tracked(store, guild_id, message_id) -> dict | None:
    data = _read(store, guild_id)
    return data["sent"].get(str(message_id)) if data else None


def latest_in_channel(store, guild_id, channel_id) -> tuple[int, dict] | None:
    """Последняя запомненная реплика Олега в канале: (id, запись)."""
    data = _read(store, guild_id)
    if not data:
        return None
    best = None
    for key, entry in data["sent"].items():
        if entry.get("channel") == channel_id and (best is None or entry["at"] > best[1]["at"]):
            best = (int(key), entry)
    return best


def record(store, guild_id, message_id, user_id, signal: int, *, now: float | None = None) -> bool:
    """Засчитать сигнал. Один человек — один голос за реплику. True — что-то изменилось (надо сохранить)."""
    if signal == 0:
        return False
    entry = tracked(store, guild_id, message_id)
    if entry is None or user_id in entry["voters"]:
        return False
    now = time.time() if now is None else now
    entry["voters"].append(user_id)
    entry["score"] += signal
    stats = _guild(store, guild_id)["stats"]
    for kind, value in entry.get("labels", {}).items():
        key = f"{kind}:{value}"
        plus, minus = _decayed(stats.get(key, [0.0, 0.0, now]), now)
        if signal > 0:
            plus += 1
        else:
            minus += 1
        stats[key] = [round(plus, 3), round(minus, 3), now]
    return True


# --- влияние -------------------------------------------------------------------


def _score(entry, now: float) -> tuple[float, float]:
    """(счёт от -1 до 1 с осторожностью на малых числах, сколько всего голосов)."""
    plus, minus = _decayed(entry, now)
    return (plus - minus) / (plus + minus + PRIOR), plus + minus


def factors(store, guild_id, kind: str, *, now: float | None = None, explore: float | None = None) -> dict[str, float]:
    """Множители весов для выбора (kind: tactic / mood / format). Пусто — выбирать как обычно.

    С вероятностью EXPLORE возвращает пусто нарочно: так непопулярное иногда выпадает и может реабилитироваться.
    """
    if random.random() < (EXPLORE if explore is None else explore):
        return {}
    data = _read(store, guild_id)
    if not data:
        return {}
    now = time.time() if now is None else now
    result = {}
    prefix = f"{kind}:"
    for key, entry in data["stats"].items():
        if key.startswith(prefix):
            score, _ = _score(entry, now)
            result[key[len(prefix):]] = min(MAX_FACTOR, max(MIN_FACTOR, 1 + STRENGTH * score))
    return result


def examples(store, guild_id, *, now: float | None = None, kind: str = "chat", limit: int = EXAMPLES):
    """(зашедшие, незашедшие) тексты своих реплик — свежие и с самым заметным счётом первыми."""
    data = _read(store, guild_id)
    if not data:
        return [], []
    now = time.time() if now is None else now
    entries = [e for e in data["sent"].values() if e.get("kind") == kind and e.get("text")]

    def weight(entry):
        return abs(entry["score"]) * 0.5 ** (max(0.0, now - entry["at"]) / HALF_LIFE)

    good = sorted((e for e in entries if e["score"] > 0), key=weight, reverse=True)
    bad = sorted((e for e in entries if e["score"] < 0), key=weight, reverse=True)
    return [e["text"] for e in good[:limit]], [e["text"] for e in bad[:limit]]


def _quote(text: str) -> str:
    # Секции промпта закрываются «</…>» — свою же реплику в них не пускаем.
    return "«" + text.replace("</", "‹/").replace("«", "“").replace("»", "”") + "»"


def prompt_hint(store, guild_id, *, now: float | None = None) -> str:
    """Строка для <task>: что недавно зашло этой компании и чего избегать. Пусто — отзывов ещё нет."""
    good, bad = examples(store, guild_id, now=now)
    parts = []
    if good:
        parts.append("Этой компании недавно зашли твои реплики: " + ", ".join(map(_quote, good)) +
                     ". Не повторяй их и не пересказывай — просто держи такой же уровень и тип юмора.")
    if bad:
        parts.append("А на эти отвечали «???» и «что он пишет»: " + ", ".join(map(_quote, bad)) +
                     ". Так не надо: без бессвязных метафор и натужной игры слов.")
    return " ".join(parts)


def meme_hint(store, guild_id, formats, *, now: float | None = None, rng: random.Random | None = None) -> str:
    """Подсказка для мема: формат, выбранный с учётом отзывов, и что из мемов зашло. Пусто — отзывов нет."""
    rng = rng or random
    weights = factors(store, guild_id, "format", now=now)
    parts = []
    if weights:
        chosen = rng.choices(list(formats), weights=[weights.get(f, 1.0) for f in formats], k=1)[0]
        parts.append(f"Формат на этот раз лучше {chosen}, если шутка в него ложится; если нет — выбери другой.")
    good, bad = examples(store, guild_id, now=now, kind="meme", limit=1)
    if good:
        parts.append(f"Недавно компании зашёл мем {_quote(good[0])} — держи этот уровень, но придумай другое.")
    if bad:
        parts.append(f"Мем {_quote(bad[0])} не зашёл — не повторяй такой ход.")
    return " ".join(parts)


def summary(store, guild_id, *, now: float | None = None) -> str:
    """Строка для /oleg-status: сколько плюсов и минусов и что заходит лучше и хуже."""
    data = _read(store, guild_id)
    now = time.time() if now is None else now
    if not data or not any(entry.get("voters") for entry in data["sent"].values()):
        return "Отзывов пока нет — ставьте 😂 или 👎 на реплики и мемы Олега."
    week = [e for e in data["sent"].values() if now - e["at"] <= KEEP_SENT]
    plus = sum(1 for e in week if e["score"] > 0)
    minus = sum(1 for e in week if e["score"] < 0)
    lines = [f"За неделю зашло реплик и мемов: {plus}, не зашло: {minus}."]
    scored = []
    for key, entry in data["stats"].items():
        score, votes = _score(entry, now)
        if votes >= MIN_VOTES:
            kind, _, name = key.partition(":")
            scored.append((score, f"{KIND_TITLES.get(kind, kind)} «{name}»"))
    scored.sort(reverse=True)
    best = [name for score, name in scored if score > 0][:3]
    worst = [name for score, name in reversed(scored) if score < 0][:2]
    if best:
        lines.append("Заходит: " + ", ".join(best) + ".")
    if worst:
        lines.append("Не заходит: " + ", ".join(worst) + ".")
    return " ".join(lines)
