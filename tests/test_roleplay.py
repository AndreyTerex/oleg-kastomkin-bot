import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import persona
import roleplay
from cogs import chat


@pytest.mark.parametrize("text,role,minutes", [
    ("Олег, отвечай как пират", "пират", 30),
    ("олег говори как Йода на 10 минут", "Йода", 10),
    ("Олежка, будь злым тренером на час", "злым тренером", 60),
    ("олег ты теперь бабка у подъезда", "бабка у подъезда", 30),
    ("Олег, пиши в стиле Шекспира, пожалуйста", "в стиле Шекспира", 30),
    ("олег притворись Герой на полчаса", "Герой", 30),
    ("Олег, говори по-английски", "по-английски", 30),
    ("олег отвечай как пират на 999 минут", "пират", roleplay.MAX_MINUTES),
    ("олег отвечай как @everyone клоун", "everyone клоун", 30),
])
def test_role_requests(text, role, minutes):
    assert roleplay.parse(text) == (role, minutes)


@pytest.mark.parametrize("text", [
    "Олег, будь добра, запиши меня", "олег будь тише", "Олег, отвечай как пират?", "Олег, кто в составе",
    "олег будь собой", "Олег, как дела",
])
def test_not_role_requests(text):
    assert roleplay.parse(text) is None


@pytest.mark.parametrize("text", ["олег будь собой", "Олег, стань снова собой", "олег хватит играть",
                                  "сбрось роль", "Олег, выйди из образа"])
def test_resets(text):
    assert roleplay.is_reset(text)


def test_role_expires_by_itself():
    roles = roleplay.Roles()
    roles.set(1, "пират", "Гера", 10, now=1000)
    assert roles.get(1, now=1000 + 9 * 60).text == "пират"
    assert roles.get(1, now=1000 + 10 * 60) is None
    assert roles.get(1, now=1000) is None  # истёкшая роль удалена, не воскресает
    assert roles.get(2, now=1000) is None


def _chat():
    cog = chat.Chat.__new__(chat.Chat)
    cog.bot = NS(user=NS(id=100))
    cog.channels = {}
    cog.say = AsyncMock()
    return cog


def _message(text, mentions=()):
    return NS(content=text, channel=NS(id=7), author=NS(display_name="Гера"), mentions=list(mentions))


def test_chat_sets_role_injects_it_into_the_task_and_resets():
    cog = _chat()

    async def run():
        hera = NS(id=5, display_name="Костяныч (Токс)")
        assert await cog.handle_roleplay(_message("Олег, отвечай как <@5> на 5 минут", [hera]))
        role = cog.roles().get(7)
        assert role.text == "Костяныч (Токс)" and role.author == "Гера"
        assert "5 мин" in cog.say.await_args.args[1]
        line = persona.ROLE_LINE.format(author=role.author, role=role.text, minutes=role.minutes_left())
        assert "Костяныч (Токс)" in line and "Гера" in line
        assert not await cog.handle_roleplay(_message("Олег, а кто в составе?"))
        assert await cog.handle_roleplay(_message("олег будь собой"))
        assert cog.roles().get(7) is None
        assert cog.say.await_args.args[1] in persona.ROLE_OFF_LINES
        assert await cog.handle_roleplay(_message("олег будь собой"))
        assert cog.say.await_args.args[1] == persona.ROLE_NONE_LINE

    asyncio.run(run())


def test_active_role_reaches_the_model_prompt(monkeypatch):
    cog = _chat()
    cog.roles().set(7, "пират", "Гера", 30)
    lines = []
    monkeypatch.setattr(cog, "fetch_history", AsyncMock(return_value=[]), raising=False)
    monkeypatch.setattr(cog, "collect_history", AsyncMock(return_value=(lines, {})), raising=False)
    cog.memory = NS(about=lambda *a: [], general=lambda *a: [])
    cog.store = NS(data={})
    cog.opted_out = lambda user_id: False
    message = NS(content="Олег, привет", channel=NS(id=7, __str__=lambda self: "чат"),
                 author=NS(id=1, display_name="Гера"), guild=NS(id=42, get_member=lambda uid: None),
                 mentions=[], reference=None)
    monkeypatch.setattr(chat, "question_lines", lambda *a: ["Гера: Олег, привет"])
    prompt, _ = asyncio.run(cog.build_prompt(message, called=True, mood=("цундере", "…")))
    assert "в образе «пират»" in prompt
    cog.roles().clear(7)
    prompt, _ = asyncio.run(cog.build_prompt(message, called=True, mood=("цундере", "…")))
    assert "в образе" not in prompt
