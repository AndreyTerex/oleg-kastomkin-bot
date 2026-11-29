import asyncio
from datetime import timedelta
from types import SimpleNamespace

import discord

from cogs import chat


def test_slow_history_uses_cached_messages_from_same_channel_before_question(monkeypatch):
    async def stalled(**kwargs):
        await asyncio.Event().wait()
        yield

    channel = SimpleNamespace(id=8, history=stalled)
    now = discord.utils.utcnow()

    def message(mid, cid=8, age=0):
        return SimpleNamespace(id=mid, created_at=now - timedelta(seconds=age),
                               channel=channel if cid == 8 else SimpleNamespace(id=cid))

    question = message(5)
    cached = [message(1, age=500000), message(2, cid=9), message(3), question, message(7)]
    cog = SimpleNamespace(bot=SimpleNamespace(cached_messages=cached))
    monkeypatch.setattr(chat, "HISTORY_TIMEOUT", 0.01, raising=False)
    async def run():
        return await asyncio.wait_for(chat.Chat.fetch_history(cog, question), timeout=0.2)
    assert [msg.id for msg in asyncio.run(run())] == [3, 5]


def test_stalled_typing_does_not_delay_generation():
    async def run():
        started = asyncio.Event()
        class Stalled:
            async def __aenter__(self):
                started.set()
                await asyncio.Event().wait()

            async def __aexit__(self, *args):
                pass
        async with asyncio.timeout(0.2):
            async with chat.typing_if_possible(SimpleNamespace(typing=Stalled)):
                await started.wait()

    asyncio.run(run())


def test_external_cancel_while_stopping_typing_prevents_publication():
    async def run():
        entered = asyncio.Event()
        exiting = asyncio.Event()
        sent = []
        class SlowExit:
            async def __aenter__(self):
                entered.set()
            async def __aexit__(self, *args):
                exiting.set()
                await asyncio.Event().wait()
        async def handle():
            async with chat.typing_if_possible(SimpleNamespace(typing=SlowExit)):
                await entered.wait()
            sent.append(True)
        task = asyncio.create_task(handle())
        await exiting.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and not sent
    asyncio.run(run())
