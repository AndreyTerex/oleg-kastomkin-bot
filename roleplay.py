"""Временная роль Олежки по просьбе из чата: «Олег, отвечай как пират», «говори как Йода на 10 минут».

Роль действует в одном канале и сама сбрасывается через срок (по умолчанию ROLE_MINUTES, не дольше
MAX_MINUTES). «Олег, будь собой» сбрасывает её сразу. Правила сервера роль не отменяет: это только манера речи.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

ROLE_MINUTES = 30
MAX_MINUTES = 180
MAX_ROLE_CHARS = 160

_ADDRESS = r"^\s*(?:(?:олег\w*|олеж\w*|кастомкин|пожалуйста|плиз|пж|слушай|давай|а)\b[\s,!:—-]*)*"
# «отвечай как пират», «говори в стиле Шекспира», «пиши голосом диктора».
_STYLE = re.compile(
    _ADDRESS + r"(?:теперь\s+|сейчас\s+|давай\s+)?"
    r"(?:отвечай|отвечать|говори|пиши|разговаривай|общайся|болтай|шути|веди\s+себя|выражайся|ответь)\s+"
    r"(?P<how>как|словно|будто|точно\s+как|в\s+стиле|в\s+роли|в\s+образе|голосом|от\s+лица|по-)\s*(?P<role>.+)",
    re.IGNORECASE | re.DOTALL,
)
# «будь пиратом», «притворись Йодой», «ты теперь злой тренер», «сыграй роль бабушки».
_BECOME = re.compile(
    _ADDRESS + r"(?:теперь\s+|сейчас\s+|давай\s+)?"
    r"(?P<verb>будь|стань|побудь|притворись|прикинься|изобрази|сыграй(?:\s+роль)?|играй\s+роль|"
    r"представь,?\s+что\s+ты|ты\s+теперь)\s+(?P<role>.+)",
    re.IGNORECASE | re.DOTALL,
)
# «будь добра», «будь тише», «будь собой» — это не роль.
_NOT_A_ROLE = re.compile(
    r"^(?:добр|любезн|друг|собой|сама\s+собой|самой\s+собой|тих|тише|осторожн|здоров|готов|человеком|"
    r"на\s+связи|в\s+курсе|рядом|онлайн|потише|скромнее|в\s+чате|со\s+мной|моей|моим)", re.IGNORECASE,
)
RESET = re.compile(
    r"(?:будь|стань|снова\s+будь|вернись|верни\s+себя)\s+(?:(?:снова|обратно|опять)\s+)?"
    r"(?:собой|сама\s+собой|самой\s+собой|олеж\w*|олег\w*|нормальн\w*|прежн\w*)"
    r"|сбрось\s+роль|выйди\s+из\s+(?:роли|образа)|хватит\s+(?:играть|притворяться|изображать|кривляться)"
    r"|забудь\s+(?:роль|образ)|стоп\s+роль|без\s+роли|отмени\s+роль|сними\s+роль",
    re.IGNORECASE,
)
_DURATION = re.compile(
    r"\s*(?:на|в\s+течение)\s+(?:(?P<number>\d{1,3})\s*(?P<unit>мин\w*|м\b|час\w*|ч\b)|(?P<word>полчаса|час|пару\s+минут|"
    r"пять\s+минут|десять\s+минут|пятнадцать\s+минут|двадцать\s+минут|два\s+часа))[\s,.!]*",
    re.IGNORECASE,
)
_WORD_MINUTES = {"полчаса": 30, "час": 60, "пару минут": 2, "пять минут": 5, "десять минут": 10,
                 "пятнадцать минут": 15, "двадцать минут": 20, "два часа": 120}
_MASS_MENTION = re.compile(r"@(everyone|here)", re.IGNORECASE)


@dataclass
class Role:
    text: str
    author: str
    until: float

    def minutes_left(self, now: float | None = None) -> int:
        return max(1, round((self.until - (time.time() if now is None else now)) / 60))


def is_reset(text: str) -> bool:
    return bool(RESET.search(text or ""))


def parse(text: str, *, default_minutes: int = ROLE_MINUTES) -> tuple[str, int] | None:
    """(роль, минуты) или None, если это не просьба сыграть роль."""
    text = (text or "").strip()
    if not text or "?" in text or is_reset(text):
        return None
    match = _STYLE.match(text)
    if match:
        role = match["role"]
        how = match["how"].casefold()
        if how.startswith("по-"):
            role = f"по-{role}"
        elif how not in ("как", "словно", "будто", "точно как"):
            role = f"{match['how']} {role}"
    else:
        match = _BECOME.match(text)
        if match is None or _NOT_A_ROLE.match(match["role"].strip()):
            return None
        role = match["role"]
    minutes = default_minutes
    found = _DURATION.search(role)
    if found:
        if found["number"]:
            value = int(found["number"])
            minutes = value * 60 if found["unit"].casefold().startswith("ч") else value
        else:
            minutes = _WORD_MINUTES[" ".join(found["word"].casefold().split())]
        role = role[:found.start()] + " " + role[found.end():]
    role = _MASS_MENTION.sub(r"\1", " ".join(role.split())).strip(" ,.!;:—-")
    role = re.sub(r"\s*(?:пожалуйста|плиз|пж)$", "", role, flags=re.IGNORECASE).strip(" ,.!")
    if len(role) < 2 or len(role.split()) > 25:
        return None
    if len(role) > MAX_ROLE_CHARS:
        role = role[:MAX_ROLE_CHARS].rsplit(" ", 1)[0] + "…"
    return role, max(1, min(minutes, MAX_MINUTES))


class Roles:
    """Активные роли по каналам. В памяти: после перезапуска Олежка снова сама собой."""

    def __init__(self) -> None:
        self._by_channel: dict[int, Role] = {}

    def set(self, channel_id: int, text: str, author: str, minutes: int, *, now: float | None = None) -> Role:
        now = time.time() if now is None else now
        role = Role(text, author, now + minutes * 60)
        self._by_channel[channel_id] = role
        return role

    def get(self, channel_id: int, *, now: float | None = None) -> Role | None:
        role = self._by_channel.get(channel_id)
        if role is not None and role.until <= (time.time() if now is None else now):
            del self._by_channel[channel_id]
            return None
        return role

    def clear(self, channel_id: int) -> Role | None:
        return self._by_channel.pop(channel_id, None)
