"""Отзывы компании на реплики и мемы Олега: реакции и ответы со смехом или «???».

Сама логика — в feedback.py; здесь только слушатели Discord. Данные лежат в хранилище чата (oleg.json),
поэтому без cogs.chat отзывы не собираются. Сигналы от тех, кто попросил Олега их не трогать, не считаем.
"""
from __future__ import annotations

import logging
from collections import deque

import discord
from discord.ext import commands

import feedback

log = logging.getLogger("scrimbot.feedback")

# Смех сразу после реплики Олега без «ответить» — про неё, если никто другой не успел написать.
LAUGH_WINDOW = 90
# «???» и «что он пишет» про Олега пишут и чуть позже, через пару чужих сообщений.
CONFUSED_WINDOW = 3 * 60
CONFUSED_MAX_BETWEEN = 3


class Feedback(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Канал → недавние сообщения людей (время, id): чтобы понять, кому адресован смех без «ответить».
        self.recent: dict[int, deque] = {}

    def chat(self):
        return self.bot.get_cog("Chat")

    def _ignored(self, chat, user_id: int) -> bool:
        me = getattr(self.bot, "user", None)
        return (me is not None and user_id == me.id) or chat.opted_out(user_id)

    async def _count(self, chat, guild_id: int, message_id: int, user_id: int, signal: int, how: str) -> None:
        if feedback.record(chat.store, guild_id, message_id, user_id, signal):
            log.info("Отзыв на реплику Олега %s: %+d (%s)", message_id, signal, how)
            await chat.save_reply_history()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        chat = self.chat()
        if chat is None or payload.guild_id is None or self._ignored(chat, payload.user_id):
            return
        if payload.member is not None and payload.member.bot:
            return
        emoji = payload.emoji
        if not emoji.is_unicode_emoji():
            return
        signal = feedback.signal_of_emoji(emoji.name or "")
        await self._count(chat, payload.guild_id, payload.message_id, payload.user_id, signal, f"реакция {emoji.name}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        chat = self.chat()
        if chat is None or message.guild is None or message.author.bot or self._ignored(chat, message.author.id):
            return
        at = message.created_at.timestamp()
        recent = self.recent.setdefault(message.channel.id, deque(maxlen=20))
        before = list(recent)
        recent.append((at, message.id))
        signal = feedback.signal_of_text(message.content)
        if signal == 0:
            return
        target = self.target(chat, message, signal, at, before)
        if target is not None:
            await self._count(chat, message.guild.id, target, message.author.id, signal, "ответ")

    def target(self, chat, message: discord.Message, signal: int, at: float, before) -> int | None:
        """Реплика Олега, к которой относится смех или недоумение; None — ни к какой."""
        reference = message.reference
        if reference is not None and getattr(reference, "message_id", None):
            # Ответили на конкретное сообщение — засчитываем, только если это запомненная реплика Олега.
            if feedback.tracked(chat.store, message.guild.id, reference.message_id) is not None:
                return reference.message_id
            return None
        latest = feedback.latest_in_channel(chat.store, message.guild.id, message.channel.id)
        if latest is None:
            return None
        message_id, entry = latest
        between = sum(1 for when, _ in before if when > entry["at"])
        age = at - entry["at"]
        if signal > 0 and between == 0 and 0 <= age <= LAUGH_WINDOW:
            return message_id
        if signal < 0 and between <= CONFUSED_MAX_BETWEEN and 0 <= age <= CONFUSED_WINDOW:
            return message_id
        return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Feedback(bot))
