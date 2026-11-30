"""Озвучка сообщения по реакции автора 🎙️."""
from __future__ import annotations

import asyncio
import io
import logging

import aiohttp
import discord
from discord.ext import commands

from foley_audio import render_scene
from foley_plan import plan_scene
from shared_state import SharedStateError

log = logging.getLogger(__name__)
HISTORY_KEY = "foley_history"
HISTORY_LIMIT = 64
MAX_PENDING = 8


def allowed(chat, channel, user_id: int) -> bool:
    me = channel.guild.me
    if me is None or chat.opted_out(user_id) or chat.is_quiet(channel.id) or chat.mode_for(channel) == "off":
        return False
    perms = channel.permissions_for(me)
    if isinstance(channel, discord.Thread):
        if channel.locked and channel.archived:
            return False
        can_send = perms.send_messages_in_threads
    else:
        can_send = perms.send_messages
    return perms.view_channel and perms.read_message_history and perms.attach_files and can_send


async def current_message(chat, channel, payload) -> discord.Message | None:
    if not allowed(chat, channel, payload.user_id):
        return None
    message = await channel.fetch_message(payload.message_id)
    if (message.author.id == payload.user_id and not message.author.bot and message.webhook_id is None
            and message.content.strip() and allowed(chat, channel, payload.user_id)):
        return message
    return None


class Foley(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.pending: dict[int, int] = {}
        self.guild_locks: dict[int, asyncio.Lock] = {}

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        emoji = payload.emoji
        if emoji.id is not None or emoji.name not in ("🎙", "🎙️") or payload.guild_id is None:
            return
        if payload.member is not None and payload.member.bot:
            return
        author_id = getattr(payload, "message_author_id", None)
        if author_id is not None and author_id != payload.user_id:
            return
        guild = self.bot.get_guild(payload.guild_id)
        chat = self.bot.get_cog("Chat")
        if guild is None or chat is None or chat.opted_out(payload.user_id):
            return
        if payload.message_id in self.pending or len(self.pending) >= MAX_PENDING:
            return
        guild_key = str(guild.id)
        history = chat.store.data.get(HISTORY_KEY, {}).get(guild_key, [])
        if any(entry["id"] == payload.message_id for entry in history):
            return

        # Reserve before the first await, including a cache miss while fetching the channel.
        self.pending[payload.message_id] = guild.id
        lock = self.guild_locks.setdefault(guild.id, asyncio.Lock())
        try:
            channel = guild.get_channel_or_thread(payload.channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(payload.channel_id)
            if not isinstance(channel, discord.abc.Messageable) or getattr(channel, "guild", None) != guild:
                return
            # Concurrent requests on the same server plan against the last delivered scene.
            async with lock:
                await self._soundtrack(chat, channel, payload, guild_key)
        except (discord.HTTPException, aiohttp.ClientError, OSError) as error:
            log.warning("Не удалось доставить озвучку сообщения %d (%s)", payload.message_id, type(error).__name__)
        finally:
            del self.pending[payload.message_id]
            if guild.id not in self.pending.values():
                self.guild_locks.pop(guild.id, None)

    async def _soundtrack(self, chat, channel, payload, guild_key: str) -> None:
        message = await current_message(chat, channel, payload)
        if message is None:
            return
        history = chat.store.data.get(HISTORY_KEY, {}).get(guild_key, [])
        recent = [tuple(entry["cues"]) for entry in history]
        seed = message.id
        reply_options = {"allowed_mentions": discord.AllowedMentions.none(), "mention_author": False}
        for _ in range(2):
            text = message.content.strip()
            try:
                cues = await plan_scene(text, recent, seed=seed, client=chat.client)
                audio = await asyncio.to_thread(render_scene, cues, seed)
            except Exception as error:
                log.warning("Сбой создания озвучки сообщения %d (%s)", message.id, type(error).__name__)
                message = await current_message(chat, channel, payload)
                if message is not None:
                    await message.reply("Не удалось собрать звук. Сними 🎙️ и поставь ещё раз.", **reply_options)
                return
            message = await current_message(chat, channel, payload)
            if message is None:
                return
            if message.content.strip() == text:
                break
        else:
            # Another edit during the second render. The author can request a fresh take.
            return
        with io.BytesIO(audio) as buffer:
            file = discord.File(buffer, filename="oleg-foley.wav")
            try:
                await message.reply(file=file, nonce=f"f{message.id}", **reply_options)
            finally:
                file.close()
        log.info("Отправлена WAV-озвучка сообщения %d", message.id)
        history = chat.store.data.setdefault(HISTORY_KEY, {}).setdefault(guild_key, [])
        history.append({"id": message.id, "cues": list(cues)})
        del history[:-HISTORY_LIMIT]
        try:
            await chat.store.save()
        except (OSError, SharedStateError) as error:
            # The in-memory receipt still prevents a second Discord upload.
            log.warning("Не сохранена история озвучки сообщения %d (%s)", message.id, type(error).__name__)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Foley(bot))
