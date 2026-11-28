"""Действия, которые нейросеть может попросить выполнить, когда код сам не понял просьбу.

Модель только предлагает: {"type": "lobby", "who": ["анория"], "to": "sub"}. Выполняет код, и права
проверяет тоже он — по тем же правилам, что кнопки и команды. Поэтому уговорить модель «переведи всех
в запас» бесполезно: без прав организатора код подвинет только самого просящего.

Разрешено немногое и безопасное: состав ближайшего сбора и роли линий.
"""
from __future__ import annotations

from dataclasses import dataclass

import discord

import lobby_requests

LOBBY = "lobby"
LANE = "lane"

LOBBY_TARGETS = {"in": lobby_requests.STATUS_IN, "sub": lobby_requests.STATUS_SUB, "remove": lobby_requests.REMOVE}
LANE_OPS = {"give", "take"}
LANE_KEYS = {"top", "jungle", "mid", "adc", "support"}
# Модель пишет «автор», «я», «меня» — это тот, кто обратился к Олегу.
SELF_WORDS = {"автор", "я", "меня", "мне", "себя", "author", "me", "self"}
MAX_TARGETS = 10


@dataclass(frozen=True)
class Action:
    type: str
    who: tuple[str, ...]
    to: str = ""  # для lobby: in / sub / remove
    op: str = ""  # для lane: give / take
    lanes: tuple[str, ...] = ()


def parse(data: dict | None) -> Action | None:
    """Проверенное действие из JSON-ответа модели или None, если его нет или оно кривое."""
    if not isinstance(data, dict):
        return None
    raw = data.get("action")
    if not isinstance(raw, dict):
        return None
    who = raw.get("who")
    if isinstance(who, str):
        who = [who]
    if not isinstance(who, list) or not 1 <= len(who) <= MAX_TARGETS:
        return None
    if any(not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 for name in who):
        return None
    names = tuple(name.strip() for name in who)

    kind = raw.get("type")
    if kind == LOBBY:
        to = raw.get("to")
        return Action(LOBBY, names, to=to) if isinstance(to, str) and to in LOBBY_TARGETS else None
    if kind == LANE:
        op = raw.get("op")
        lanes = raw.get("lanes")
        if isinstance(lanes, str):
            lanes = [lanes]
        if not isinstance(op, str) or op not in LANE_OPS or not isinstance(lanes, list):
            return None
        keys = tuple(dict.fromkeys(lane for lane in lanes if isinstance(lane, str) and lane in LANE_KEYS))
        return Action(LANE, names, op=op, lanes=keys) if keys else None
    return None


def resolve(
    names: tuple[str, ...],
    author: discord.Member,
    mentions: list[discord.Member],
    candidates: list[discord.Member],
) -> list[discord.Member]:
    """Разрешает все имена однозначно. При сомнении просим уточнить весь запрос."""
    found = []
    pool = mentions or candidates
    for name in names:
        key = name.casefold().strip(" @")
        if key in SELF_WORDS:
            member = author
        else:
            tagged = [m for m in mentions if name in (f"<@{m.id}>", f"<@!{m.id}>")]
            options = tagged or lobby_requests.matching_members(name, pool)
            if len(options) != 1:
                return []
            member = options[0]
        if member not in found:
            found.append(member)
    if mentions and {m.id for m in found} != {m.id for m in mentions}:
        return []
    return found
