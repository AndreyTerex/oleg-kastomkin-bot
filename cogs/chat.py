"""Олег в чате: отвечает, когда зовут, иногда сам встревает в разговор и подкалывает.

Когда говорит:
- всегда, если его тегнули, ответили на его сообщение или написали «Олег»;
- изредка сам — только в болтливых каналах и только в живой беседе (несколько человек
  пишут прямо сейчас), не чаще раза в 12 минут;
- ставит реакции-эмодзи на «фид», «тильт», «гг» и т. п. — без обращения к модели.

Что видит модель: последние сообщения канала, линии собеседников из панели ролей,
ближайший сбор (если о нём говорят) и то, что Олега просили запомнить о собеседниках.
Сообщения тех, кто попросил их не трогать, в модель не уходят и о них ничего не запоминается.

Кроме болтовни Олег по просьбе в чате:
- запоминает и забывает факты о людях («Олег, запомни его, пусть он будет как Бэнни»);
- выдаёт и снимает роли («Олег, дай мне мид») — это решает код, а не нейросеть, см. role_requests.py.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

import config
import feedback
import health
import persona
from cogs.lobby import KIND_SCRIM, KIND_TITLES
from lobby_state import RosterError
import llm_actions
import lobby_requests
import reply_quality
import role_requests
import roleplay
import sweat
from llm import AMBIENT, DIRECT, REQUEST, LLMClient, LLMUnavailable, build_providers
from memory import Memory
from shared_state import SharedStateError
from storage import JsonStore, async_transaction
from utils import member_lanes, respond

log = logging.getLogger("scrimbot.chat")

DISCORD_REQUEST_ERRORS = (discord.HTTPException, aiohttp.ClientError, ConnectionError, asyncio.TimeoutError)

MODE_CHATTY = "chatty"
MODE_CALLED = "called"
MODE_OFF = "off"
MODE_TITLES = {
    MODE_CHATTY: "болтливый — отвечает и сам встревает",
    MODE_CALLED: "отвечает, только когда зовут",
    MODE_OFF: "выключен",
}
# Где Олег болтлив с самого начала; в остальных каналах — только когда зовут.
DEFAULT_CHATTY_CHANNELS = ("основной-флуд", "олежа-кастомкин")

NAME = re.compile(r"(?<![\w-])(олег|олеж|кастомкин)\w*", re.IGNORECASE)

HISTORY_LIMIT = 30
HISTORY_TIMEOUT = 1.0
HISTORY_MAX_AGE = timedelta(hours=6)
LINE_LIMIT = 300
# Длинный ответ режется до одной-двух фраз: у модели лучшая мысль обычно в начале, дальше вода.
REPLY_SOFT_LIMIT = 200
REPLY_LIMIT = 300
# На настоящий вопрос ответ может быть длиннее — два-три предложения по делу.
HELP_SOFT_LIMIT = 650
HELP_LIMIT = 900

# Настоящий вопрос к Олегу: тогда сначала точный ответ, а шутка — потом.
HELP_QUESTION = re.compile(
    r"\?|(?<!\w)(как|что|чем|почему|зачем|сколько|когда|кто|где|куда|какой|какая|какое|какие|каким|чей|"
    r"можно ли|посоветуй|подскажи|объясни|расскажи|помоги|напомни|покажи|what|how)(?!\w)",
    re.IGNORECASE,
)
# Так пост /leaderboard выглядит в истории чата для модели (см. describe).
LEADERBOARD_POST = "Таблица лидеров"
STATS_TOPIC = re.compile(
    r"винрейт|лидерборд|лидеров|/stats\b|стат[уыа]?\b|(?:мо[яию]|его|твоя) статистик|статистик\w* (?:игр|игрок|каток)|"
    r"турнирн\w* таблиц|табличк|\b(?:elo|эло|mvp|мвп)\b|(?:у меня|мо[её]|я на каком) мест|кто (?:сильнее|лидирует)",
    re.IGNORECASE,
)
# Вопрос про то, кто на какой линии, а не про игру на линии («как стоять на миде»).
LANES_TOPIC = re.compile(
    r"кто\b.{0,25}(топ|лес|джанг|мид|адк|стрел|сапп?орт|сапп?\b|лини)|какие (линии|роли)|отметил", re.IGNORECASE
)
# Не больше стольких ответов за окно в одном канале — иначе Олег перетягивает весь чат на себя.
BURST_LIMIT = 6
BURST_WINDOW = 2 * 60

# О сборе Олег узнаёт, только когда о нём говорят, — иначе суёт «19:00» в каждую реплику.
LOBBY_TOPIC = re.compile(
    r"кастом|\bсбор(?:ы|а|е|у|ом)?\b|катк|запис(?:аться|ался|ал[аи]|ан|ывать)|кто (играет|в игру)|"
    r"состав команд|драфт|капитан|\baram\b|\bарам\b|\bflex\b|\bфлекс\b|\bбан(?:ы|ов|ить)?\b|забан|"
    r"\bпик(?:и|ать|нуть|ов)?\b|раздач|чемпион|чамп|контрпик|соперник|синяя сторона|красная сторона",
    re.IGNORECASE,
)
# Просьбы помолчать обычными словами работают как /oleg-quiet.
QUIET_REQUEST = re.compile(
    r"замолч|помолч|будь тих|затк|не отвечай|никому не отвечать|отстань|хватит (болтать|писать|отвечать)|не пиши",
    re.IGNORECASE,
)
QUIET_DEFAULT_MINUTES = 30
# Сколько секунд после отправки исправленное сообщение с просьбой про роль ещё выполняется.
EDIT_WINDOW = 120
# «Олег, говори» снимает молчание — но только если он сейчас действительно замьючен.
UNQUIET_REQUEST = re.compile(
    r"размь?ют|размут|можешь говорить|(?<!\w)говори(?!\w)|хватит молчать|отомри|вернись",
    re.IGNORECASE,
)

REMEMBER = re.compile(r"(?<!\w)запомни", re.IGNORECASE)
FORGET = re.compile(r"(?<!\w)забудь", re.IGNORECASE)

MEMORY_SYSTEM = (
    "Ты помогаешь боту Олегу вести записную книжку о людях из чата. По переписке пойми, что именно его "
    "попросили запомнить в последнем сообщении и о ком это. Ответь строго одним JSON-объектом без пояснений: "
    '{"about": "<ник человека ровно как в чате, или null, если это про весь сервер>", '
    '"fact": "<суть коротко, до 100 символов, без имени самого человека, утверждением, а не просьбой: не «пусть будет как Бэнни», а «наш Бэнни»>"}. '
    'Если запомнить нечего, ответь {"fact": null}.'
)

# Если Олега звали, пока он думал над другим ответом, он ответит на эти зовы по очереди, если они не старше этого.
PENDING_MAX_AGE = 180
PENDING_LIMIT = 5
# «Олег» отдельным сообщением, а вопрос следом: ждём продолжение от того же человека столько секунд.
FOLLOWUP_WAIT = 6
# Сколько ждать ответа тегом на «Кого именно?» по просьбе про состав.
LOBBY_CLARIFY_SECONDS = 3 * 60
CLARIFY_LINE = "Кого именно? Ответь @упоминанием игрока — сразу перенесу."
# Сколько символов кроме имени должно быть, чтобы считать сообщение не просто зовом.
BARE_CALL_MAX = 3
# Нейросети временно не ответили на прямой зов — ещё одна попытка через столько секунд.
RETRY_AFTER_FAILURE = 12

INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u206f\ufeff]")
# Корейские буквы и иероглифы: модели иногда вставляют «탑» вместо «топ» или 艸 в смайлик.
FOREIGN_SCRIPT = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af\u3400-\u4dbf\u4e00-\u9fff]")
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")

# Как Олег подписан в переданной модели истории чата: так он узнаёт свои прошлые реплики.
OWN_NAME = "Олег (ты)"
# Паузу в разговоре длиннее этой модель видит отдельной строкой.
PAUSE_VISIBLE = timedelta(minutes=30)

# Чуть ниже единицы: при 1.0 бесплатные модели чаще уносит в бессвязные метафоры.
REPLY_TEMPERATURE = 0.85

# Статистику каток Олег упоминает, только когда катка набралось хотя бы столько.
STATS_MIN_GAMES = 3

# Прожарка: сколько сообщений канала просмотреть, сколько реплик человека взять и какой длины ответ.
ROAST_HISTORY_SCAN = 150
ROAST_QUOTES = 8
ROAST_SOFT_LIMIT = 420
ROAST_LIMIT = 600

# Олег встревает в живой разговор сам, но в меру: не чаще раза в несколько минут и не всегда.
SPONTANEOUS_COOLDOWN = 5 * 60
SPONTANEOUS_CHANCE = 0.1
SPONTANEOUS_TOPIC_BONUS = 2.5
ACTIVITY_WINDOW = 10 * 60
ACTIVITY_MIN_MESSAGES = 4
ACTIVITY_MIN_PEOPLE = 2

REACTION_CHANCE = 0.3
REACTION_COOLDOWN = 3 * 60

WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
MSK = timezone(timedelta(hours=3))


@dataclass
class ChannelState:
    outage_notice_until: float = 0
    activity: deque = field(default_factory=lambda: deque(maxlen=50))
    last_spoke: float = 0.0
    last_reaction: float = 0.0
    last_tail: str = ""
    last_mood: str = ""
    last_tactic: str = ""
    burst_notice_at: float = 0.0
    busy: bool = False
    # Каждый отдельный зов ждёт своей очереди.
    pending: deque = field(default_factory=lambda: deque(maxlen=PENDING_LIMIT))
    current_id: int | None = None
    handling: set[int] = field(default_factory=set)
    recent_calls: deque = field(default_factory=lambda: deque(maxlen=50))
    waiting_for_question: dict[int, asyncio.Event] = field(default_factory=dict)
    answers: deque = field(default_factory=lambda: deque(maxlen=BURST_LIMIT))
    # Переписка до текущего вопроса (строки «ник: текст») — для проверки ответа (reply_quality).
    history_lines: list[str] = field(default_factory=list)


class Chat(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.usage = JsonStore(Path(config.DATA_DIR) / "llm_usage.json")
        self.client = LLMClient(build_providers(), self.usage)
        self.store = JsonStore(Path(config.DATA_DIR) / "oleg.json")
        self.memory = Memory(Path(config.DATA_DIR) / "memory.json")
        self.channels: dict[int, ChannelState] = {}
        self.sleep_until = 0.0
        self.sleep_announced = False
        self.empty_in_row = 0

    async def cog_load(self) -> None:
        self.store.load()
        self.usage.load()
        self.memory.load()
        if "vercel" in config.LLM_ORDER and config.AI_GATEWAY_API_KEY and not any(p.name == "vercel" for p in self.client.providers):
            log.warning("Vercel пропущен: проверьте, что AI_GATEWAY_API_KEY выдан Vercel и отличается от токена Cloudflare.")
        if self.client.enabled:
            log.info("Олег болтает через: %s", ", ".join(p.label for p in self.client.providers))
        else:
            log.info("Провайдеры чата не настроены. Команды и кнопки Олега доступны.")

    async def cog_unload(self) -> None:
        await self.client.close()

    # --- настройки ------------------------------------------------------

    def mode_for(self, channel: discord.abc.GuildChannel) -> str:
        stored = self.store.data.get("modes", {}).get(str(channel.id))
        if stored in MODE_TITLES:
            return stored
        return MODE_CHATTY if getattr(channel, "name", "") in DEFAULT_CHATTY_CHANNELS else MODE_CALLED

    def is_quiet(self, channel_id: int) -> bool:
        return self.store.data.get("quiet_until", {}).get(str(channel_id), 0) > time.time()

    def opted_out(self, user_id: int) -> bool:
        return user_id in self.store.data.get("optout", [])

    def sweat_note(self, user_id: int, record) -> str:
        """Пометка «потный» / «заечка» к статистике; тех, кто попросил не подкалывать, не помечаем."""
        store = getattr(self, "store", None)
        optout = store.data.get("optout", []) if store is not None else []
        return "" if user_id in optout else sweat.context_note(record)

    def state(self, channel_id: int) -> ChannelState:
        return self.channels.setdefault(channel_id, ChannelState())

    # --- когда говорить ---------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if self.mode_for(message.channel) == MODE_OFF:
            if NAME.search(message.content or ""):
                log.info("Олега позвали в #%s, но там он выключен (/oleg-mode)", message.channel)
            return

        state = self.state(message.channel.id)
        if (message.id in state.handling or message.id in state.recent_calls or message.id == state.current_id
                or any(question.id == message.id for question in state.pending)):
            return
        state.handling.add(message.id)
        try:
            await self.handle_message(message, state)
        finally:
            state.handling.discard(message.id)

    async def handle_message(self, message: discord.Message, state: ChannelState) -> None:
        self.check_content_access(message)
        reference = message.reference
        if (reference and getattr(reference, "message_id", None) and reference.resolved is None
                and reference.channel_id == message.channel.id and message.type == discord.MessageType.reply):
            reference.resolved = getattr(reference, "cached_message", None)
            if reference.resolved is None:
                try:
                    reference.resolved = await message.channel.fetch_message(reference.message_id)
                except DISCORD_REQUEST_ERRORS:
                    log.debug("Исходная реплика %s недоступна", reference.message_id)

        if await self.finish_lobby_request(message):
            return
        called = self.is_called(message)
        waiting = state.waiting_for_question.pop(message.author.id, None) if called or reference is None else None
        if waiting is not None:
            waiting.set()
            called = True
        if called:
            state.recent_calls.append(message.id)
            # Прямые просьбы работают, даже когда Олега попросили помолчать.
            if self.is_quiet(message.channel.id) and UNQUIET_REQUEST.search(message.content):
                await self.go_loud(message)
                return
            if QUIET_REQUEST.search(message.content):
                await self.go_quiet(message)
                return
            if await self.handle_roleplay(message):
                return
            if await self.handle_roles(message):
                return
            if await self.handle_lobby(message):
                return
            if await self.handle_memory(message):
                return

        memes = self.bot.get_cog("Memes")
        if memes is not None and await memes.maybe_chat_meme(message, called=called):
            return
        if not self.client.enabled or self.is_quiet(message.channel.id):
            if called:
                log.info("Олега позвали в #%s, но он молчит (%s)", message.channel,
                         "нет ключей нейросетей" if not self.client.enabled else "/oleg-quiet")
            return
        mode = self.mode_for(message.channel)
        state.activity.append((time.time(), message.author.id))

        if called:
            # Следующее сообщение проходит обычный разбор, в том числе просьбы про роли и состав.
            if (waiting is None and message.reference is None and is_bare_call(message.content)
                    and len(state.waiting_for_question) < PENDING_LIMIT):
                signal = asyncio.Event()
                state.waiting_for_question[message.author.id] = signal
                try:
                    await asyncio.wait_for(signal.wait(), timeout=FOLLOWUP_WAIT)
                    return
                except asyncio.TimeoutError:
                    if self.mode_for(message.channel) == MODE_OFF or self.is_quiet(message.channel.id):
                        return
                finally:
                    if state.waiting_for_question.get(message.author.id) is signal:
                        del state.waiting_for_question[message.author.id]
            await self.answer(message, called=True)
            return
        if mode != MODE_CHATTY or self.opted_out(message.author.id):
            return
        if await self.maybe_react(message, state):
            return
        if self.should_chime_in(message, state):
            await self.answer(message, called=False)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        """Просьбу про роль часто пишут с опечаткой и тут же исправляют — исправленную тоже выполняем."""
        if after.author.bot or after.guild is None or before.content == after.content:
            return
        # Исправили вопрос, пока он ждёт в очереди, — ответим на исправленный.
        state = self.channels.get(after.channel.id)
        if state is not None:
            for index, queued in enumerate(state.pending):
                if queued.id == after.id:
                    state.pending[index] = after
        if (discord.utils.utcnow() - after.created_at).total_seconds() > EDIT_WINDOW:
            return
        if self.mode_for(after.channel) == MODE_OFF or not self.is_called(after):
            return
        # Если и до правки это была просьба про роль — она уже выполнена, второй раз не нужно.
        if role_requests.parse(before, self.bot.user) is None and role_requests.parse(after, self.bot.user):
            await self.handle_roles(after)

    def check_content_access(self, message: discord.Message) -> None:
        """Без Message Content Intent Discord присылает сообщения без текста — Олег слепнет молча.

        Несколько пустых сообщений подряд почти наверняка значат, что интент выключили в портале.
        """
        empty = not (message.content or message.attachments or message.stickers or message.embeds)
        self.empty_in_row = self.empty_in_row + 1 if empty else 0
        if self.empty_in_row == 5:
            log.warning(
                "Сообщения приходят без текста — похоже, в Developer Portal выключен Message Content "
                "Intent. Олег не видит чат: включите интент и перезапустите бота."
            )

    async def go_quiet(self, message: discord.Message) -> None:
        """«Олег, помолчи часик» — то же, что /oleg-quiet, только словами."""
        minutes = 60 if re.search(r"час", message.content, re.IGNORECASE) else QUIET_DEFAULT_MINUTES
        self.store.data.setdefault("quiet_until", {})[str(message.channel.id)] = time.time() + minutes * 60
        await self.store.save()
        try:
            await message.reply(
                random.choice(persona.QUIET_LINES).format(minutes=minutes),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("Не удалось ответить на просьбу помолчать")
        log.info("Олега попросили помолчать в #%s на %d мин", message.channel, minutes)

    async def go_loud(self, message: discord.Message) -> None:
        """«Олег, говори» — снимает молчание в канале, то же, что /oleg-unmute."""
        self.store.data.setdefault("quiet_until", {}).pop(str(message.channel.id), None)
        await self.store.save()
        await self.say(message, random.choice(persona.UNQUIET_LINES))
        log.info("Олега размьютили в #%s", message.channel)

    def is_called(self, message: discord.Message) -> bool:
        me = self.bot.user
        if me in message.mentions:
            return True
        # Ответ на сообщение Олега. У удалённого исходного сообщения автора нет — тогда это не зов.
        quoted = quoted_message(message)
        if quoted is not None and quoted.author.id == me.id:
            return True
        return bool(NAME.search(message.content))

    def should_chime_in(self, message: discord.Message, state: ChannelState) -> bool:
        now = time.time()
        if now - state.last_spoke < SPONTANEOUS_COOLDOWN:
            return False
        recent = [(ts, author) for ts, author in state.activity if now - ts < ACTIVITY_WINDOW]
        if len(recent) < ACTIVITY_MIN_MESSAGES or len({author for _, author in recent}) < ACTIVITY_MIN_PEOPLE:
            return False
        chance = SPONTANEOUS_CHANCE
        if persona.TOPIC.search(message.content):
            chance *= SPONTANEOUS_TOPIC_BONUS
        return random.random() < chance

    async def maybe_react(self, message: discord.Message, state: ChannelState) -> bool:
        now = time.time()
        if now - state.last_reaction < REACTION_COOLDOWN:
            return False
        for pattern, emojis in persona.REACTIONS:
            if pattern.search(message.content):
                if random.random() >= REACTION_CHANCE:
                    return False
                state.last_reaction = now
                await self.react(message, random.choice(emojis))
                return True
        return False

    async def unreact(self, message: discord.Message, emoji: str) -> None:
        try:
            await message.remove_reaction(emoji, self.bot.user)
        except discord.HTTPException:
            pass

    async def reply_or_send(self, message: discord.Message, text: str) -> discord.Message:
        """Ответ на сообщение; если его успели удалить — просто в канал, с именем спросившего."""
        try:
            return await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            return await message.channel.send(
                f"{one_line(message.author.display_name)}, {text}", allowed_mentions=discord.AllowedMentions.none()
            )

    @staticmethod
    async def react(message: discord.Message, emoji: str) -> None:
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            log.debug("Не удалось поставить реакцию %s", emoji)

    # --- ответ -------------------------------------------------------------

    async def answer(self, message: discord.Message, *, called: bool, queued: bool = False) -> None:
        state = self.state(message.channel.id)
        if state.busy:
            if called:
                if len(state.pending) >= PENDING_LIMIT:
                    try:
                        await self.reply_or_send(message, "Очередь полная. Спроси меня ещё раз чуть позже.")
                    except DISCORD_REQUEST_ERRORS:
                        log.exception("Не удалось сообщить о полной очереди")
                else:
                    state.pending.append(message)
            return
        state.busy = True
        try:
            current = message
            while True:
                state.current_id = current.id
                try:
                    if queued and (self.mode_for(current.channel) == MODE_OFF or self.is_quiet(current.channel.id)):
                        pass
                    elif queued and (discord.utils.utcnow() - current.created_at).total_seconds() > PENDING_MAX_AGE:
                        await self.reply_or_send(current, "Долго держал вопрос в очереди. Если ещё актуально, повтори?")
                    else:
                        await self.answer_once(current, called=called, queued=queued)
                except DISCORD_REQUEST_ERRORS:
                    log.exception("Не удалось отправить ответ Олега")
                if not state.pending:
                    break
                current = state.pending.popleft()
                called, queued = True, True
        finally:
            state.current_id = None
            state.busy = False

    async def answer_once(self, message: discord.Message, *, called: bool, queued: bool) -> None:
        """Один ответ. Очередь и флаг «думает» — в answer()."""
        state = self.state(message.channel.id)
        now = time.time()
        help_mode = called and is_help_question(message.content)
        # Где писать нельзя, туда и не сочиняем — иначе лимит Groq уйдёт впустую.
        if not message.channel.permissions_for(message.guild.me).send_messages:
            if called:
                log.info("Олега позвали в #%s, но у него нет права писать там", message.channel)
            return
        if now < self.sleep_until:
            if called:
                await self.react(message, "😴")
            return
        # Настоящие вопросы лимит болтовни не останавливает — только трёп.
        if not help_mode and len(state.answers) >= BURST_LIMIT and now - state.answers[0] < BURST_WINDOW:
            # Уже наговорился в этом канале — пусть люди пообщаются без него. Но молчит не беззвучно:
            # на первый зов в паузе объясняет, на остальные ставит реакцию.
            if called:
                if state.burst_notice_at < state.answers[0]:
                    state.burst_notice_at = now
                    await self.say(message, random.choice(persona.BURST_LINES))
                else:
                    await self.react(message, "🤐")
            return
        try:
            # Настроение может продолжаться; приём меняется, чтобы шутки не шли под копирку.
            # Что заходило этой компании, выпадает чаще (feedback.py), но не всегда — иначе Олег залипнет.
            guild_id = getattr(message.guild, "id", None)
            mood = pick_mood(message.content, state.last_mood, bias=feedback.factors(self.store, guild_id, "mood"))
            state.last_mood = mood[0]
            tactic = pick_tactic(message.content, state.last_tactic,
                                 bias=feedback.factors(self.store, guild_id, "tactic"))
            state.last_tactic = tactic[0]
            prompt, openings = await self.build_prompt(
                message, called=called, mood=mood, tactic=tactic, help_mode=help_mode,
            )
            allow_skip = not called
            limits = {"soft_limit": HELP_SOFT_LIMIT, "hard_limit": HELP_LIMIT} if help_mode else {}
            recent = self.recent_replies
            context = reply_quality.ReplyContext(
                question=message.content or "", author=message.author.display_name,
                history=state.history_lines, called=called, help_mode=help_mode,
            )

            def sensible(variant: str) -> bool:
                reason = reply_quality.problem(variant, context)
                if reason:
                    log.info("Брак ответа в #%s (%s): %s", message.channel, reason, one_line(variant)[:120])
                return reason is None

            def choose(text: str) -> str | None:
                # Обрезанный JSON мог содержать действие. Из него нельзя отправлять реплику об успехе.
                if called and "{" in text and parse_json(text) is None:
                    return None
                variant = pick_variant(text, allow_skip=allow_skip, avoid_openings=openings, accept=sensible)
                if variant and reply_digest(clean_reply(variant, **limits)) in recent:
                    return None
                return variant

            async with typing_if_possible(message.channel):
                generation_started = time.monotonic()
                reply = await self.client.complete(
                    persona.PERSONA, prompt, temperature=REPLY_TEMPERATURE,
                    validate=lambda text: choose(text) is not None or (called and llm_actions.parse(parse_json(text)) is not None),
                    # Сильные модели с маленьким суточным лимитом — прежде всего для настоящих вопросов.
                    priority=DIRECT if help_mode else REQUEST if called else AMBIENT,
                )
                generation_seconds = time.monotonic() - generation_started
            # Модель поняла просьбу, которую пропустил код: выполняет бот, со своими проверками прав.
            data = parse_json(reply.text) if called else None
            action = llm_actions.parse(data)
            if data and data.get("action") is not None and action is None:
                await self.say(message, "Не поняла действие. Укажи, кого и куда, через @упоминание.")
                return
            if action is not None and await self.run_action(message, action):
                state.last_spoke = time.time()
                state.answers.append(state.last_spoke)
                log.info("Олег выполнил по подсказке модели: %s (%s)", action, reply.model)
                return
            selected = choose(reply.text)
            if selected is None and called:
                await self.react(message, "🤔")
                return
            original = clean_reply(selected or "", **limits)
            text, state.last_tail = tidy_tail(original, state.last_tail)
            if not text:
                if allow_skip:
                    # Модель решила промолчать — следующую попытку встрять откладываем, но не на весь кулдаун.
                    state.last_spoke = time.time() - SPONTANEOUS_COOLDOWN / 2
                    log.info("Олег решил не встревать в #%s", message.channel)
                return
            # Reserve before awaiting Discord so simultaneous channels cannot send the same line.
            digest = reply_digest(original)
            recent.append(digest)
            try:
                if called:
                    sent = await self.reply_or_send(message, text)
                else:
                    sent = await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                if digest in recent:
                    recent.remove(digest)
                raise
            state.last_spoke = time.time()
            state.answers.append(state.last_spoke)
            # Обе метки времени берём у Discord. Часы компьютера могут отставать.
            sent_at = getattr(sent, "created_at", None)
            elapsed = (sent_at - message.created_at).total_seconds() if isinstance(sent_at, datetime) else None
            log.info("Олег ответил (%s, %d токенов), генерация %.2f с%s", reply.model, reply.tokens,
                     generation_seconds, f", от сообщения до отправки {elapsed:.2f} с" if elapsed is not None else "")
            # Настроение и приём попадают в запрос, только когда вместо SOCIAL_BEAT стоит MOOD_LINE.
            styled = {"mood": mood[0], "tactic": tactic[0]} if persona.SOCIAL_BEAT not in prompt else {}
            feedback.remember(self.store, guild_id, sent, kind="chat", text=text, channel_id=message.channel.id,
                              topic=feedback.topic_of(message.content), **styled)
            await self.save_reply_history()
        except asyncio.TimeoutError:
            if called:
                health.chat_failure()
                await self.notice_outage(message)
        except LLMUnavailable as error:
            if called:
                health.chat_failure()
            if error.daily:
                self.sleep_until = time.time() + max(error.retry_after, 60)
                if called and not self.sleep_announced:
                    self.sleep_announced = True
                    await message.reply(
                        random.choice(persona.SLEEPY_LINES),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                elif called:
                    await self.react(message, "😴")
            elif called:
                await self.notice_outage(message)
            log.warning("Олег не смог ответить: %s", error)
        except discord.HTTPException:
            log.exception("Не удалось отправить ответ Олега")
        finally:
            if now >= self.sleep_until:
                self.sleep_announced = False

    async def build_prompt(
        self, message: discord.Message, *, called: bool, mood: tuple[str, str] | None = None,
        tactic: tuple[str, str] | None = None,
        help_mode: bool = False,
    ) -> tuple[str, set[str]]:
        """Запрос к модели по секциям и начала последних реплик Олега, которые не стоит повторять."""
        history = await self.fetch_history(message)
        lines, speakers = await self.collect_history(message, history)
        # Сам вопрос — последняя строка переписки; для проверки ответа нужна переписка до него.
        asked = bool(lines) and lines[-1].endswith(f": {describe(message)}")
        self.state(message.channel.id).history_lines = lines[:-1] if asked else list(lines)
        facts = [f"Сейчас {now_msk()}."]
        question = "\n".join(question_lines(message, self.bot.user, self.opted_out)) if called else ""
        subject = question if called else message.content
        about_lobby = bool(LOBBY_TOPIC.search(subject))
        about_stats = bool(STATS_TOPIC.search(subject)) or LEADERBOARD_POST in subject
        people = []
        for member in speakers.values() if about_lobby or about_stats else ():
            lanes = ", ".join(lane.label for lane in member_lanes(member)) or "линии не отмечены"
            line = f"- {one_line(member.display_name)}: {lanes}"
            record = self.player_stats(message.guild.id, member.id)
            if record is not None and record.games >= STATS_MIN_GAMES:
                line += f"; статистика кастомок: {record.describe()}{self.sweat_note(member.id, record)}"
            people.append(line)
        if people:
            facts.append("Кто в разговоре, какие линии отметил и как играет на кастомках:\n" + "\n".join(people))

        memories = []
        for member in speakers.values():
            for fact in self.memory.about(message.guild.id, member.id)[-4:]:
                memories.append(f"- {one_line(member.display_name)}: {fact}")
        for fact in self.memory.general(message.guild.id)[-4:]:
            memories.append(f"- {fact}")

        if about_lobby:
            lobby = self.lobby_summary(message.guild, author_id=message.author.id if called else None)
            if lobby:
                facts.append(lobby)
        # Про статистику спрашивают и без слова «статистика»: «где ещё трое?» под постом таблицы лидеров.
        if help_mode and (about_lobby or about_stats or re.search(r"команд|умеешь|/\w+|бот|викторин", subject, re.I)):
            # На вопросы — знания о боте и сервере, чтобы отвечать фактами, а не догадками.
            facts.append(self.commands_summary(message.guild))
            if about_stats:
                facts.append(self.leaderboard_summary(message.guild))
        if STATS_TOPIC.search(message.content):
            asked = self.asked_stats(message)
            if asked:
                facts.append(asked)
            if LANES_TOPIC.search(message.content):
                facts.append(self.lanes_summary(message.guild))
        optout_names = [
            one_line(member.display_name)
            for user_id in self.store.data.get("optout", [])
            if (member := message.guild.get_member(user_id))
        ]
        if optout_names:
            facts.append("Попросили их не подкалывать: " + ", ".join(optout_names) + ".")

        own = [line.split(": ", 1)[1] for line in lines if is_own_line(line)][-5:]
        openings = {opening(text) for text in own if opening(text)}

        if help_mode:
            task = persona.TASK_HELP.format(name=one_line(message.author.display_name))
        elif called:
            length = persona.LENGTH_SHORT if len(message.content) < 25 else persona.LENGTH_NORMAL
            task = persona.TASK_CALLED.format(name=one_line(message.author.display_name), length=length)
        else:
            task = persona.TASK_CHIME_IN
        task_parts = [task]
        if called and message.reference is None and is_bare_call(message.content):
            # «Олег Олкг Олег» — просто зов, а не вопрос про слово «Олкг».
            task_parts.append(persona.BARE_CALL)
        if openings:
            task_parts.append(persona.AVOID_OPENINGS.format(openings=", ".join(f"«{o}…»" for o in sorted(openings))))
        taste = "" if help_mode else feedback.prompt_hint(self.store, getattr(message.guild, "id", None))
        if taste:
            task_parts.append(taste)
        task_parts.append(persona.REPLY_FORMAT)
        if called:
            task_parts.append(persona.ACTIONS)
        else:
            task_parts.append(persona.SKIP_OPTION)
        if mood is not None and (about_lobby or about_stats):
            tactic_name, tactic_description = tactic or ("просто ответить", "ответь по ситуации.")
            task_parts.insert(0, persona.MOOD_LINE.format(
                name=mood[0], description=mood[1], tactic=tactic_name, tactic_description=tactic_description,
            ))
        elif mood is not None:
            task_parts.insert(0, persona.SOCIAL_BEAT)
        role = self.roles().get(message.channel.id)
        if role is not None:
            task_parts.insert(0, persona.ROLE_LINE.format(author=role.author, role=role.text,
                                                          minutes=role.minutes_left()))

        sections = [
            section("context", "\n\n".join(facts)),
            section("memory", "\n".join(memories)) if memories else "",
            section("chat", f"Канал #{message.channel}\n" + "\n".join(lines)),
            section("question", question) if called else "",
            section("task", "\n".join(task_parts)),
        ]
        return "\n\n".join(part for part in sections if part), openings

    async def fetch_history(self, message: discord.Message) -> list[discord.Message]:
        """Последние сообщения канала до вопроса включительно, сверху старые.

        Если Олег отвечает из очереди, сообщения после вопроса не берём: иначе модель отвечает на чужую реплику.
        """
        oldest = discord.utils.utcnow() - HISTORY_MAX_AGE
        try:
            async with asyncio.timeout(HISTORY_TIMEOUT):
                history = [
                    msg async for msg in message.channel.history(
                        limit=HISTORY_LIMIT, after=oldest, before=message, oldest_first=False,
                    )
                ]
            return [*reversed(history), message]
        except (discord.Forbidden, discord.NotFound):
            return [message]
        except (TimeoutError, discord.HTTPException, aiohttp.ClientError, OSError):
            cached = [msg for msg in getattr(self.bot, "cached_messages", ())
                      if msg.channel.id == message.channel.id and msg.id < message.id and msg.created_at > oldest]
            log.debug("История Discord недоступна, использую кеш канала")
            return [*cached[-HISTORY_LIMIT:], message]

    async def collect_history(
        self, message: discord.Message, history: list[discord.Message] | None = None,
    ) -> tuple[list[str], dict[int, discord.Member]]:
        """Последние сообщения канала строками «ник: текст» и кто в них участвует."""
        me = self.bot.user
        if history is None:
            history = await self.fetch_history(message)

        lines: list[str] = []
        speakers: dict[int, discord.Member] = {}
        previous_at = None
        for msg in history:
            # Кто попросил не трогать его, того и не читаем — кроме сообщения, где он сам позвал Олега.
            if self.opted_out(msg.author.id) and msg.id != message.id:
                continue
            if msg.author.id == me.id:
                author = OWN_NAME
            elif msg.author.bot:
                continue
            else:
                author = one_line(msg.author.display_name)
                if isinstance(msg.author, discord.Member):
                    speakers[msg.author.id] = msg.author
            # Паузы видны модели: шутка про разговор трёхчасовой давности звучит невпопад.
            if previous_at is not None and (gap := msg.created_at - previous_at) >= PAUSE_VISIBLE:
                lines.append(f"— прошло {human_gap(gap)} —")
            previous_at = msg.created_at
            target = replied_author(msg, me)
            if target:
                author = f"{author} ↪ {target}"
            lines.append(f"{author}: {describe(msg)}")
        return lines, speakers

    # --- просьбы: роли и память ------------------------------------------

    async def say(self, message: discord.Message, text: str) -> None:
        try:
            await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Не удалось ответить в чат")

    def roles(self) -> roleplay.Roles:
        if not hasattr(self, "_roles"):
            self._roles = roleplay.Roles()
        return self._roles

    async def handle_roleplay(self, message: discord.Message) -> bool:
        """«Олег, отвечай как пират» — временная роль в канале; «Олег, будь собой» — сброс."""
        text = message.content or ""
        for member in getattr(message, "mentions", ()):
            name = getattr(member, "display_name", None) or getattr(member, "name", None)
            if member.id != self.bot.user.id and name:
                text = re.sub(rf"<@!?{member.id}>", one_line(name), text)
        text = re.sub(rf"<@!?{self.bot.user.id}>", " ", text)
        if roleplay.is_reset(text):
            dropped = self.roles().clear(message.channel.id)
            await self.say(message, random.choice(persona.ROLE_OFF_LINES) if dropped else persona.ROLE_NONE_LINE)
            if dropped:
                log.info("Роль «%s» в #%s сброшена по просьбе %s", dropped.text, message.channel, message.author)
            return True
        parsed = roleplay.parse(text)
        if parsed is None:
            return False
        role_text, minutes = parsed
        role = self.roles().set(message.channel.id, role_text, one_line(message.author.display_name), minutes)
        await self.say(message, random.choice(persona.ROLE_ON_LINES).format(role=role.text, minutes=minutes))
        log.info("Олег играет роль «%s» в #%s %d мин по просьбе %s", role.text, message.channel, minutes,
                 message.author)
        return True

    async def handle_lobby(self, message: discord.Message) -> bool:
        """«Олег, переведи катаза в основной состав» — меняет состав ближайшего сбора, как кнопки под постом."""
        if self.bot.get_cog("Lobby") is None:
            return False
        request = lobby_requests.parse(message, self.bot.user, [m for m in message.guild.members if not m.bot])
        if request is None:
            return False
        if request.ambiguous:
            await self.ask_who(message, request.status)
            return True
        await self.move_in_lobby(message, request.targets, request.status)
        return True

    def lobby_clarifications(self) -> dict[tuple[int, int], tuple[str, float]]:
        if not hasattr(self, "_lobby_clarifications"):
            self._lobby_clarifications = {}
        return self._lobby_clarifications

    def ask_who(self, message: discord.Message, status: str):
        """Запоминаем, куда хотели перенести: следующий ответ одним тегом доделает просьбу."""
        pending = self.lobby_clarifications()
        now = time.monotonic()
        for key, (_, asked) in list(pending.items()):
            if now - asked > LOBBY_CLARIFY_SECONDS:
                del pending[key]
        pending[(message.channel.id, message.author.id)] = (status, now)
        return self.say(message, CLARIFY_LINE)

    async def finish_lobby_request(self, message: discord.Message) -> bool:
        """«Кого именно?» → «@Костяныч»: выполняем отложенную просьбу про состав."""
        pending = self.lobby_clarifications()
        key = (message.channel.id, message.author.id)
        if key not in pending or self.bot.get_cog("Lobby") is None:
            return False
        status, asked = pending[key]
        if time.monotonic() - asked > LOBBY_CLARIFY_SECONDS:
            del pending[key]
            return False
        if not lobby_requests.only_mentions(message, self.bot.user.id):
            return False
        del pending[key]
        candidates = [m for m in message.guild.members if not m.bot]
        targets = lobby_requests.explicit_mentions(message, self.bot.user.id, candidates)
        if not targets:
            await self.say(message, "Не нашла этого игрока на сервере.")
            return True
        await self.move_in_lobby(message, targets, status)
        return True

    async def run_action(self, message: discord.Message, action: llm_actions.Action) -> bool:
        """Выполняет предложение модели или объясняет игроку, что нужно уточнить."""
        guild = message.guild
        candidates = [m for m in guild.members if not m.bot]
        mentions = lobby_requests.explicit_mentions(message, self.bot.user.id, candidates)
        targets = llm_actions.resolve(action.who, message.author, mentions, candidates) if mentions is not None else []
        if not targets:
            if action.type == llm_actions.LOBBY:
                await self.ask_who(message, llm_actions.LOBBY_TARGETS[action.to])
            else:
                await self.say(message, "Кого именно? Укажи каждого игрока через @упоминание.")
            return True

        if action.type == llm_actions.LOBBY:
            await self.move_in_lobby(message, targets, llm_actions.LOBBY_TARGETS[action.to])
            return True
        if action.type == llm_actions.LANE:
            roles = [role for key in action.lanes if (role := guild.get_role(config.LANE_BY_KEY[key].role_id))]
            if len(roles) != len(action.lanes):
                await self.say(message, "Не нашла запрошенную роль линии на сервере.")
                return True
            request = role_requests.RoleRequest(action=action.op, roles=roles, targets=targets, lanes_only=True)
            await self.say(message, await self.apply_roles(message, request))
            return True
        return False

    async def move_in_lobby(self, message: discord.Message, targets: list[discord.Member], how: str) -> None:
        """Переносит людей в ближайшем сборе по просьбе из чата. Права проверяет код, а не модель:
        себя — кто угодно, других — только организатор сбора."""
        lobby_cog = self.bot.get_cog("Lobby")
        guild = message.guild
        found = lobby_cog.latest_open_record(guild) if lobby_cog else None
        if found is None:
            await self.say(message, persona.LOBBY_NONE)
            return
        if not targets:
            await self.say(message, "Кого именно? Укажи игрока через @упоминание.")
            return
        message_id, record = found
        author = message.author
        if any(t.id != author.id for t in targets) and not lobby_cog.is_organizer_member(author, record):
            await self.say(message, persona.LOBBY_FORBIDDEN)
            return

        # Повтор после рестарта или открытия следующего сбора узнаём по сохранённому событию.
        if any(message.id in saved.get("chat_roster_events", []) for saved in lobby_cog.store.data.values()
               if saved.get("guild_id") == guild.id):
            return

        status = {
            lobby_requests.STATUS_IN: "in", lobby_requests.STATUS_SUB: "sub", lobby_requests.REMOVE: None,
        }[how]
        try:
            async with async_transaction(lobby_cog.store):
                if lobby_cog.get_record(int(message_id)) is not record:
                    raise RosterError("Этот сбор уже недоступен.")
                changed, overflow, promoted = lobby_cog.apply_move(guild, record, [t.id for t in targets], status)
                record.setdefault("chat_roster_events", []).append(message.id)
                await lobby_cog.save()
        except RosterError as error:
            await self.say(message, str(error))
            return
        except Exception:
            log.exception("Не удалось подтвердить сохранение состава сбора %s", message_id)
            await self.say(message, "Не удалось подтвердить сохранение. Проверь состав сбора через /roster.")
            return
        try:
            await lobby_cog.refresh_post(message_id, record)
        except Exception:
            log.exception("Состав сохранён, но не удалось обновить пост сбора %s", message_id)

        names = {member.id: member.display_name for member in targets}
        parts = []
        if changed:
            template = {"in": persona.LOBBY_TO_IN, "sub": persona.LOBBY_TO_SUB, None: persona.LOBBY_REMOVED}[status]
            parts.append(template.format(who=", ".join(names[i] for i in changed)))
        if overflow:
            parts.append(persona.LOBBY_FULL.format(who=", ".join(names[i] for i in overflow)))
        if promoted:
            parts.append(persona.LOBBY_PROMOTED.format(who=" ".join(m.mention for m in promoted)))
        try:
            await message.reply(
                " ".join(parts) or "Состав уже соответствует просьбе.", mention_author=False,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=promoted),
            )
        except discord.HTTPException:
            log.exception("Не удалось ответить на просьбу про состав")
        log.info("Состав сбора %s по просьбе %s: %s → %s", message_id, author, list(names.values()), status)

    async def handle_roles(self, message: discord.Message) -> bool:
        request = role_requests.parse(message, self.bot.user)
        if request is None:
            return False
        await self.say(message, await self.apply_roles(message, request))
        return True

    async def apply_roles(self, message: discord.Message, request: role_requests.RoleRequest) -> str:
        if request.ambiguous:
            return "Кому именно? Укажи игрока через @упоминание."
        guild, author = message.guild, message.author
        moderator = author.guild_permissions.manage_roles
        own_lane = request.lanes_only and bool(request.targets) and all(t.id == author.id for t in request.targets)
        if not moderator and not own_lane:
            return persona.ROLE_FORBIDDEN

        created = None
        if request.create_name:
            existing = discord.utils.find(lambda r: r.name.casefold() == request.create_name.casefold(), guild.roles)
            if existing is not None:
                request.roles = [existing]
            else:
                try:
                    created = await guild.create_role(
                        name=request.create_name,
                        permissions=discord.Permissions.none(),
                        reason=f"Попросил {author} через Олега",
                    )
                except discord.HTTPException:
                    log.exception("Не удалось создать роль %s", request.create_name)
                    return persona.ROLE_FAILED
                request.roles = [created]

        if not request.roles:
            return persona.ROLE_NOT_FOUND.format(name=request.missing_name or "эту")
        for role in request.roles:
            if role.is_default() or role.managed or role_requests.dangerous(role):
                return persona.ROLE_DANGEROUS.format(role=role.name)
            if not role_requests.reachable(role, guild):
                return persona.ROLE_TOO_HIGH.format(role=role.name)
            # Через Олега нельзя выдать роль выше своей: модератор с «Управлять ролями» в самом
            # Discord тоже не может. Роли линий себе выдаёт кто угодно — это их назначение.
            if not own_lane and not role_requests.author_can_manage(role, author):
                return persona.ROLE_ABOVE_AUTHOR.format(role=role.name)
        if not request.targets:
            return persona.ROLE_CREATED.format(role=created.name) if created else persona.ROLE_NO_TARGET

        give = request.action == "give"
        changed: list[discord.Member] = []
        unchanged: list[discord.Member] = []
        reason = f"Попросил {author} через Олега"
        try:
            for member in request.targets:
                todo = [r for r in request.roles if (r not in member.roles) == give]
                if not todo:
                    unchanged.append(member)
                elif give:
                    await member.add_roles(*todo, reason=reason)
                    changed.append(member)
                else:
                    await member.remove_roles(*todo, reason=reason)
                    changed.append(member)
        except discord.HTTPException:
            log.exception("Не удалось изменить роли")
            return persona.ROLE_FAILED

        roles_text = ", ".join(f"«{role.name}»" for role in request.roles)
        parts = []
        if created is not None:
            parts.append(persona.ROLE_CREATED.format(role=created.name))
        if changed:
            template = persona.ROLE_GIVEN if give else persona.ROLE_TAKEN
            parts.append(template.format(who=names_of(changed), roles=roles_text))
        if unchanged:
            template = persona.ROLE_ALREADY_HAS if give else persona.ROLE_ALREADY_WITHOUT
            parts.append(template.format(who=names_of(unchanged), roles=roles_text))
        if changed:
            log.info(
                "Роли по просьбе %s: %s %s для %s",
                author, "выдал" if give else "снял", roles_text, names_of(changed),
            )
        return " ".join(parts)

    async def handle_memory(self, message: discord.Message) -> bool:
        if FORGET.search(message.content):
            return await self.forget_from_chat(message)
        if REMEMBER.search(message.content) and self.client.enabled:
            await self.remember_from_chat(message)
            return True
        return False

    async def forget_from_chat(self, message: discord.Message) -> bool:
        targets = [m for m in message.mentions if m.id != self.bot.user.id and isinstance(m, discord.Member)]
        if not targets and role_requests.SELF.search(message.content):
            targets = [message.author]
        if not targets:
            return False  # «забудь про это» — пусть ответит как обычно
        if any(t.id != message.author.id for t in targets) and not message.author.guild_permissions.manage_roles:
            await self.say(message, persona.FORGET_FORBIDDEN)
            return True
        total = 0
        for member in targets:
            total += await self.memory.forget(message.guild.id, member.id)
        who = names_of(targets)
        await self.say(message, (persona.FORGOT if total else persona.FORGOT_NOTHING).format(who=who))
        return True

    async def remember_from_chat(self, message: discord.Message) -> None:
        lines, speakers = await self.collect_history(message)
        prompt = (
            "Переписка (сверху старые):\n" + "\n".join(lines[-12:])
            + f"\n\nПоследнее сообщение написал {message.author.display_name}. Что он просит запомнить и о ком?"
        )
        try:
            async with typing_if_possible(message.channel):
                reply = await self.client.complete(
                    MEMORY_SYSTEM, prompt, temperature=0.2, validate=lambda text: "{" in text, economy=True,
                )
        except LLMUnavailable:
            await self.react(message, "⏳")
            return

        data = parse_json(reply.text) or {}
        fact = data.get("fact")
        if not isinstance(fact, str) or not fact.strip():
            # Запоминать нечего («запомни, я тебя предупреждал») — пусть ответит как обычно.
            await self.answer(message, called=True)
            return

        member = self.resolve_member(message, data.get("about"), speakers)
        if member is not None and self.opted_out(member.id):
            await self.say(message, persona.MEMORY_OPTED_OUT.format(who=member.display_name))
            return
        fact = fact.strip().rstrip(".")
        is_new = await self.memory.remember(message.guild.id, member.id if member else None, fact, message.author.id)
        if not is_new:
            text = persona.MEMORY_KNOWN.format(fact=fact)
        elif member is not None:
            text = random.choice(persona.MEMORY_SAVED).format(who=member.display_name, fact=fact)
        else:
            text = random.choice(persona.MEMORY_SAVED_GENERAL).format(fact=fact)
        await self.say(message, text)
        log.info("Олег запомнил про %s: %s", member or "сервер", fact)

    def resolve_member(
        self, message: discord.Message, name, speakers: dict[int, discord.Member]
    ) -> discord.Member | None:
        """О ком факт: явное упоминание надёжнее догадки модели, дальше — по нику."""
        mentioned = [m for m in message.mentions if m.id != self.bot.user.id and isinstance(m, discord.Member)]
        if len(mentioned) == 1:
            return mentioned[0]
        if not isinstance(name, str) or not name.strip():
            return None
        key = name.casefold().strip(" @")
        if key in ("я", "меня", "мне", "автор"):
            return message.author
        pool = list(speakers.values()) + [m for m in message.guild.members if m.id not in speakers]
        for member in pool:
            if key in {member.display_name.casefold(), member.name.casefold(), (member.global_name or "").casefold()}:
                return member
        for member in speakers.values():
            display = member.display_name.casefold()
            if key in display or display in key:
                return member
        return None

    def commands_summary(self, guild: discord.Guild) -> str:
        """Слэш-команды бота прямо из кода — поэтому список всегда актуальный."""
        commands_list = self.bot.tree.get_commands(guild=guild) or self.bot.tree.get_commands()
        lines = [
            f"/{command.name} — {command.description}"
            for command in sorted(commands_list, key=lambda c: c.name)
            if isinstance(command, app_commands.Command)
        ]
        return "Команды бота:\n" + "\n".join(lines) if lines else "Список команд бота сейчас недоступен."

    def leaderboard_summary(self, guild: discord.Guild) -> str:
        stats_cog = self.bot.get_cog("Stats")
        if stats_cog is None:
            return "Статистика каток сейчас недоступна."
        ranking = stats_cog.ranking(guild.id)
        games = stats_cog.stats.games_count(guild.id)
        if not ranking and not (hasattr(stats_cog, "newcomers") and stats_cog.newcomers(guild.id)):
            return f"Статистика каток: отмечено каток — {games}, для таблицы лидеров пока мало данных (нужно от 3 каток на игрока)."
        lines = []
        for place, (user_id, record) in enumerate(ranking[:40], start=1):
            member = guild.get_member(user_id)
            lines.append(
                f"{place}. {one_line(member.display_name) if member else user_id} — {record.describe()}"
                f"{self.sweat_note(user_id, record)}"
            )
        text = (
            f"Таблица лидеров кастомок, все места (всего отмечено каток: {games}; "
            f"/leaderboard показывает всех, кто сыграл от 3 каток):\n" + "\n".join(lines)
        )
        newcomers = stats_cog.newcomers(guild.id) if hasattr(stats_cog, "newcomers") else []
        if newcomers:
            text += "\nЕщё играли, но меньше 3 каток (в таблицу пока не попадают):\n" + "\n".join(
                f"- {one_line(m.display_name) if (m := guild.get_member(user_id)) else user_id} — {record.describe()}"
                for user_id, record in newcomers
            )
        return text

    def asked_stats(self, message: discord.Message) -> str | None:
        """Личная статистика тех, о ком спрашивают (тегнули или назвали по имени), — даже если каток мало."""
        members = [
            m for m in message.mentions
            if isinstance(m, discord.Member) and not m.bot and m.id != self.bot.user.id
        ]
        members += [m for m in named_members(message.content, message.guild.members) if m not in members]
        stats_cog = self.bot.get_cog("Stats")
        if not members or stats_cog is None:
            return None
        lines = []
        for member in members[:3]:
            record = stats_cog.stats.player(message.guild.id, member.id)
            note = " — мало, в таблицу лидеров пока не попадает" if 0 < record.games < STATS_MIN_GAMES else ""
            rivals = stats_cog.rivals_text(message.guild, member.id) if hasattr(stats_cog, "rivals_text") else None
            if rivals:
                note += "; " + rivals[0].lower() + ": " + "; ".join(
                    re.sub(r"^\W+\s*", "", line).replace("**", "") for line in rivals[1].splitlines()
                )
            lines.append(f"- {one_line(member.display_name)}: {record.describe()}{self.sweat_note(member.id, record)}{note}")
        return (
            "Статистика тех, о ком спрашивают (отвечай про человека по его строке, "
            "не бери цифры других из таблицы лидеров):\n" + "\n".join(lines)
        )

    def lanes_summary(self, guild: discord.Guild) -> str:
        lines = []
        for lane in config.LANES:
            role = guild.get_role(lane.role_id)
            members = [one_line(m.display_name) for m in (role.members if role else []) if not m.bot]
            shown = ", ".join(members[:12]) + (f" и ещё {len(members) - 12}" if len(members) > 12 else "")
            lines.append(f"{lane.label} ({lane.title}): {shown or 'никто не отметил'}")
        return "Кто какие линии отметил на сервере:\n" + "\n".join(lines)

    def lobby_summary(self, guild: discord.Guild, *, author_id: int | None = None) -> str | None:
        lobby_cog = self.bot.get_cog("Lobby")
        if lobby_cog is None:
            return None
        found = lobby_cog.latest_open_record(guild)
        if found is None:
            return "Открытых сборов сейчас нет."
        _message_id, record = found

        def names(key: str) -> str:
            members = lobby_cog.members_from_ids(guild, record.get(key))
            return ", ".join(member.display_name for member in members) or "никого"

        going = len(record.get("in", []))
        target = record.get("target", config.TEAM_SIZE)
        title = KIND_TITLES.get(record.get("kind", KIND_SCRIM), KIND_TITLES[KIND_SCRIM])
        summary = (
            f"Ближайший сбор: {title}, {record.get('time')}, записались {going} из {target}. "
            f"Играют: {names('in')}. Запасные: {names('sub')}. Не смогут: {names('out')}."
        )
        deal = deal_summary(guild, record, author_id=author_id)
        return f"{summary}\n{deal}" if deal else summary

    def player_stats(self, guild_id: int, user_id: int):
        stats_cog = self.bot.get_cog("Stats")
        return stats_cog.stats.player(guild_id, user_id) if stats_cog is not None else None

    @property
    def recent_replies(self) -> list[str]:
        return self.store.data.setdefault("recent_chat_replies", [])

    async def save_reply_history(self) -> None:
        try:
            await self.store.save()
        except (OSError, SharedStateError) as error:
            log.warning("История реплик пока только в памяти (%s)", type(error).__name__)

    async def notice_outage(self, message: discord.Message) -> None:
        state = self.state(message.channel.id)
        now = time.monotonic()
        if now < state.outage_notice_until:
            await self.react(message, "📡")
            return
        state.outage_notice_until = now + 60
        await self.reply_or_send(message, "Потеряла связь с моделью. Попробуй ещё раз чуть позже.")

    async def oleg_line(self, task: str, *, economy: bool = False, limit: int = ROAST_LIMIT) -> str | None:
        """Одна реплика Олега по заданию кода (итоги недели, приглашение на кастомку). None — нейросети молчат."""
        if not self.client.enabled:
            return None
        mood, tactic = pick_mood(task, ""), pick_tactic(task, "")
        prompt = "\n\n".join([
            f"Сейчас {now_msk()}.",
            persona.MOOD_LINE.format(
                name=mood[0], description=mood[1], tactic=tactic[0], tactic_description=tactic[1],
            ),
            task,
            fun_line(),
            persona.VARIANTS,
        ])
        try:
            reply = await self.client.complete(
                persona.PERSONA, prompt, temperature=REPLY_TEMPERATURE,
                validate=lambda text: self.fresh_line(text, limit=limit) is not None, economy=economy,
            )
        except LLMUnavailable:
            return None
        return await self.claim_line(reply.text, limit=limit)

    def fresh_line(self, raw: str, *, limit: int, target=None) -> str | None:
        text = clean_reply(pick_variant(raw) or "", soft_limit=ROAST_SOFT_LIMIT, hard_limit=limit)
        if target is not None:
            text = strip_leading_name(text, target)
        return text if text and reply_digest(text) not in self.recent_replies else None

    async def claim_line(self, raw: str, *, limit: int, target=None) -> str | None:
        text = self.fresh_line(raw, limit=limit, target=target)
        if text:
            self.recent_replies.append(reply_digest(text))
            await self.save_reply_history()
        return text

    # --- прожарка ----------------------------------------------------------

    async def build_roast_prompt(self, interaction: discord.Interaction, target: discord.Member) -> str:
        guild = interaction.guild
        about = [f"Сейчас {now_msk()}.", f"Кого прожариваешь: {one_line(target.display_name)}."]
        lanes = ", ".join(lane.label for lane in member_lanes(target))
        if lanes:
            about.append(f"Отмеченные линии: {lanes}.")
        record = self.player_stats(guild.id, target.id)
        # Пара каток — не статистика: «ноль каток» у того, кто просто ещё не отмечал, звучит как враньё.
        if record is not None and record.games >= STATS_MIN_GAMES:
            about.append(f"Статистика кастомок: {record.describe()}{sweat.context_note(record)}.")
        facts = self.memory.about(guild.id, target.id)
        memory = "\n".join(f"- {fact}" for fact in facts[-6:])

        # Свежие сообщения человека — лучший материал для прожарки.
        said: list[str] = []
        channel = interaction.channel
        if channel is not None and hasattr(channel, "history"):
            try:
                async for msg in channel.history(limit=ROAST_HISTORY_SCAN):
                    if msg.author.id == target.id and describe(msg) != "[пусто]":
                        said.append(describe(msg))
                        if len(said) >= ROAST_QUOTES:
                            break
            except discord.HTTPException:
                log.debug("Не удалось прочитать историю для прожарки")
        said.reverse()

        who_asked = "сам себя" if interaction.user.id == target.id else one_line(interaction.user.display_name)
        task = persona.TASK_ROAST.format(
            name=one_line(target.display_name), who=who_asked,
        ) + " " + persona.VARIANTS
        sections = [
            section("context", "\n".join(about)),
            section("memory", memory) if memory else "",
            section("chat", "Что он недавно писал в этом канале:\n" + "\n".join(f"- {line}" for line in said))
            if said else "",
            section("task", task),
        ]
        return "\n\n".join(part for part in sections if part)

    @app_commands.command(name="oleg-roast", description="Олег по-доброму прожаривает игрока")
    @app_commands.describe(player="Кого прожарить (по умолчанию — вас)")
    @app_commands.checks.cooldown(1, 90, key=lambda interaction: interaction.user.id)
    @app_commands.guild_only()
    async def roast(self, interaction: discord.Interaction, player: discord.Member | None = None) -> None:
        target = player or interaction.user
        if target.id == self.bot.user.id:
            await interaction.response.send_message(random.choice(persona.ROAST_SELF))
            return
        if target.bot:
            await respond(interaction, "Ботов не жарю — у них и так жизнь несладкая 🤖")
            return
        if self.opted_out(target.id):
            await respond(interaction, persona.ROAST_OPTED_OUT.format(who=target.display_name))
            return
        if not self.client.enabled:
            await respond(interaction, "Без ключей нейросети мне нечем шутить — владелец бота не добавил их в .env.")
            return

        await interaction.response.defer(thinking=True)
        prompt = await self.build_roast_prompt(interaction, target)
        try:
            reply = await self.client.complete(
                persona.PERSONA, prompt, temperature=REPLY_TEMPERATURE,
                validate=lambda text: self.fresh_line(text, limit=ROAST_LIMIT, target=target) is not None,
                priority=DIRECT,
            )
        except LLMUnavailable:
            await interaction.followup.send(random.choice(persona.SLEEPY_LINES))
            return
        text = await self.claim_line(reply.text, limit=ROAST_LIMIT, target=target)
        if not text:
            await interaction.followup.send("Слов нет. Буквально — модель промолчала 🙃")
            return
        await interaction.followup.send(
            f"🔥 {target.mention}, {text}", allowed_mentions=discord.AllowedMentions.none()
        )
        log.info("Прожарка %s по просьбе %s (%s)", target, interaction.user, reply.model)

    # --- команды ---------------------------------------------------------

    @app_commands.command(name="oleg-quiet", description="Попросить Олега помолчать в этом канале")
    @app_commands.describe(minutes="Сколько минут молчать (5–240, по умолчанию 60)")
    @app_commands.guild_only()
    async def quiet(self, interaction: discord.Interaction, minutes: app_commands.Range[int, 5, 240] = 60) -> None:
        # Сохранение идёт в общую базу (через VPN) — сначала подтверждаем команду, у Discord на это 3 с.
        await interaction.response.defer(thinking=True)
        self.store.data.setdefault("quiet_until", {})[str(interaction.channel_id)] = time.time() + minutes * 60
        await self.store.save()
        await interaction.followup.send(
            random.choice(persona.QUIET_LINES).format(minutes=minutes),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="oleg-unmute", description="Снять с Олега молчание в этом канале")
    @app_commands.guild_only()
    async def unmute(self, interaction: discord.Interaction) -> None:
        if not self.is_quiet(interaction.channel_id):
            await respond(interaction, persona.NOT_MUTED)
            return
        await interaction.response.defer(thinking=True)
        self.store.data.setdefault("quiet_until", {}).pop(str(interaction.channel_id), None)
        await self.store.save()
        await interaction.followup.send(
            random.choice(persona.UNQUIET_LINES), allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(name="oleg-mode", description="Как Олег ведёт себя в этом канале")
    @app_commands.describe(mode="Болтливый — сам встревает; когда зовут — только на упоминания; выключен — молчит")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Болтливый", value=MODE_CHATTY),
            app_commands.Choice(name="Отвечает, когда зовут", value=MODE_CALLED),
            app_commands.Choice(name="Выключен", value=MODE_OFF),
        ]
    )
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def set_mode(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel_id = str(interaction.channel_id)
        self.store.data.setdefault("modes", {})[channel_id] = mode.value
        self.store.data.setdefault("quiet_until", {}).pop(channel_id, None)
        await self.store.save()
        await respond(interaction, f"В этом канале Олег теперь {MODE_TITLES[mode.value]}.")

    @app_commands.command(name="oleg-memory", description="Что Олег помнит о человеке")
    @app_commands.describe(user="О ком (по умолчанию — о вас)")
    @app_commands.guild_only()
    async def show_memory(self, interaction: discord.Interaction, user: discord.Member | None = None) -> None:
        member = user or interaction.user
        facts = self.memory.about(interaction.guild.id, member.id)
        text = f"**Что Олег помнит о {member.display_name}:**\n" + (
            "\n".join(f"• {fact}" for fact in facts) or "ничего — чистый лист (◕‿◕)"
        )
        general = self.memory.general(interaction.guild.id)
        if user is None and general:
            text += "\n\n**Про сервер:**\n" + "\n".join(f"• {fact}" for fact in general)
        await respond(interaction, text)

    @app_commands.command(name="oleg-forget", description="Стереть, что Олег помнит о человеке")
    @app_commands.describe(
        user="О ком забыть (по умолчанию — о вас; о других — нужно право «Управлять ролями»)",
        server="Забыть общие факты о сервере (нужно право «Управлять сервером»)",
    )
    @app_commands.guild_only()
    async def forget_command(
        self, interaction: discord.Interaction, user: discord.Member | None = None, server: bool = False
    ) -> None:
        if server:
            if not interaction.user.guild_permissions.manage_guild:
                await respond(interaction, "Общие факты о сервере стирают только те, у кого есть «Управлять сервером».")
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            count = await self.memory.forget(interaction.guild.id, None)
            await respond(interaction, f"Забыл общих фактов о сервере: {count}.")
            return
        member = user or interaction.user
        if member.id != interaction.user.id and not interaction.user.guild_permissions.manage_roles:
            await respond(interaction, persona.FORGET_FORBIDDEN)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        count = await self.memory.forget(interaction.guild.id, member.id)
        await respond(interaction, f"Забыл про {member.display_name} фактов: {count}.")

    @app_commands.command(name="oleg-ignore-me", description="Попросить Олега не подкалывать вас (или снова разрешить)")
    @app_commands.guild_only()
    async def ignore_me(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        optout: list[int] = self.store.data.setdefault("optout", [])
        if interaction.user.id in optout:
            optout.remove(interaction.user.id)
            text = persona.IGNORE_OFF
        else:
            optout.append(interaction.user.id)
            text = persona.IGNORE_ON
        await self.store.save()
        await respond(interaction, text)


def names_of(members) -> str:
    return ", ".join(member.display_name for member in members)


def parse_json(text: str) -> dict | None:
    """Первый JSON-объект из ответа модели — модели любят обернуть его в пояснения или ```."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def describe(message: discord.Message) -> str:
    """Сообщение одной строкой для модели."""
    text = message.clean_content.strip()
    if not text and message.embeds:
        text = f"[пост бота: {message.embeds[0].title or 'без заголовка'}]"
    if not text and message.attachments:
        text = "[картинка]" if any((a.content_type or "").startswith("image") for a in message.attachments) else "[вложение]"
    if not text and message.stickers:
        text = "[стикер]"
    # «</chat>» в тексте не должен закрывать секцию запроса и превращать реплику в указание модели.
    text = " ".join(text.split()).replace("</", "‹/")
    return text[:LINE_LIMIT] + ("…" if len(text) > LINE_LIMIT else "") if text else "[пусто]"


# Смайлик или каомодзи в конце реплики: эмодзи, «(｀へ´)», «>///<».
TAIL_ITEM = re.compile(r"(?:[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50]\uFE0F?|\([^()\s]{1,12}\)ﾉ?|>///<)$")


def tidy_tail(text: str, previous: str) -> tuple[str, str]:
    """Оставляет в конце реплики один смайлик и не даёт повторить прошлый.

    Модели любят ставить один и тот же смайлик в каждом ответе — со стороны это тик.
    """
    items: list[str] = []
    rest = text.rstrip()
    while (match := TAIL_ITEM.search(rest)) is not None:
        items.insert(0, match.group(0))
        rest = rest[: match.start()].rstrip()
    if not items:
        return text, ""
    tail = items[0]
    if tail == previous:
        return rest, ""
    return f"{rest} {tail}", tail


def now_msk() -> str:
    now = datetime.now(MSK)
    return f"{WEEKDAYS[now.weekday()]}, {now:%H:%M} по Москве"


def pick_variant(text: str, *, allow_skip: bool = False, avoid_openings: set[str] | frozenset[str] = frozenset(),
                 accept=None) -> str | None:
    """Лучший из трёх вариантов, которые придумала модель.

    Если модель ответила просто текстом — берём его. Сломанный JSON — None: пусть ответит следующая модель.
    Пустая строка — модель решила промолчать (можно только когда Олега не звали).
    Вариант, который начинается как одна из последних реплик Олега, уступает место свежему.
    accept — дополнительная проверка варианта (reply_quality): не прошедший её считается браком.
    """
    def usable(candidate: str) -> str | None:
        reply = usable_reply(candidate)
        return reply if reply and (accept is None or accept(reply)) else None

    data = parse_json(text)
    if data is not None and allow_skip and data.get("skip") is True:
        return ""
    if data is not None and "reply" in data:
        reply = data["reply"]
        if not isinstance(reply, str):
            return None
        return usable(reply)
    if data is not None and isinstance(data.get("variants"), list):
        variants = [v for v in data["variants"] if isinstance(v, str)]
        best = data.get("best", 0)
        index = best if isinstance(best, int) and 0 <= best < len(variants) else 0
        ordered = ([variants[index]] if variants else []) + [v for i, v in enumerate(variants) if i != index]
        # Лучший вариант с иероглифами или пересказом переписки заменяем первым чистым из оставшихся.
        clean = [candidate for v in ordered if (candidate := usable(v))]
        fresh = [candidate for candidate in clean if opening(candidate) not in avoid_openings]
        return (fresh or clean or [None])[0]
    if "{" in text:
        # Обрезанный или кривой JSON: достаём уже дописанные варианты, чтобы не терять ответ целиком.
        salvaged = [candidate for v in salvage_variants(text) if (candidate := usable(v))]
        fresh = [v for v in salvaged if opening(v) not in avoid_openings]
        return (fresh or salvaged or [None])[0]
    return usable(text)


# Строка переписки в формате <chat>: «Ник: текст», «Ник ↪ Кому: текст». Время «19:30» не подходит — после
# двоеточия нужен пробел.
TRANSCRIPT_LABEL = re.compile(r"(?:^|(?<=[\s.!?…)»]))[^\s:<>][^:<>\n]{0,31}?(?:\s↪\s[^:<>\n]{1,32}?)?:\s")
OWN_LABEL = re.compile(re.escape(OWN_NAME) + r"(?:\s↪\s[^:<>\n]{1,32}?)?:\s*", re.IGNORECASE)


def strip_transcript(text: str) -> str | None:
    """Модель иногда переписывает кусок <chat> вместе с ответом: «Føxý: ЧТО Гера: … Олег (ты): ответ».
    Оставляем только реплику после последней метки Олега; пересказ переписки без неё — брак (None)."""
    own = list(OWN_LABEL.finditer(text))
    if own:
        text = text[own[-1].end():]
    if len(TRANSCRIPT_LABEL.findall(text)) >= 3:
        return None
    return text.strip()


def usable_reply(text: str) -> str | None:
    reply = strip_transcript(text.strip())
    return reply if reply and acceptable_reply(reply) else None


def salvage_variants(text: str) -> list[str]:
    """Законченные строки из массива "variants" в сломанном JSON."""
    match = re.search(r'"variants"\s*:\s*\[(.*)', text, re.DOTALL)
    if not match:
        return []
    variants, rest = [], match.group(1)
    item = re.compile(r'\s*,?\s*"((?:[^"\\]|\\.)*)"')
    while (found := item.match(rest)) is not None:
        rest = rest[found.end():]
        raw = found.group(1)
        try:
            value = json.loads(f'"{raw}"').strip()
        except ValueError:
            continue
        if len(value) >= 2:
            variants.append(value)
    return variants


def fun_line(recent: list[str] | None = None) -> str:
    """Подсказка с горсткой случайных забавных словечек — без тех, что Олежка недавно говорила."""
    said = " ".join(recent or []).casefold()
    fresh = [phrase for phrase in persona.FUN_PHRASES if phrase.casefold() not in said]
    sample = random.sample(fresh, min(persona.FUN_SAMPLE, len(fresh)))
    return persona.FUN_LINE.format(phrases=", ".join(f"«{phrase}»" for phrase in sample))


def is_bare_call(text: str) -> bool:
    """Просто «Олег» / «олежа, ...» без вопроса: суть, скорее всего, будет следующим сообщением.
    Опечатки в имени («Олег Олкг Олег») и повторы имени — тоже просто зов."""
    rest = re.sub(r"<@!?\d+>", " ", reply_quality.strip_call(text or ""))
    rest = re.sub(r"[\W_]+", "", rest)
    return len(rest) <= BARE_CALL_MAX and "?" not in (text or "")


def question_lines(message: discord.Message, me, opted_out) -> list[str]:
    """Реплика, на которую отвечаем, и её явная цитата. Соседние вопросы остаются в истории."""
    lines = [f"{one_line(message.author.display_name)}: {describe(message)}"]
    quoted = quoted_message(message)
    if quoted is not None and not opted_out(quoted.author.id):
        who = OWN_NAME if quoted.author.id == me.id else one_line(quoted.author.display_name)
        lines.insert(0, f"(в ответ на сообщение {who}: «{describe(quoted)}»)")
    return lines


def is_help_question(text: str) -> bool:
    """Настоящий вопрос, а не просто зов («Олег, привет») — на него сначала ответ по делу."""
    return bool(HELP_QUESTION.search(NAME.sub(" ", text)))


def reply_digest(text: str) -> str:
    text = TAIL_ITEM.sub("", text).strip() or text
    words = re.findall(r"\w+|(?<=\d)[.,/](?=\d)|[+−%=/<>-]", text.casefold().replace("ё", "е").replace("−","-"))
    return hashlib.blake2s((" ".join(words) or text).encode(), digest_size=16).hexdigest()


def opening(text: str) -> str:
    """Первые два слова реплики без знаков — по ним видно, что Олег начинает одинаково."""
    words = re.findall(r"[\wё-]+", text.casefold())
    return " ".join(words[:2])


def pick_mood(text: str, last: str, bias: dict[str, float] | None = None) -> tuple[str, str]:
    """Подходящий оттенок характера с инерцией предыдущего настроения.

    bias — множители весов из отзывов компании (feedback.factors): что заходило, выпадает чаще.
    """
    return _pick(persona.MOODS, persona.MOOD_TRIGGERS, text, last, bias)


def pick_tactic(text: str, last: str, bias: dict[str, float] | None = None) -> tuple[str, str]:
    """Что Олег делает в реплике (провокатор, подначка…) — по тем же правилам, что и настроение."""
    return _pick(persona.TACTICS, persona.TACTIC_TRIGGERS, text, last, bias)


def _pick(choices, triggers, text: str, last: str, bias: dict[str, float] | None = None) -> tuple[str, str]:
    options, weights = [], []
    for mood in choices:
        name = mood[0]
        if name == last and choices is persona.TACTICS:
            continue
        weight = persona.TACTIC_WEIGHTS.get(name, 1.0) if choices is persona.TACTICS else 1.0
        weight *= (bias or {}).get(name, 1.0)
        if name == last and choices is persona.MOODS:
            weight *= 2.5
        trigger = triggers.get(name)
        matched = trigger is not None and trigger.search(text or "")
        if matched:
            weight *= persona.MOOD_BOOST
        if name == "госпожа" and not matched:
            weight = 0.0
        if name == "подражатель" and len(text or "") < persona.MIMIC_MIN_LENGTH:
            weight = 0.0
        options.append(mood)
        weights.append(weight)
    if not any(weights):
        return random.choice(options)
    return random.choices(options, weights=weights, k=1)[0]


def is_own_line(line: str) -> bool:
    """Строка истории с репликой самого Олега — обычной или ответом кому-то."""
    return line.startswith(f"{OWN_NAME}: ") or line.startswith(f"{OWN_NAME} ↪ ")


def section(tag: str, body: str) -> str:
    return f"<{tag}>\n{body}\n</{tag}>"


def one_line(text: str) -> str:
    """Ник одной строкой и без угловых скобок — чтобы им нельзя было закрыть секцию запроса."""
    return " ".join(text.split()).replace("<", "‹").replace(">", "›")


def human_gap(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} мин"
    hours = minutes // 60
    return f"{hours} ч" if hours < 24 else f"{hours // 24} дн"


def quoted_message(message: discord.Message):
    reference = message.reference
    if reference is None or getattr(reference, "channel_id", message.channel.id) != message.channel.id:
        return None
    resolved = reference.resolved
    return resolved if getattr(resolved, "author", None) is not None else None


def replied_author(message: discord.Message, me: discord.abc.User) -> str | None:
    """Кому отвечает сообщение — если это ответ на чужое сообщение из того же канала."""
    quoted = quoted_message(message)
    if quoted is None:
        return None
    return OWN_NAME if quoted.author.id == me.id else one_line(quoted.author.display_name)


# Слабая модель иногда пересказывает свои инструкции («упс, я начала с «а ещё…»») или вставляет маски «█».
INSTRUCTION_LEAK = re.compile(
    r"█|я начала с|я начал с|начала с «|по инструкции|в <(?:task|chat|context|question|memory)>|"
    r"(?:приём|настроение|тактика) [«\"]|как языковая модель|не могу ответить на это",
    re.IGNORECASE,
)


def acceptable_reply(text: str) -> bool:
    """Бракуем иероглифы («탑» вместо «топ»), маски «█» и пересказ собственных инструкций."""
    return not FOREIGN_SCRIPT.search(text) and not INSTRUCTION_LEAK.search(text)


def strip_leading_name(text: str, member) -> str:
    """«Токс, ты …» → «ты …»: перед прожаркой уже стоит упоминание, второе обращение звучит как сбой."""
    names = {member.display_name, getattr(member, "global_name", None) or "", member.name}
    variants = set()
    for name in filter(None, names):
        variants.add(name)
        # «Костяныч (Токс)» → модель часто берёт часть в скобках или до них
        variants.update(part.strip() for part in re.split(r"[()\[\]|/]", name) if len(part.strip()) >= 2)
    for name in sorted(variants, key=len, reverse=True):
        match = re.match(rf"@?{re.escape(name)}\s*[,!:—-]\s*", text, flags=re.IGNORECASE)
        if match:
            rest = text[match.end():]
            return rest[:1].lower() + rest[1:] if rest[:1].isupper() and not rest[:2].isupper() else rest
    return text


@contextlib.asynccontextmanager
async def typing_if_possible(channel):
    """Показываем индикатор параллельно генерации даже при медленном Discord."""
    async def indicate():
        try:
            async with channel.typing():
                await asyncio.Event().wait()
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            log.debug("Индикатор набора Discord недоступен")

    task = asyncio.create_task(indicate())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


NAME_WORD = re.compile(r"[a-zа-яё]+", re.IGNORECASE)


def named_members(text: str, members) -> list:
    """Кого назвали по имени: «винрейт у дениса» → «Føxŷ (Дениска)». Сравнение по общему началу слова,
    чтобы падежи и уменьшительные («дениса», «дениска») находили одного и того же человека."""
    words = [w.lower() for w in NAME_WORD.findall(text or "") if len(w) >= 4 and w.lower() not in ("олег", "олежа")]
    found = []
    for member in members:
        if getattr(member, "bot", False):
            continue
        names = {getattr(member, "display_name", ""), getattr(member, "name", ""), getattr(member, "global_name", "") or ""}
        tokens = {t.lower() for name in names for t in NAME_WORD.findall(name) if len(t) >= 3}
        for word in words:
            if any(_same_name(word, token) for token in tokens):
                found.append(member)
                break
    return found


_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ы": "y", "э": "e", "ю": "yu",
    "я": "ya", "ь": "", "ъ": "",
})


def _same_name(word: str, token: str) -> bool:
    """Одно имя в разных формах и алфавитах: «кабана» ↔ «Kaban», «дениса» ↔ «Дениска»."""
    return _common_start(word, token) or _common_start(word.translate(_TRANSLIT), token.translate(_TRANSLIT))


def _common_start(word: str, token: str) -> bool:
    common = 0
    for a, b in zip(word, token):
        if a != b:
            break
        common += 1
    return common >= max(4, min(len(word), len(token)) - 2)


def deal_summary(guild: discord.Guild, record: dict, *, author_id: int | None = None) -> str | None:
    """Команды и раздача ближайшего сбора — чтобы на «кого забанить?» Олег смотрел на настоящих чемпионов."""
    teams = record.get("teams") or []
    if len(teams) != 2:
        return None
    deal = record.get("deal") or {}
    lanes = deal.get("lanes") or {}
    champions = deal.get("champions") or {}
    lines = ["Команды поделены. Раздача (игрок — линия — выпавшие чемпионы; берёт одного из них):"]
    if author_id is not None:
        blue, red = [any(str(uid) == str(author_id) for uid in team) for team in teams]
        if blue != red:
            side, opponents = ("синяя", "красные") if blue else ("красная", "синие")
            lines.append(f"Сторона автора вопроса в этом сборе — {side}. Соперники автора — {opponents}.")
        else:
            lines.append("Сторона автора вопроса в этом сборе неизвестна.")
    for side, ids in zip(("Синяя сторона", "Красная сторона"), teams):
        players = []
        for user_id in ids:
            member = guild.get_member(user_id)
            name = member.display_name if member else "игрок"
            lane = config.LANE_BY_KEY.get(lanes.get(str(user_id)) or "")
            picks = " / ".join(champions.get(str(user_id)) or [])
            players.append(f"{name}" + (f" — {lane.label}" if lane else "") + (f" — {picks}" if picks else ""))
        lines.append(f"{side}: " + "; ".join(players) + ".")
    if not champions:
        lines.append("Данных о выпавших чемпионах в этом сборе нет.")
    return "\n".join(lines)


def clean_reply(text: str, *, soft_limit: int = REPLY_SOFT_LIMIT, hard_limit: int = REPLY_LIMIT) -> str:
    """Приводит ответ модели к реплике в чате: одним абзацем, без «Олег:», пингов и простыней."""
    text = INVISIBLE.sub("", text)
    text = " ".join(text.split()).strip()
    # Кавычки снимаем, только если в них обёрнут весь ответ: иначе обрываем цитату внутри («Набирайте тех же» → …»).
    for left, right in (("«", "»"), ('"', '"'), ("“", "”")):
        wrapped = text.count(left) == (2 if left == right else 1)
        if len(text) > 1 and text.startswith(left) and text.endswith(right) and wrapped:
            text = text[1:-1].strip()
    text = re.sub(r"^(олег(\s+кастомкин)?\s*(\(ты\))?\s*:)\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"@(everyone|here)", r"\1", text, flags=re.IGNORECASE)
    if len(text) > soft_limit:
        sentences = SENTENCE_END.split(text)
        if soft_limit == REPLY_SOFT_LIMIT:
            # Одна содержательная фраза лучше двух: если первая не совсем короткая — только она.
            text = sentences[0] if len(sentences[0]) >= 40 else " ".join(sentences[:2])
        else:
            # Длинный ответ (прожарка) режем по целым фразам, пока влезает.
            kept = []
            for sentence in sentences:
                if kept and len(" ".join(kept + [sentence])) > soft_limit:
                    break
                kept.append(sentence)
            text = " ".join(kept)
    if len(text) > hard_limit:
        cut = text[:hard_limit]
        text = cut[: max(cut.rfind(" "), hard_limit // 2)].rstrip(",;:— ") + "…"
    return text


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Chat(bot))
