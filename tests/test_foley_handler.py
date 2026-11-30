import asyncio
from copy import copy
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from storage import JsonStore


@pytest.fixture
def scene(tmp_path, monkeypatch):
    from cogs import foley

    store = JsonStore(tmp_path / "oleg.json")
    store.load()
    chat = SimpleNamespace(store=store, mode_for=Mock(return_value="called"),
                           is_quiet=Mock(return_value=False), opted_out=Mock(return_value=False),
                           client=object())
    guild = Mock(id=10, me=Mock(id=99))
    channel = Mock(spec=discord.TextChannel, id=11, guild=guild)
    channel.permissions_for.return_value = discord.Permissions.all()
    author = SimpleNamespace(id=12, bot=False)
    message = Mock(id=13, content="Подкрался к дракону", author=author, webhook_id=None)
    channel.fetch_message = AsyncMock(return_value=message)
    message.reply = AsyncMock()
    guild.get_channel_or_thread.return_value = channel
    bot = Mock(user=guild.me)
    bot.get_guild.return_value = guild
    bot.get_cog.return_value = chat
    payload = SimpleNamespace(guild_id=guild.id, channel_id=channel.id, message_id=message.id,
                              user_id=author.id, emoji=discord.PartialEmoji(name="🎙️"), member=author)
    plan = AsyncMock(return_value=("footsteps", "keys", "bell"))
    render = Mock(return_value=b"RIFFtest")
    monkeypatch.setattr(foley, "plan_scene", plan)
    monkeypatch.setattr(foley, "render_scene", render)
    return SimpleNamespace(cog=foley.Foley(bot), bot=bot, guild=guild, channel=channel, chat=chat,
                           message=message, payload=payload, render=render, plan=plan, foley=foley)


def test_sends_one_quiet_attachment_renders_off_loop_and_remembers_across_restart(scene, caplog):
    s = scene
    main_thread = get_ident()
    def render(*args):
        assert get_ident() != main_thread
        return b"RIFFtest"
    s.render.side_effect = render
    with caplog.at_level("INFO", logger="cogs.foley"):
        asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    assert f"Отправлена WAV-озвучка сообщения {s.message.id}" in caplog.text
    assert s.message.content not in caplog.text
    kwargs = s.message.reply.await_args.kwargs
    assert kwargs["file"].filename.endswith(".wav")
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert kwargs["mention_author"] is False
    s.chat.store.load()
    restarted = s.foley.Foley(s.bot)
    asyncio.run(restarted.on_raw_reaction_add(s.payload))
    s.message.reply.assert_awaited_once()
    s.payload.message_id = s.message.id = 14
    asyncio.run(restarted.on_raw_reaction_add(s.payload))
    assert s.plan.await_args.args == ("Подкрался к дракону", [("footsteps", "keys", "bell")])
    assert s.plan.await_args.kwargs["client"] is s.chat.client


@pytest.mark.parametrize("reason", ["dm", "emoji", "custom", "off", "quiet", "optout", "bot",
                                    "stranger", "webhook", "empty", "hidden", "history", "attach", "send"])
def test_ignores_ineligible_reactions_before_generating(scene, reason):
    s = scene
    if reason == "dm":
        s.payload.guild_id = None
    elif reason == "emoji":
        s.payload.emoji = discord.PartialEmoji(name="🎤")
    elif reason == "custom":
        s.payload.emoji = discord.PartialEmoji(name="🎙", id=42)
    elif reason == "off":
        s.chat.mode_for.return_value = "off"
    elif reason == "quiet":
        s.chat.is_quiet.return_value = True
    elif reason == "optout":
        s.chat.opted_out.return_value = True
    elif reason == "bot":
        s.message.author.bot = True
    elif reason == "stranger":
        s.payload.user_id += 1
    elif reason == "webhook":
        s.message.webhook_id = 93
    elif reason == "empty":
        s.message.content = "   "
    else:
        flag = {"hidden": "view_channel", "history": "read_message_history",
                "attach": "attach_files", "send": "send_messages"}[reason]
        setattr(s.channel.permissions_for.return_value, flag, False)
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    s.plan.assert_not_awaited()
    s.message.reply.assert_not_awaited()


def test_duplicate_while_planning_and_mode_change_before_send(scene):
    s = scene
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def wait(*args, **kwargs):
            entered.set()
            await release.wait()
            return ("bell",)
        s.plan.side_effect = wait
        first = asyncio.create_task(s.cog.on_raw_reaction_add(s.payload))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(s.cog.on_raw_reaction_add(s.payload), 1)
            s.chat.is_quiet.return_value = True
        finally:
            release.set()
            await first
    asyncio.run(run())
    s.plan.assert_awaited_once()
    s.message.reply.assert_not_awaited()


