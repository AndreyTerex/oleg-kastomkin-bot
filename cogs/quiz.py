"""Смешанная викторина в активном чате. /quiz позволяет выбрать тему, /quiz-top показывает очки."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import re
import stat
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import netroute
import quiz
import quiz_refill
import quiz_sources
from storage import JsonStore, async_transaction
from utils import NEUTRAL, player_name, respond

log = logging.getLogger("scrimbot.quiz")
T = TypeVar("T")

SEND_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)

GUESS_PREFIX = re.compile(
    r"^\s*(?:(?:мой\s+)?ответ\s*[:—–-]\s*|(?:уверен[а]?[, ]+что\s+|точно\s+|сто процентов\s+|100\s*%\s+))",
    re.IGNORECASE,
)
QUIP_CHANCE = 0.30
QUIP_HISTORY = 32
CORRECT_LINES = (
    "{who}, верно — **{answer}**!",
    "Раунд за тобой, {who}. Ответ — **{answer}**.",
    "**{answer}** — есть! {who} первым дал ответ.",
)
# /quiz не чаще раза в столько секунд на канал — иначе коины фармятся вопросами подряд.
MANUAL_COOLDOWN = 2 * 60
REFILL_LOW_STOCK = 5
REFILL_ACTIVE_SECONDS = 7 * 86400
REFILL_DRAFT_LIFETIME = 7 * 86400
REFILL_RETRY_SECONDS = 15 * 60
FRESH_ROUND_FILE = Path(tempfile.gettempdir()) / "oleg-fresh-quiz.request"
FRESH_INTERVAL = 30
TIMEOUT_LINES = (
    "Никто не угадал (｡•́︿•̀｡) Ответ — **{answer}**!",
    "Время вышло~ Правильный ответ — **{answer}**.",
)


@dataclass
class Active:
    question: quiz.Question
    started: float
    task: asyncio.Task | None = None
    quip_considered: bool = False
    quip_task: asyncio.Task | None = None


def with_fact(line: str, question: quiz.Question) -> str:
    """Показывает разбор и ссылку только в итоговом сообщении."""
    title, url = question.source
    return f"{line}\n{question.explanation}\n-# [{title}](<{url}>)"


def in_hours(hour: int, spec: str) -> bool:
    """«12-24» → с 12:00 до полуночи; «20-3» — через полночь."""
    try:
        start, end = (int(part) for part in spec.split("-", 1))
    except ValueError:
        return True
    start, end = start % 24, end % 24 if end != 24 else 24
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


class Quiz(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.store = JsonStore(Path(config.DATA_DIR) / "quiz.json")
        self.active: dict[int, Active] = {}
        self.activity: dict[int, float] = {}
        self.asking: dict[int, asyncio.Task[bool | None]] = {}
        self.selection_lock = asyncio.Lock()
        self.last_request: dict[int, float] = {}
        self.timers: set[asyncio.Task] = set()
        self.closing = False
        self.last_manual: dict[int, float] = {}
        self.next_refill_attempt = 0.0
        self.next_background_refill = 0.0
        self.last_fresh_attempt: str | None = None

    async def cog_load(self) -> None:
        self.closing = False
        self.store.load()
        if config.QUIZ_MINUTES:
            self.loop.start()
        if config.QUIZ_REFILL_DAILY_LIMIT:
            self.refill_loop.start()

    async def cog_unload(self) -> None:
        self.closing = True
        pending = {*self.asking.values(), *self.timers}
        if loop_task := self.loop.get_task():
            pending.add(loop_task)
        if refill_task := self.refill_loop.get_task():
            pending.add(refill_task)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self.active.clear()

    def _extra_cards(self) -> list[quiz.Question]:
        return [quiz.Question.from_record(record) for record in self.store.data.get("_refill", {}).get("cards", [])]

    async def make_question(self, topic: str = "mixed", recent: Sequence[str] = ()) -> quiz.Question | None:
        return quiz.local_question(recent, topic=topic, extra=self._extra_cards())

    def _catalog(self) -> list[quiz.Question]:
        return [q for cards in quiz.LOCAL_QUESTIONS.values() for q in cards] + self._extra_cards()

    def _budget(self) -> tuple[str, int]:
        today = datetime.now(timezone.utc).date().isoformat()
        budget = self.store.data.get("_refill", {}).get("budget", {})
        return today, budget["used"] if budget.get("day") == today else 0

    def _fresh_round(self) -> dict | None:
        rounds = self.store.data.get("_refill", {}).get("fresh_rounds", {})
        return next((r for r in rounds.values() if r["status"] in ("queued", "ready")), None)

    def _marker_channel(self):
        explicit = config.QUIZ_CHANNEL_ID or config.ANNOUNCE_CHANNEL_ID
        if explicit:
            channel = self.bot.get_channel(explicit)
            if channel and getattr(channel, "guild", None) and self.channel_for(channel.guild) == channel:
                return channel
            return None
        channels = [ch for g in self.bot.guilds if (ch := self.channel_for(g)) is not None]
        return channels[0] if len(channels) == 1 else None

    async def _queue_fresh(self, request_id, channel, topic, url=None):
        if request_id in self.store.data.get("_refill", {}).get("fresh_rounds", {}):
            return "known"
        if self._fresh_round():
            return "busy"
        def enqueue():
            rounds = self.store.data.setdefault("_refill", {}).setdefault("fresh_rounds", {})
            if request_id in rounds:
                return "known"
            if self._fresh_round():
                return "busy"
            rounds[request_id] = {"id": request_id, "status": "queued", "topic": topic, "url": url,
                                  "guild": channel.guild.id, "channel": channel.id}
            return "queued"
        result = await self._commit(enqueue)
        if result == "queued":
            log.info("Свежая викторина %s: заявка принята, тема %s", request_id, topic)
        return result

    async def poll_fresh_request(self) -> None:
        # Локальный запрос содержит только UUID и необязательную публичную статью.
        # Вход не принимает текст вопроса, ответ, канал или команды.
        try:
            fd = os.open(FRESH_ROUND_FILE, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return
        except OSError as error:
            log.warning("Файл заявки викторины недоступен: %s", type(error).__name__)
            return
        try:
            with os.fdopen(fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if (not stat.S_ISREG(meta.st_mode) or meta.st_size > 600
                        or (hasattr(os, "getuid") and meta.st_uid not in (0, os.getuid()))):
                    raise ValueError
                lines = stream.read(601).decode("ascii").splitlines()
            if len(lines) not in (1, 3) or not re.fullmatch(r"[a-f0-9]{32}", lines[0]):
                raise ValueError
            topic, url = lines[1:] if len(lines) == 3 else ("science", None)
            if url is not None and quiz_sources.canonical_article_url(topic, url) != url:
                raise ValueError
            channel = self._marker_channel()
            if channel is None:
                log.warning("Свежая викторина %s: не удалось однозначно определить канал", lines[0])
            else:
                result = await self._queue_fresh(lines[0], channel, topic, url)
                if result == "busy":
                    return  # Следующий файл дождётся подтверждения действующей заявки.
        except (ValueError, UnicodeError):
            log.warning("Некорректный формат файла заявки викторины")
        except Exception as error:
            log.warning("Не удалось принять заявку викторины: %s", type(error).__name__)
            return  # Оставляем файл для повтора записи.
        try:
            current = FRESH_ROUND_FILE.lstat()
            if os.path.samestat(meta, current) and meta.st_mtime_ns == current.st_mtime_ns:
                FRESH_ROUND_FILE.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except OSError as error:
            log.warning("Не удалось удалить файл заявки викторины: %s", type(error).__name__)

    async def _commit(self, change: Callable[[], T]) -> T:
        # Отмена таймаутом модели/выгрузкой Cog не должна прерывать SQL commit:
        # для общей базы прерванная запись означает потерю права записывать.
        async def write() -> T:
            async with async_transaction(self.store):
                return change()

        task = asyncio.create_task(write())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def reserve_attempt(self) -> bool:
        if self._budget()[1] >= config.QUIZ_REFILL_DAILY_LIMIT:
            return False
        # LLMClient вызывает эту функцию перед каждым HTTP-запросом, в том числе повторным.
        def reserve() -> bool:
            day, used = self._budget()
            if used >= config.QUIZ_REFILL_DAILY_LIMIT:
                return False
            self.store.data.setdefault("_refill", {})["budget"] = {"day": day, "used": used + 1}
            return True

        return await self._commit(reserve)

    def _refill_topic(self, catalog: list[quiz.Question]) -> str | None:
        keys = {topic: set() for topic in quiz.TOPICS}
        for card in catalog:
            keys[card.topic].add(card.history_key)
        needed = set()
        cutoff = time.time() - REFILL_ACTIVE_SECONDS
        for guild in self.bot.guilds:
            data = self.store.data.get(str(guild.id), {})
            if max(self.last_request.get(guild.id, 0), data.get("last_at", 0)) < cutoff:
                continue
            used = set(data.get("recent", []))
            needed.update(topic for topic, ids in keys.items() if len(ids - used) <= REFILL_LOW_STOCK)

        order = list(quiz.TOPICS)
        previous = self.store.data.get("_refill", {}).get("last_topic")
        if previous in order:
            start = order.index(previous) + 1
            order = order[start:] + order[:start]
        pending = self.store.data.get("_refill", {}).get("pending", {})
        now = time.time()
        ready = {topic for topic, draft in pending.items() if draft.get("retry_at", 0) <= now}
        for topic in order:
            if topic in needed and topic in ready and not pending[topic].get("retry_at"):
                return topic
        return next((topic for topic in order if topic in needed and (topic not in pending or topic in ready)), None)

    @tasks.loop(seconds=10)
    async def refill_loop(self) -> None:
        await self.poll_fresh_request()
        now = time.monotonic()
        if now < self.next_refill_attempt:
            return
        fresh = self._fresh_round()
        background_due = now >= self.next_background_refill
        if not fresh and not background_due:
            return
        # Новой заявке — первый доступный проход. Затем каждые пять минут
        # обычный запас получает свою очередь, даже если редактор бракует черновики.
        background = background_due and (not fresh or fresh["id"] == self.last_fresh_attempt)
        if not background:
            self.last_fresh_attempt = fresh["id"]
        try:
            await self._refill_pass(background=background)
        finally:
            finished = time.monotonic()
            self.next_refill_attempt = finished + FRESH_INTERVAL
            if background:
                self.next_background_refill = finished + 300

    async def _refill_pass(self, *, background: bool = False) -> None:
        try:
            fresh = self._fresh_round()
            if fresh:
                channel = self.bot.get_channel(fresh["channel"])
                if (not channel or not getattr(channel, "guild", None) or channel.guild.id != fresh["guild"]
                        or self.channel_for(channel.guild) != channel):
                    if self.bot.is_ready():
                        await self._commit(lambda: fresh.update(status="channel_unavailable"))
                        log.warning("Свежая викторина %s: настроенный канал недоступен", fresh["id"])
                    return
            if not fresh or fresh["status"] != "ready" or background:
                topic = fresh["topic"] if fresh and not background else None
                await self._refill_once(requested_topic=topic)
            fresh = self._fresh_round()
            if fresh and fresh["status"] == "ready":
                channel = self.bot.get_channel(fresh["channel"])
                if channel and getattr(channel, "guild", None) and channel.guild.id == fresh["guild"]:
                    await self.ask(channel, fresh_id=fresh["id"])
        except Exception as error:
            # Весь проход, в том числе чтение и запись, будет повторён на следующем тике.
            log.warning("Пополнение викторины отложено: %s", type(error).__name__)

    async def _refill_once(self, *, requested_topic: str | None = None) -> None:
        chat = self.bot.get_cog("Chat")
        if chat is None or not chat.client.enabled or self._budget()[1] >= config.QUIZ_REFILL_DAILY_LIMIT:
            return
        catalog = self._catalog()
        topic = requested_topic or self._refill_topic(catalog)
        if topic is None:
            return
        pending_state = self.store.data.get("_refill", {}).get("pending", {}).get(topic, {})
        if pending_state.get("retry_at", 0) > time.time():
            return
        fresh = self._fresh_round()
        if fresh and (fresh["topic"] != topic or fresh["status"] != "queued"):
            fresh = None
        state = self.store.data.get("_refill", {})
        preferred = fresh and not state.get("pending", {}).get(topic) and fresh.get("url") and not fresh.get("tried_url")
        def mark_turn() -> None:
            state = self.store.data.setdefault("_refill", {})
            state["last_topic"] = topic
            if preferred:
                fresh["tried_url"] = True
            pending = state.get("pending", {}).get(topic)
            if pending:
                # После временной ошибки даём очередь другим темам.
                pending["retry_at"] = time.time() + REFILL_RETRY_SECONDS

        await self._commit(mark_turn)
        state = self.store.data["_refill"]

        phase = "author"
        async def complete(system: str, user: str) -> str:
            # Заказанную игроком задачу проверяем с обычным приоритетом обращения.
            background = not (fresh and phase == "review")
            reply = await chat.client.complete(system, user, economy=background, reserve_attempt=self.reserve_attempt)
            if fresh:
                log.info("Свежая викторина %s: этап=%s модель=%s источник=%s", fresh["id"], phase,
                         reply.model, document.url)
            return reply.text

        seen_urls = {card.source[1] for card in catalog}
        pending = state.get("pending", {}).get(topic)
        document = None
        candidate = None
        if pending:
            next_cursor = pending["next_cursor"]
            if time.time() - pending["created_at"] < REFILL_DRAFT_LIFETIME and pending["url"] not in seen_urls:
                async with netroute.session() as session:
                    try:
                        document = await quiz_sources.read_document(session, topic, pending["url"])
                    except quiz_sources.PageGone:
                        pass  # Издатель удалил статью. Освобождаем место для следующей.
                    else:
                        if document is None:
                            return
                        digest = hashlib.sha256(document.text.encode()).hexdigest()
                        if document.url != pending["url"] or digest != pending["digest"]:
                            document = None
        else:
            cursor = state.get("cursors", {}).get(topic)
            async with netroute.session() as session:
                if preferred:
                    next_cursor = cursor
                    if fresh["url"] not in seen_urls:
                        try:
                            document = await quiz_sources.read_document(session, topic, fresh["url"])
                        except quiz_sources.PageGone:
                            pass
                        if document and fresh["url"] != document.url:
                            document = None
                else:
                    document, next_cursor = await quiz_sources.next_document(session, topic, cursor, seen_urls)
            if document is not None and document.url not in seen_urls:
                draft = await quiz_refill.make_draft(topic, document, catalog, complete)
                if draft:
                    pending = {"url": document.url, "digest": hashlib.sha256(document.text.encode()).hexdigest(),
                               "draft": draft, "next_cursor": next_cursor, "created_at": time.time()}
                    await self._commit(lambda: state.setdefault("pending", {}).update({topic: pending}))
                    if self._budget()[1] >= config.QUIZ_REFILL_DAILY_LIMIT:
                        return
        if document is not None and pending:
            phase = "review"
            candidate = await quiz_refill.review_draft(topic, document, pending["draft"], self._catalog(), complete)

        def save_result() -> bool:
            # Только завершённая обработка статьи передвигает курсор.
            state.setdefault("cursors", {})[topic] = next_cursor
            state.get("pending", {}).pop(topic, None)
            if candidate is not None and candidate.topic == topic and candidate.source[1] == document.url:
                current = self._catalog()
                if (all(card.source[1] != candidate.source[1] for card in current)
                        and not quiz_refill.is_duplicate(candidate, current)):
                    state.setdefault("cards", []).append(asdict(candidate))
                    if (fresh and (not fresh.get("url") or fresh.get("tried_url"))
                            and candidate.history_key not in self._guild(fresh["guild"]).get("recent", [])):
                        fresh.update(status="ready", key=candidate.history_key, source=candidate.source[1])
                    return True
            return False

        if await self._commit(save_result):
            log.info("В каталог викторины добавлена карточка по теме %s", topic)

    @refill_loop.before_loop
    async def _before_refill(self) -> None:
        await self.bot.wait_until_ready()

    # --- ход викторины ----------------------------------------------------------

    def _guild(self, guild_id: int) -> dict:
        guild = self.store.data.setdefault(str(guild_id), {})
        guild.setdefault("scores", {})
        return guild

    def channel_for(self, guild: discord.Guild):
        if config.QUIZ_CHANNEL_ID:
            channel = self.bot.get_channel(config.QUIZ_CHANNEL_ID)
            if channel is not None and getattr(channel, "guild", None) == guild:
                return channel
        stats = self.bot.get_cog("Stats")
        return stats.announce_channel(guild.id) if stats is not None else None

    @tasks.loop(minutes=5)
    async def loop(self) -> None:
        now = time.time()
        hour = datetime.now(config.TIMEZONE).hour
        if not in_hours(hour, config.QUIZ_HOURS):
            return
        for guild in self.bot.guilds:
            data = self._guild(guild.id)
            if now - data.get("last_at", 0) < config.QUIZ_MINUTES * 60:
                continue
            channel = self.channel_for(guild)
            if channel is None or channel.id in self.active:
                continue
            # В пустой канал не пишем: викторина — для живой компании.
            if now - self.activity.get(channel.id, 0) > config.QUIZ_ACTIVE_MINUTES * 60:
                continue
            await self.ask(channel)

    @loop.before_loop
    async def _before_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def ask(self, channel, topic: str = "mixed", *, fresh_id: str | None = None) -> bool | None:
        # Отправка сообщения в Discord может не завершиться до второго /quiz.
        if self.closing or channel.id in self.asking or channel.id in self.active:
            return False
        task = asyncio.create_task(self._ask(channel, topic, fresh_id=fresh_id))
        self.asking[channel.id] = task
        try:
            return await task
        finally:
            self.asking.pop(channel.id, None)

    async def _ask(self, channel, topic: str, *, fresh_id: str | None = None) -> bool | None:
        self.last_request[channel.guild.id] = time.time()
        async with self.selection_lock:
            guild = self._guild(channel.guild.id)
            history = dict.fromkeys(guild.get("recent", []))
            fresh = self._fresh_round()
            reserved = fresh and fresh["status"] == "ready" and fresh["guild"] == channel.guild.id
            if fresh_id is not None:
                if not reserved or fresh["id"] != fresh_id or fresh["channel"] != channel.id:
                    return False
                question = next((q for q in self._extra_cards() if q.history_key == fresh.get("key")), None)
            else:
                exclusions = [*history, fresh["key"]] if reserved and fresh.get("key") else list(history)
                question = await self.make_question(topic, exclusions)
            if question is None or question.history_key in history:
                if fresh_id:
                    def requeue():
                        fresh.pop("key", None)
                        fresh.pop("source", None)
                        fresh["status"] = "queued"
                    await self._commit(requeue)
                return None
            # Discord может принять сообщение до обрыва соединения. Сначала фиксируем выдачу.
            def reserve() -> None:
                guild["recent"] = [*history, question.history_key]
                if fresh_id:
                    fresh["status"] = "sending"
            await self._commit(reserve)
        embed = discord.Embed(
            title=f"🧠 Викторина · {quiz.TOPICS[question.topic]}",
            description=f"{question.text}\n-# Пиши ответ в чат — у вас {config.QUIZ_ANSWER_SECONDS} секунд!",
            color=NEUTRAL,
        )
        # Отказ в доступе не должен сдвигать расписание. Для успешной/неясной
        # отправки обновляем время монотонно даже при ответах каналов вразнобой.
        attempted_at = time.time()
        def record_attempt() -> None:
            guild["last_at"] = max(attempted_at, guild.get("last_at", 0))

        try:
            message = await channel.send(embed=embed)
        except (discord.Forbidden, discord.NotFound):
            async with self.selection_lock:
                def release():
                    guild["recent"].remove(question.history_key)
                    if fresh_id:
                        fresh["status"] = "denied"
                await self._commit(release)
            log.warning("Discord отклонил вопрос викторины в #%s", channel)
            return False
        except SEND_ERRORS:
            def uncertain():
                record_attempt()
                if fresh_id:
                    fresh["status"] = "uncertain"
            await self._commit(uncertain)
            log.warning("Не удалось задать вопрос викторины в #%s", channel)
            return False
        active = Active(question, time.time())
        self.active[channel.id] = active
        active.task = asyncio.create_task(self._timer(channel, active))
        self.timers.add(active.task)
        active.task.add_done_callback(self.timers.discard)
        def confirmed():
            record_attempt()
            if fresh_id:
                fresh.update(status="sent", message_id=message.id)
        await self._commit(confirmed)
        if fresh_id:
            log.info("Свежая викторина %s: отправлена, message_id=%s %s", fresh_id, message.id, message.jump_url)
        log.info("Викторина в #%s: тема %s", channel, question.topic)
        return True

    async def _timer(self, channel, active: Active) -> None:
        await asyncio.sleep(config.QUIZ_ANSWER_SECONDS / 2)
        if self.active.get(channel.id) is not active:
            return
        try:
            await channel.send(f"💡 Подсказка: `{active.question.hint}`")
        except SEND_ERRORS:
            log.warning("Не удалось подтвердить отправку подсказки в #%s", channel)

        await asyncio.sleep(config.QUIZ_ANSWER_SECONDS / 2)
        if self.active.get(channel.id) is not active:
            return
        self.active.pop(channel.id)
        if active.quip_task:
            active.quip_task.cancel()
        question = active.question
        try:
            await channel.send(with_fact(random.choice(TIMEOUT_LINES).format(answer=question.answer), question),
                               allowed_mentions=discord.AllowedMentions.none())
        except SEND_ERRORS:
            log.warning("Не удалось подтвердить отправку итога викторины в #%s", channel)
            return
        if active.quip_considered:
            await self.store.save()
        try:
            await self._quiz_meme(channel, question, None)
        except discord.HTTPException:
            pass

    async def _quiz_meme(self, channel, question: quiz.Question, winner_id: int | None) -> None:
        memes = self.bot.get_cog("Memes") if self.bot else None
        if memes is not None:
            chat = self.bot.get_cog("Chat")
            if winner_id is not None and chat is not None and chat.opted_out(winner_id):
                return
            await memes.maybe_quiz_meme(channel, topic=question.topic, answer=question.answer, winner_id=winner_id)

    def _consider_quip(self, message, active: Active, guess: str) -> None:
        if active.quip_considered:
            return
        line = active.question.wrong_reaction(guess)
        if not line:
            return
        chat = self.bot.get_cog("Chat")
        if chat is None or chat.opted_out(message.author.id):
            return
        guild = self._guild(message.guild.id)
        history = guild.get("recent_quips", [])
        if line in history:
            return
        active.quip_considered = True
        if random.random() >= QUIP_CHANCE:
            return
        guild["recent_quips"] = (history + [line])[-QUIP_HISTORY:]
        active.quip_task = asyncio.create_task(self._send_quip(message, active, line))
        self.timers.add(active.quip_task)
        active.quip_task.add_done_callback(self.timers.discard)

    async def _send_quip(self, message, active: Active, line: str) -> None:
        if self.active.get(message.channel.id) is not active:
            return
        try:
            await message.reply(line, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError):
            pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        self.activity[message.channel.id] = time.time()
        active = self.active.get(message.channel.id)
        if active is None:
            return
        raw = message.content.strip()
        guess, marked = GUESS_PREFIX.subn("", raw, count=1)
        if not active.question.accepts(guess):
            if marked or raw.endswith("!"):
                self._consider_quip(message, active, guess)
            return
        self.active.pop(message.channel.id, None)
        if active.task:
            active.task.cancel()
        if active.quip_task:
            active.quip_task.cancel()
        stats = self.bot.get_cog("Stats")
        coins = config.QUIZ_COINS if stats is not None else 0
        stores = [self.store, stats.wallets.store] if coins else [self.store]
        async with async_transaction(*stores):
            scores = self._guild(message.guild.id)["scores"]
            user = str(message.author.id)
            total = scores[user] = scores.get(user, 0) + 1
            if coins:
                stats.wallets.add(message.guild.id, message.author.id, coins)
        question = active.question
        line = random.choice(CORRECT_LINES).format(who=player_name(message.author), answer=question.answer)
        reward = f"+1 очко · всего {total}" + (f" · +{coins} 🪙" if coins else "")
        try:
            await message.reply(f"{with_fact(line, question)}\n{reward}", mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            return
        await self._quiz_meme(message.channel, question, message.author.id)

    # --- команды ------------------------------------------------------------------

    @app_commands.command(name="quiz", description="Задать вопрос викторины и при желании выбрать тему")
    @app_commands.rename(topic="тема", fresh="из_источника")
    @app_commands.describe(topic="Без выбора темы вопросы будут чередоваться",
                           fresh="Подготовить новый вопрос по статье (управление сервером)")
    @app_commands.choices(topic=[app_commands.Choice(name=label, value=value)
                                 for value, label in {"mixed": "Все темы", **quiz.TOPICS}.items()])
    @app_commands.guild_only()
    async def quiz_now(self, interaction: discord.Interaction, topic: str = "mixed", fresh: bool = False) -> None:
        channel_id = interaction.channel_id
        if fresh:
            if not interaction.user.guild_permissions.manage_guild:
                await respond(interaction, "Для запроса к редактору нужно право управления сервером.")
                return
            channel = self.channel_for(interaction.guild)
            if channel is None or channel.id != channel_id:
                await respond(interaction, "Запусти эту команду в настроенном канале викторины.")
                return
            chat = self.bot.get_cog("Chat")
            if not config.QUIZ_REFILL_DAILY_LIMIT or chat is None or not chat.client.enabled:
                await respond(interaction, "Пополнение банка сейчас выключено.")
                return
            await interaction.response.defer(ephemeral=True)
            selected = topic if topic in quiz.TOPICS else random.choice(list(quiz.TOPICS))
            result = await self._queue_fresh(uuid4().hex, channel, selected)
            text = (f"Готовлю вопрос по теме «{quiz.TOPICS[selected]}». Опубликую после проверки."
                    if result == "queued" else "Уже готовлю новый вопрос.")
            await interaction.followup.send(text, ephemeral=True)
            return
        if channel_id in self.active or channel_id in self.asking:
            await respond(interaction, "Вопрос уже висит — отвечайте в чат!")
            return
        wait = MANUAL_COOLDOWN - (time.time() - self.last_manual.get(channel_id, 0))
        if wait > 0:
            await respond(interaction, f"Дай передохнуть~ Следующий вопрос можно <t:{int(time.time() + wait)}:R>.")
            return
        reserved_at = time.time()
        self.last_manual[channel_id] = reserved_at
        sent = False
        try:
            await interaction.response.send_message("Загадываю… 🤔", ephemeral=True)
            sent = await self.ask(interaction.channel, topic)
        finally:
            if not sent and self.last_manual.get(channel_id) == reserved_at:
                self.last_manual.pop(channel_id, None)
        if sent is None:
            label = f"по теме «{quiz.TOPICS[topic]}»" if topic in quiz.TOPICS else "по всем темам"
            await interaction.followup.send(f"На этом сервере закончились новые вопросы {label}.", ephemeral=True)
        elif not sent:
            await interaction.followup.send(
                "Не получилось задать вопрос. Проверьте, могу ли я писать в этот канал.",
                ephemeral=True,
            )

    @app_commands.command(name="quiz-top", description="Лучшие знатоки викторины")
    @app_commands.guild_only()
    async def quiz_top(self, interaction: discord.Interaction) -> None:
        scores = self._guild(interaction.guild.id)["scores"]
        if not scores:
            await respond(interaction, "Никто ещё ничего не угадал — /quiz, и вперёд!")
            return
        ranked = sorted(scores.items(), key=lambda item: -item[1])[:10]
        lines = []
        for index, (user_id, points) in enumerate(ranked, start=1):
            member = interaction.guild.get_member(int(user_id))
            lines.append(f"`{index}.` **{player_name(member) if member else f'<@{user_id}>'}** — {points}")
        embed = discord.Embed(title="🧠 Знатоки викторины", description="\n".join(lines), color=NEUTRAL)
        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Quiz(bot))
