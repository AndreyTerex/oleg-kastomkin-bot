"""Смешанная викторина в активном чате. /quiz позволяет выбрать тему, /quiz-top показывает очки."""
from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import netroute
import portraits
import quiz
from champions import CHAMPIONS_URL, POOL, ChampionsUnavailable
from storage import JsonStore, async_transaction
from utils import NEUTRAL, player_name, respond

log = logging.getLogger("scrimbot.quiz")

DETAILS_URL = "https://ddragon.leagueoflegends.com/cdn/{version}/data/ru_RU/champion/{champion_id}.json"
# В теме LoL чаще угадываем чемпиона по Data Dragon (титул, умение, кусочек портрета, история),
# иногда — вопрос из банка про игру и киберспорт.
CHAMPION_SHARE = 0.6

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
    """Ответ раунда и короткий факт мелким шрифтом под ним."""
    return f"{line}\n-# {question.explanation}" if question.explanation else line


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
        self.asking: dict[int, asyncio.Task[bool]] = {}
        self.pending_cards: dict[int, tuple[int, str]] = {}
        self.timers: set[asyncio.Task] = set()
        self.closing = False
        self.last_manual: dict[int, float] = {}
        self._session: aiohttp.ClientSession | None = None
        self._catalog: tuple[str | None, dict] = (None, {})

    async def cog_load(self) -> None:
        self.closing = False
        self.store.load()
        if config.QUIZ_MINUTES:
            self.loop.start()

    async def cog_unload(self) -> None:
        self.closing = True
        pending = {*self.asking.values(), *self.timers}
        if loop_task := self.loop.get_task():
            pending.add(loop_task)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self.active.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()

    # --- данные ---------------------------------------------------------------

    async def _json(self, url: str):
        if self._session is None or self._session.closed:
            self._session = netroute.session(timeout=aiohttp.ClientTimeout(total=10))
        async with self._session.get(url) as response:
            response.raise_for_status()
            return await response.json(content_type=None)

    async def catalog(self) -> dict:
        """champion.json (ru_RU) текущего патча: титулы и описания."""
        await POOL.all()
        version = POOL.version
        if self._catalog[0] != version:
            payload = await self._json(CHAMPIONS_URL.format(version=version))
            entries = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(entries, dict):
                raise ValueError("Некорректный каталог чемпионов")
            self._catalog = (version, entries)
        return self._catalog[1]

    async def _champion_question(self, recent: Sequence[str]) -> quiz.Question | None:
        catalog = await self.catalog()
        champions = {champion.id: champion for champion in await POOL.all()}
        candidates = {f"lol:{quiz.normalize(entry['name'])}": champion_id for champion_id, entry in catalog.items()}
        for _ in range(min(6, len(candidates))):
            key = quiz.least_recent(candidates, recent)
            champion_id = candidates.pop(key)
            entry = catalog[champion_id]
            kind = random.choice(quiz.QUESTION_KINDS)
            details = portrait = None
            if kind == "spell":
                data = await self._json(DETAILS_URL.format(version=POOL.version, champion_id=champion_id))
                details = (data.get("data") or {}).get(champion_id)
            elif kind == "portrait" and champion_id in champions:
                portrait = await portraits._portrait(champions[champion_id])
            question = quiz.build_question(kind, entry, details, portrait)
            if question:
                return question
        return None

    async def make_question(self, topic: str = "mixed", recent: Sequence[str] = ()) -> quiz.Question:
        if topic == "mixed":
            topic = quiz.least_recent(quiz.TOPICS, [key.partition(":")[0] for key in recent])
        if topic == "lol" and random.random() < CHAMPION_SHARE:
            try:
                async with asyncio.timeout(6):
                    question = await self._champion_question(recent)
                if question is not None:
                    return question
            except (aiohttp.ClientError, ChampionsUnavailable, OSError, KeyError, ValueError, TimeoutError) as error:
                log.info("Data Dragon недоступен, вопрос по LoL из банка (%s)", type(error).__name__)
        return quiz.local_question(recent, topic=topic)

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

    async def ask(self, channel, topic: str = "mixed") -> bool:
        # Отправка сообщения в Discord может не завершиться до второго /quiz.
        if self.closing or channel.id in self.asking or channel.id in self.active:
            return False
        task = asyncio.create_task(self._ask(channel, topic))
        self.asking[channel.id] = task
        try:
            return await task
        finally:
            self.asking.pop(channel.id, None)
            self.pending_cards.pop(channel.id, None)

    async def _ask(self, channel, topic: str) -> bool:
        guild = self._guild(channel.guild.id)
        history = list(guild.get("recent", []))
        history.extend(key for guild_id, key in self.pending_cards.values() if guild_id == channel.guild.id)
        question = await self.make_question(topic, history)
        self.pending_cards[channel.id] = (channel.guild.id, question.history_key)
        embed = discord.Embed(
            title=f"🧠 Викторина · {quiz.TOPICS[question.topic]}",
            description=f"{question.text}\n-# Пиши ответ в чат — у вас {config.QUIZ_ANSWER_SECONDS} секунд!",
            color=NEUTRAL,
        )
        kwargs = {}
        if question.image:
            embed.set_image(url="attachment://quiz.png")
            kwargs["file"] = discord.File(io.BytesIO(question.image), filename="quiz.png")
        try:
            await channel.send(embed=embed, **kwargs)
        except discord.HTTPException:
            log.warning("Не удалось задать вопрос викторины в #%s", channel)
            return False
        active = Active(question, time.time())
        self.active[channel.id] = active
        active.task = asyncio.create_task(self._timer(channel, active))
        self.timers.add(active.task)
        active.task.add_done_callback(self.timers.discard)
        guild["last_at"] = active.started
        # Перемещаем сыгранную карту в конец. Долгая серия по одной теме
        # не вытесняет историю остальных, а старые повторы из quiz.json схлопываются.
        recent = dict.fromkeys(guild.get("recent", []))
        recent.pop(question.history_key, None)
        recent[question.history_key] = None
        capacity = max(quiz.HISTORY_LIMIT, sum(map(len, quiz.LOCAL_QUESTIONS.values())))
        guild["recent"] = list(recent)[-capacity:]
        self.pending_cards.pop(channel.id)
        await self.store.save()
        log.info("Викторина в #%s: тема %s", channel, question.topic)
        return True

    async def _timer(self, channel, active: Active) -> None:
        try:
            await asyncio.sleep(config.QUIZ_ANSWER_SECONDS / 2)
            if self.active.get(channel.id) is not active:
                return
            try:
                await channel.send(f"💡 Подсказка: `{active.question.hint}`")
            except discord.HTTPException:
                pass
            await asyncio.sleep(config.QUIZ_ANSWER_SECONDS / 2)
            if self.active.get(channel.id) is active:
                self.active.pop(channel.id, None)
                if active.quip_task:
                    active.quip_task.cancel()
                question = active.question
                await channel.send(with_fact(random.choice(TIMEOUT_LINES).format(answer=question.answer), question),
                                   allowed_mentions=discord.AllowedMentions.none())
                if active.quip_considered:
                    await self.store.save()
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
    @app_commands.rename(topic="тема")
    @app_commands.describe(topic="Без выбора темы вопросы будут чередоваться")
    @app_commands.choices(topic=[app_commands.Choice(name=label, value=value)
                                 for value, label in {"mixed": "Все темы", **quiz.TOPICS}.items()])
    @app_commands.guild_only()
    async def quiz_now(self, interaction: discord.Interaction, topic: str = "mixed") -> None:
        channel_id = interaction.channel_id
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
        if not sent:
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