def test_transient_discord_error_allows_manual_retry_with_same_nonce(scene):
    s = scene
    s.message.reply.side_effect = [discord.Forbidden(Mock(status=403, reason="Forbidden"), "no access"), None]
    async def run():
        for _ in range(3):
            await s.cog.on_raw_reaction_add(s.payload)
    asyncio.run(run())
    assert s.message.reply.await_count == 2
    first, retry = s.message.reply.await_args_list
    assert first.kwargs["nonce"] == retry.kwargs["nonce"]


@pytest.mark.parametrize("can_send", [False, True])
def test_thread_uses_thread_send_permission_even_when_parent_send_differs(scene, can_send):
    s = scene
    thread = Mock(spec=discord.Thread, guild=s.guild, id=17, archived=False, locked=False)
    thread.permissions_for.return_value = discord.Permissions.all()
    thread.permissions_for.return_value.send_messages = not can_send
    thread.permissions_for.return_value.send_messages_in_threads = can_send
    thread.fetch_message = AsyncMock(return_value=s.message)
    s.guild.get_channel_or_thread.return_value = thread
    s.payload.channel_id = thread.id
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    assert s.message.reply.await_count == int(can_send)


def test_concurrent_scenes_see_delivered_cues_and_history_is_bounded(scene, monkeypatch):
    s = scene
    monkeypatch.setattr(s.foley, "HISTORY_LIMIT", 2)
    messages = {i: Mock(id=i, content=f"message {i}", author=s.message.author, webhook_id=None,
                        reply=AsyncMock()) for i in (13, 14, 15)}
    s.channel.fetch_message.side_effect = messages.__getitem__
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def wait(**kwargs):
            entered.set()
            await release.wait()
        messages[13].reply.side_effect = wait
        first = asyncio.create_task(s.cog.on_raw_reaction_add(s.payload))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            other = copy(s.payload)
            other.message_id = 14
            second = asyncio.create_task(s.cog.on_raw_reaction_add(other))
            await asyncio.sleep(0)
            assert s.plan.await_count == 1
            messages[14] = Mock(id=14, content="Новый текст в очереди", author=s.message.author,
                                webhook_id=None, reply=AsyncMock())
        finally:
            release.set()
            await first
        await second
        other.message_id = 15
        await s.cog.on_raw_reaction_add(other)
    asyncio.run(run())
    assert s.plan.await_args_list[1].args == ("Новый текст в очереди", [("footsteps", "keys", "bell")])
    s.chat.store.load()
    assert [row["id"] for row in s.chat.store.data[s.foley.HISTORY_KEY]["10"]] == [14, 15]


def test_fetches_uncached_channel_and_checks_its_guild(scene):
    s = scene
    s.guild.get_channel_or_thread.return_value = None
    s.bot.fetch_channel = AsyncMock(return_value=s.channel)
    s.channel.guild = Mock(id=777)
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    s.channel.fetch_message.assert_not_awaited()
    s.channel.guild = s.guild
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    s.message.reply.assert_awaited_once()


def test_text_edited_during_render_gets_new_sound_and_only_delivered_cues_are_saved(scene):
    s = scene
    edited = Mock(id=s.message.id, content="Зазвонил телефон", author=s.message.author,
                  webhook_id=None, reply=s.message.reply)
    s.channel.fetch_message.side_effect = [s.message, edited, edited]
    s.plan.side_effect = [("keys", "bell", "click"), ("phone", "squeak", "thud")]
    s.render.side_effect = [b"old scene", b"new scene"]
    delivered = []
    async def capture(file, **kwargs):
        delivered.append(file.fp.read())
    s.message.reply.side_effect = capture
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    assert [call.args[0] for call in s.plan.await_args_list] == [s.message.content, edited.content]
    assert delivered == [b"new scene"]
    assert s.chat.store.load()[s.foley.HISTORY_KEY]["10"][0]["cues"] == ["phone", "squeak", "thud"]


@pytest.mark.parametrize("change", ["edited_twice", "deleted", "empty", "optout"])
def test_undeliverable_draft_leaves_no_reply_or_history(scene, change):
    s = scene
    reads = 0
    async def fetch(message_id):
        nonlocal reads
        reads += 1
        if reads == 1:
            return s.message
        if change == "deleted":
            raise discord.NotFound(Mock(status=404, reason="deleted"), "unknown message")
        if change == "optout":
            s.chat.opted_out.return_value = True
        content = "" if change == "empty" else f"Новая версия {reads}"
        return Mock(id=message_id, content=content, author=s.message.author, webhook_id=None, reply=s.message.reply)
    s.channel.fetch_message.side_effect = fetch
    asyncio.run(s.cog.on_raw_reaction_add(s.payload))
    s.message.reply.assert_not_awaited()
    assert s.plan.await_count == (2 if change == "edited_twice" else 1)
    assert not s.chat.store.data.get(s.foley.HISTORY_KEY)
