import asyncio
from types import SimpleNamespace

import discord

import changelog
from cogs import patchnotes


def fixture(monkeypatch, tmp_path, *, chat=None):
    guild = SimpleNamespace(id=7)
    stats = SimpleNamespace(announce_channel=lambda _guild: None)
    cogs = {"Stats": stats, "Chat": chat}
    bot = SimpleNamespace(guilds=[guild], get_cog=cogs.get)
    monkeypatch.setattr(patchnotes.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(patchnotes.config, "PATCH_NOTES", True)
    monkeypatch.setattr(patchnotes, "RETRY_DELAYS", (0.01,), raising=False)
    return patchnotes.PatchNotes(bot), stats


def test_on_ready_retries_missing_channel_and_forbidden_without_advancing_version(monkeypatch, tmp_path):
    comments = []

    async def line(*args, **kwargs):
        comments.append(kwargs)

    cog, stats = fixture(monkeypatch, tmp_path, chat=SimpleNamespace(oleg_line=line))
    attempts = []

    async def run():
        missing = asyncio.Event()
        forbidden = asyncio.Event()
        allow = asyncio.Event()
        delivered = asyncio.Event()
        original_save = cog.store.save

        async def save():
            await original_save()
            delivered.set()

        def no_channel(_guild):
            missing.set()
            return None

        async def send(**kwargs):
            attempts.append(kwargs)
            if not allow.is_set():
                forbidden.set()
                raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions")
            if len(attempts) == 2:
                raise patchnotes.SharedStateError("guard")

        cog.store.save = save
        stats.announce_channel = no_channel
        try:
            async with asyncio.timeout(1):
                await asyncio.gather(cog.on_ready(), cog.on_ready())
                await missing.wait()
                assert cog.store.data == {}
                stats.announce_channel = lambda _guild: SimpleNamespace(send=send)
                await forbidden.wait()
                assert cog.store.data == {}
                allow.set()
                await delivered.wait()
                await cog.on_ready()
                await cog.delivery_task
                assert cog.store.load() == {"7": changelog.latest_version()}
                assert len(attempts) == 3
                assert len({attempt["nonce"] for attempt in attempts}) == 1
                assert len(comments) == 1 and comments[0]["economy"] is True
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_on_ready_single_send_with_unavailable_llm_and_store_retry(monkeypatch, tmp_path):
    async def line(*args, **kwargs):
        raise TimeoutError

    cog, stats = fixture(monkeypatch, tmp_path, chat=SimpleNamespace(oleg_line=line))
    sent = []
    saved = []

    async def run():
        sending = asyncio.Event()
        allow_send = asyncio.Event()
        done = asyncio.Event()
        original_save = cog.store.save

        async def send(**kwargs):
            sent.append(kwargs)
            sending.set()
            await allow_send.wait()

        async def save():
            saved.append(cog.store.data.copy())
            if len(saved) == 1:
                raise OSError
            await original_save()
            done.set()

        cog.store.save = save
        stats.announce_channel = lambda _guild: SimpleNamespace(send=send)
        try:
            async with asyncio.timeout(1):
                await cog.on_ready()
                await sending.wait()
                await asyncio.gather(cog.on_ready(), cog.on_ready())
                assert not saved and cog.store.load() == {}
                allow_send.set()
                await done.wait()
                assert cog.store.load() == {"7": changelog.latest_version()}
                assert len(sent) == 1 and len(saved) == 2
                assert "Вот что нового" in sent[0]["embed"].description
                assert sent[0]["allowed_mentions"].to_dict() == {"parse": []}
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_disabled_patchnotes_does_not_resolve_channel(monkeypatch, tmp_path):
    cog, stats = fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(patchnotes.config, "PATCH_NOTES", False)
    calls = []
    stats.announce_channel = calls.append

    async def run():
        await cog.on_ready()
        await cog.cog_unload()
        assert calls == [] and cog.store.data == {}

    asyncio.run(run())
