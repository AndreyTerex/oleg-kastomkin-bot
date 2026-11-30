"""Occasional context-matched meme links for chat and the quiz."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import re
import time
from datetime import UTC, datetime

import aiohttp
import discord
from discord.ext import commands, tasks

from llm import LLMUnavailable
from memes import FEEDS, MAX_POST_AGE, TOPICS, Meme, MemeCache, review_image
from shared_state import SharedStateError
from storage import JsonStore

log = logging.getLogger("scrimbot.memes")
REQUEST = re.compile(
    r"\b(?:найди|покажи|скинь|кинь|пришли|подкинь|дай|давай|есть)\s+"
    r"(?:(?:мне|нам|пожалуйста|пж|свежий|новый)\s+){0,3}мем(?:ы|чик\w*)?\b", re.IGNORECASE,
)
MEME_WORD = re.compile(r"\bмем(?:ы|чик\w*)?\b", re.IGNORECASE)
NO_MEME = re.compile(
    r"\b(?:не|без)\s+(?:(?:надо|нужно|хочу|хотим|давай|дайте|кидай(?:те)?|скинь|скидывай|"
    r"посылай|присылай|показывай|покажи|дай|пришли|подкидывай|мне|нам|пожалуйста)\s+){0,5}"
    r"мем(?:ы|ов|чик\w*)?\b",
    re.IGNORECASE,
)
HAS_SUBJECT = re.compile(r"\b(?:про|об?|на\s+тему)\s+\w", re.IGNORECASE)
CHANNEL_COOLDOWN = 30 * 60
REQUEST_COOLDOWN = 60
HISTORY_KEY = "meme_history"
HISTORY_LIMIT = 2048
HISTORY_SAVE_RETRIES = (2, 10)
CHAT_CHANCE = 0.015
QUIZ_CHANCE = 0.25
REVIEW_SECONDS = 8


def current_time() -> datetime:
    return datetime.now(UTC)


class Memes(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.enabled = os.getenv("OLEG_MEMES", "1").strip().lower() not in ("0", "off", "no", "false")
        self.cache = MemeCache()
        self.last_sent: dict[int, float] = {}
        self.reserved: set[str] = set()
        self.history_dirty = False
        self.history_lock = asyncio.Lock()
        self.pending: set[asyncio.Task] = set()
        self.review_slots = asyncio.Semaphore(2)
        self.feed_available: bool | None = None

    async def cog_load(self) -> None:
        if self.enabled:
            self.refresh.start()

    async def cog_unload(self) -> None:
        feeder = self.refresh.get_task()
        self.refresh.cancel()
        pending = tuple(self.pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, *(task for task in (feeder,) if task is not None), return_exceptions=True)

    @tasks.loop(minutes=15)
    async def refresh(self) -> None:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6), trust_env=False) as session:
            available = any(await asyncio.gather(*(self.cache.refresh(session, feed) for feed in FEEDS)))
        if available != self.feed_available:
            self.feed_available = available
            log.info("Ленты мемов Bluesky %s", "доступны" if available else "недоступны, использую свежий кеш")
        if self.history_dirty and (store := self.history_store()) is not None:
            await self.save_history(store)

    def history_store(self) -> JsonStore | None:
        return getattr(self.bot.get_cog("Chat"), "store", None)

    async def save_history(self, store: JsonStore) -> None:
        async with self.history_lock:
            for delay in (0, *HISTORY_SAVE_RETRIES):
                if not self.history_dirty:
                    return
                if delay:
                    await asyncio.sleep(delay)
                self.history_dirty = False
                try:
                    await store.save()
                except asyncio.CancelledError:
                    self.history_dirty = True
                    raise
                except (OSError, SharedStateError) as error:
                    self.history_dirty = True
                    log.warning("Отметка об отправленном меме не сохранена (%s); повторю только запись",
                                type(error).__name__)

    def allowed_mode(self, channel, author_id: int | None) -> str:
        guild = getattr(channel, "guild", None)
        chat = self.bot.get_cog("Chat") if self.enabled else None
        if chat is None or guild is None or (author_id is not None and chat.opted_out(author_id)):
            return "off"
        if chat.is_quiet(channel.id) or guild.me is None:
            return "off"
        permissions = channel.permissions_for(guild.me)
        can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
        return chat.mode_for(channel) if can_send else "off"

    def choose(self, channel, text: str, *, tick: float, topics: frozenset[str] = frozenset(),
               any_topic: bool = False) -> Meme | None:
        store = self.history_store()
        history = store.data.get(HISTORY_KEY, {}) if store is not None else None
        if not isinstance(history, dict):
            return None
        now = current_time()
        cutoff = now.timestamp()
        blocked = {key for key, until in history.items() if type(until) is not int or until > cutoff}
        blocked.update(self.reserved)
        # Пропускаем новую публикацию, если история полна. Свежие записи не вытесняем.
        if len(blocked) >= HISTORY_LIMIT:
            return None
        prefix = f"{channel.guild.id}:"
        excluded = {key[len(prefix):] for key in blocked if key.startswith(prefix)}
        return self.cache.choose(text, now=now, tick=tick, topics=topics, excluded=excluded, any_topic=any_topic)

    def schedule(self, sender, channel, meme: Meme | None, tick: float, *, author_id, explicit=False,
                 text="", topics=frozenset(), any_topic=False) -> None:
        self.last_sent = {key: last for key, last in self.last_sent.items() if tick - last < CHANNEL_COOLDOWN}
        self.last_sent[channel.id] = tick
        store = self.history_store() if meme is not None else None
        reservation = f"{channel.guild.id}:{meme.url}" if meme is not None and store is not None else None
        if reservation:
            self.reserved.add(reservation)
        task = asyncio.create_task(self.review_and_send(sender, channel, meme, store, reservation,
                                                        author_id, explicit, text, topics, any_topic))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def verdict_for(self, image: str) -> bool | None:
        cached = self.cache.cached_verdict(image, time.monotonic())
        if cached is not None:
            return cached
        if self.review_slots.locked():
            return None
        async with self.review_slots:
            accepted = await review_image(self.bot.get_cog("Chat").client, image)
        if accepted is not None:
            self.cache.remember(image, accepted, time.monotonic())
        return accepted

    async def review_and_send(self, sender, channel, meme, store, reservation, author_id,
                              explicit, text, topics, any_topic):
        def allowed():
            mode = self.allowed_mode(channel, author_id)
            return mode == "chatty" or (explicit and mode == "called")

        approved = False
        try:
            try:
                async with asyncio.timeout(REVIEW_SECONDS):
                    for attempt in range(2):
                        if not meme or not allowed():
                            break
                        verdict = await self.verdict_for(meme.image)
                        if verdict is True:
                            approved = True
                            break
                        if verdict is None or attempt == 1:
                            break
                        self.reserved.discard(reservation)
                        meme = self.choose(channel, text, tick=time.monotonic(), topics=topics, any_topic=any_topic)
                        reservation = f"{channel.guild.id}:{meme.url}" if meme is not None else None
                        if reservation:
                            self.reserved.add(reservation)
            except (TimeoutError, aiohttp.ClientError, OSError, LLMUnavailable):
                pass
            if allowed() and (approved or explicit):
                await self.send(sender, channel, meme if approved else None, store, reservation if approved else None)
        finally:
            self.reserved.discard(reservation)

    async def send(self, sender, channel, meme: Meme | None, store: JsonStore | None, reservation: str | None) -> None:
        kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
        if reservation:
            kwargs["nonce"] = hashlib.blake2s(reservation.encode(), digest_size=12).hexdigest()
        try:
            permissions = channel.permissions_for(channel.guild.me)
            if meme is not None and meme.image and permissions.embed_links:
                embed = discord.Embed(title="🃏 Мем · Bluesky", url=meme.url)
                embed.set_image(url=meme.image)
                await sender(embed=embed, **kwargs)
            else:
                text = f"🃏 <{meme.url}>" if meme else "Свежего мема по теме пока не нашла."
                await sender(text, suppress_embeds=True, **kwargs)
        except (discord.HTTPException, aiohttp.ClientError, OSError, SharedStateError):
            log.debug("Не удалось отправить мем в Discord")
        else:
            if reservation and store is not None:
                now = current_time()
                cutoff = now.timestamp()
                history = store.data.setdefault(HISTORY_KEY, {})
                expired = [key for key, until in history.items() if type(until) is int and until <= cutoff]
                for key in expired:
                    del history[key]
                history[reservation] = int((now + MAX_POST_AGE).timestamp())
                self.history_dirty = True
                await self.save_history(store)

    async def maybe_chat_meme(self, message: discord.Message, *, called: bool) -> bool:
        """True if the meme response replaces the usual chat reply."""
        if message.author.bot:
            return False
        mode = self.allowed_mode(message.channel, message.author.id)
        if mode not in ("chatty", "called"):
            return False
        text = message.content or ""
        if NO_MEME.search(text):
            return False
        explicit = (called and bool(REQUEST.search(text) or (
            MEME_WORD.search(text) and len(text.split()) <= 3
        ))) or (mode == "chatty" and not message.mentions and bool(REQUEST.match(text.strip())))
        if not explicit and (called or mode != "chatty" or random.random() >= CHAT_CHANCE):
            return False
        tick = time.monotonic()
        if tick - self.last_sent.get(message.channel.id, -CHANNEL_COOLDOWN) < (
            REQUEST_COOLDOWN if explicit else CHANNEL_COOLDOWN
        ):
            return explicit
        result = self.choose(message.channel, text, tick=tick, any_topic=explicit and not HAS_SUBJECT.search(text))
        if result is None and not explicit:
            return False
        sender = message.reply if explicit else message.channel.send
        self.schedule(sender, message.channel, result, tick, author_id=message.author.id, explicit=explicit,
                      text=text, any_topic=explicit and not HAS_SUBJECT.search(text))
        return True

    async def maybe_quiz_meme(self, channel, *, topic: str, answer: str, winner_id: int | None) -> None:
        if self.allowed_mode(channel, winner_id) != "chatty" or topic not in TOPICS or random.random() >= QUIZ_CHANCE:
            return
        tick = time.monotonic()
        if tick - self.last_sent.get(channel.id, -CHANNEL_COOLDOWN) < CHANNEL_COOLDOWN:
            return
        meme = self.choose(channel, answer, tick=tick, topics=frozenset({topic}))
        if meme:
            self.schedule(channel.send, channel, meme, tick, author_id=winner_id,
                          text=answer, topics=frozenset({topic}))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Memes(bot))
