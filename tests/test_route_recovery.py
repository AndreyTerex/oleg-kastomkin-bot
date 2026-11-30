import asyncio
import logging
import time
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import aiohttp
import discord

import config
import llm
from cogs.chat import Chat, MODE_CALLED
from cogs.roles import LaneButton


class Transport:
    closed = False

    def __init__(self):
        self.behavior = {}
        self.calls = []
        self.started = asyncio.Event()

    def post(self, url, **kwargs):
        route = kwargs["proxy"]
        self.calls.append(route)
        outcome = self.behavior[route]
        transport = self

        class Response:
            headers = {}
            status = 200

            async def __aenter__(self):
                transport.started.set()
                if outcome == "stall":
                    await asyncio.Event().wait()
                if isinstance(outcome, Exception):
                    raise outcome
                return self

            async def __aexit__(self, *exc):
                pass

            async def json(self, **kwargs):
                return {"choices": [{"message": {"content": transport.response}}]}

        return Response()


def test_discord_chat_routes_and_role_button(monkeypatch, make_member, caplog):
    caplog.set_level(logging.INFO)
    proxy = "http://explicit-proxy.invalid:8123"
    monkeypatch.setattr(config, "LLM_REPLY_TIMEOUT", 0.25)
    monkeypatch.setattr(config, "LLM_PROVIDER_TIMEOUT", 0.1)
    monkeypatch.setattr(config, "VPN_PROXY_URL", "http://127.0.0.1:10809")

    async def scenario():
        client = llm.LLMClient([llm.Provider("gemini", "https://provider.invalid", "fake", "flash", proxy=proxy)])
        transport = client._session = Transport()
        bot = NS(user=NS(id=99), get_cog=lambda name: None)
        chat = Chat.__new__(Chat)
        chat.bot, chat.client = bot, client
        chat.store = NS(data={}, save=AsyncMock())
        chat.channels = {}
        chat.sleep_until, chat.sleep_announced = 0, False
        chat.mode_for = lambda channel: MODE_CALLED
        chat.is_quiet = lambda channel_id: False
        chat.empty_in_row = 0
        chat.handle_roles = AsyncMock(return_value=False)
        chat.handle_lobby = AsyncMock(return_value=False)
        chat.handle_memory = AsyncMock(return_value=False)
        chat.build_prompt = AsyncMock(return_value=("prompt", set()))
        cases = []

        async def question(i):
            transport.response = f'Ответ для вопроса {i}.'
            seen = []
            start = time.monotonic()

            async def reply(text, **kwargs):
                seen.append(text)
                return NS(created_at=message.created_at + timedelta(seconds=2))

            class Typing:
                async def __aenter__(self):
                    pass

                async def __aexit__(self, *exc):
                    pass

            message = NS(id=i, author=NS(id=i, bot=False, display_name="player"), guild=NS(me=bot.user),
                         channel=NS(id=i, permissions_for=lambda member: NS(send_messages=True), typing=Typing),
                         type=discord.MessageType.default, content="Олег, кого банить?",
                         attachments=[], stickers=[], embeds=[], reference=None, mentions=[bot.user],
                         created_at=discord.utils.utcnow(), reply=reply)
            await chat.on_message(message)
            cases.append((i, round(time.monotonic() - start, 3), seen))
            return seen

        transport.behavior = {None: "ok", proxy: "stall"}
        assert await question(1) == ["Ответ для вопроса 1."]
        assert "от сообщения до отправки 2.00 с" in caplog.text
        assert transport.calls == [None]

        transport.behavior = {None: aiohttp.ClientConnectionError(), proxy: "ok"}
        assert await question(2) == ["Ответ для вопроса 2."]
        assert transport.calls[-2:] == [None, proxy]

        transport.started.clear()
        transport.behavior = {None: "stall", proxy: "stall"}
        ongoing = asyncio.create_task(question(3))
        await asyncio.wait_for(transport.started.wait(), 0.2)
        lane = config.LANES[0]
        role = NS(id=lane.role_id)
        member = NS(roles=[], add_roles=AsyncMock())
        interaction = NS(
            guild=NS(get_role=lambda _: role, me=NS(top_role=type("High", (), {"__le__": lambda *_: False})())),
            user=member,
            response=NS(is_done=lambda: False, send_message=AsyncMock()),
        )
        start = time.monotonic()
        await LaneButton(lane).callback(interaction)
        button_text = interaction.response.send_message.call_args.kwargs["content"]
        print("button", round(time.monotonic() - start, 3), button_text)
        assert not ongoing.done()
        assert "выдана" in button_text
        member.add_roles.assert_awaited_once()
        fallback = await ongoing
        assert len(fallback) == 1 and "связь" in fallback[0]

        transport.behavior = {None: "ok", proxy: "stall"}
        assert await question(4) == ["Ответ для вопроса 4."]
        assert transport.calls[-1] is None
        for case in cases:
            print("chat", *case)

    asyncio.run(scenario())
