"""Мемы про сервер: «Олег, кинь мем», «сделай мем про Геру», иногда — сама в болтливом канале.

Код собирает настоящие факты (реплики из свежего чата, цифры кастомок, сбор, потные и заечки, память Олежки)
и по истории мемов сервера выбирает героя, зацепку и формат, которых давно не было (meme_mix.py).
Нейросеть пишет три варианта подписи, берём лучший; картинку рисует memes.py.
Тех, кто попросил не подкалывать (/oleg-ignore-me), на мемах нет — ни на картинке, ни в подписи, ни в «скриншоте».
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import random
import re
import time

import aiohttp
import discord
from discord.ext import commands

import feedback
import lobby_requests
import meme_mix
import memes
import stats as stats_module
import sweat
from champions import POOL, ChampionsUnavailable
from llm import LLMUnavailable

log = logging.getLogger("scrimbot.memes")

REQUEST = re.compile(
    r"(?<!\w)(?:найди|покажи|скинь|кинь|пришли|подкинь|дай|давай|сделай|сделаешь|нарисуй|запили|замути|сгенерируй|"
    r"сваргань|придумай|го|можно)\s+(?:(?:мне|нам|пожалуйста|пж|плиз|свежий|новый|ещё|еще|какой-нибудь|смешной)\s+){0,3}"
    r"мем(?:ы|чик\w*|ас\w*)?(?!\w)",
    re.IGNORECASE,
)
MEME_WORD = re.compile(r"(?<!\w)мем(?:ы|чик\w*|ас\w*)?(?!\w)", re.IGNORECASE)
NO_MEME = re.compile(
    r"(?<!\w)(?:не|без)\s+(?:(?:надо|нужно|хочу|хотим|давай|дайте|кидай(?:те)?|скидывай|посылай|присылай|"
    r"показывай|делай|рисуй|мне|нам|пожалуйста)\s+){0,4}мем(?:ы|ов|чик\w*)?(?!\w)",
    re.IGNORECASE,
)
SUBJECT = re.compile(r"(?<!\w)(?:про|об?|на\s+тему)\s+(?P<subject>.{2,80})", re.IGNORECASE)
REQUEST_COOLDOWN = 45  # по запросу — не чаще раза в 45 с на канал
CHANNEL_COOLDOWN = 40 * 60  # сама — не чаще раза в 40 минут
CHAT_CHANCE = 0.015
QUIZ_CHANCE = 0.2
GENERATION_TIMEOUT = 45  # три варианта подписи и картинки; у самой нейросети свой срок
HISTORY_KEY = "meme_history"
STATS_DAYS = 90
# Эти форматы — про самого героя: картинка всегда его аватарка, а не то, что назвала модель.
OWN_PICTURE = ("quote", "news", "statcard")
SPLASH_URL = "https://ddragon.leagueoflegends.com/cdn/img/champion/splash/{champion_id}_0.jpg"
PICTURE_BYTES = 6 * 1024 * 1024
MAKE_VERB = re.compile(
    r"(?<!\w)(?:сделай|сделаешь|нарисуй|запили|замути|сгенерируй|сваргань|придумай|кинь|скинь|пришли|"
    r"подкинь|покажи|дай|давай|нужен|хочу|хотим)(?!\w)", re.IGNORECASE,
)
SELF_WORD = re.compile(r"^(?:меня|себя|мне|себе)$", re.IGNORECASE)
LOWEST = re.compile(r"(?:низк|худш|меньш|хуже)\w*\s+винрейт|(?:самый|самого)\s+(?:слаб|нуб|рак)", re.IGNORECASE)
HIGHEST = re.compile(r"(?:высок|лучш|больш)\w*\s+винрейт|(?:самый|самого)\s+(?:потн|сильн|трайхард)",
                     re.IGNORECASE)
NO_MODEL_LINE = "Нейросеть сейчас не отвечает — мем придумаю чуть позже."
BUSY_LINE = "Погоди, ещё рисую прошлый мем ⏳"
COOLDOWN_LINE = "Дай полминутки, только что нарисовала — потом сделаю ещё."
VOWELS = "aeiouy"
OPTED_OUT_LINE = "Про этого человека мемы не делаю — он просил его не трогать."


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zа-я]", "", (text or "").casefold().replace("ё", "е"))


class Memes(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.enabled = os.getenv("OLEG_MEMES", "1").strip().lower() not in ("0", "off", "no", "false")
        self.last_sent: dict[int, float] = {}
        self.busy: set[int] = set()
        self.pending: set[asyncio.Task] = set()
        self._session: aiohttp.ClientSession | None = None
        self._local_history: dict = {}

    async def cog_unload(self) -> None:
        for task in tuple(self.pending):
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)
        if self._session is not None and not self._session.closed:
            await self._session.close()

    # --- когда делать мем --------------------------------------------------------

    def chat(self):
        return self.bot.get_cog("Chat") if self.enabled else None

    def mode(self, channel, author_id: int | None) -> str:
        chat = self.chat()
        guild = getattr(channel, "guild", None)
        if chat is None or guild is None or guild.me is None or not chat.client.enabled:
            return "off"
        if (author_id is not None and chat.opted_out(author_id)) or chat.is_quiet(channel.id):
            return "off"
        permissions = channel.permissions_for(guild.me)
        can_send = (permissions.send_messages_in_threads if isinstance(channel, discord.Thread)
                    else permissions.send_messages)
        return chat.mode_for(channel) if can_send and permissions.attach_files else "off"

    async def maybe_chat_meme(self, message: discord.Message, *, called: bool) -> bool:
        """True — сообщение обработано здесь (мем или отказ), обычный ответ Олега не нужен."""
        if message.author.bot or not self.enabled:
            return False
        text = message.content or ""
        if NO_MEME.search(text):
            return False
        mode = self.mode(message.channel, message.author.id)
        if mode not in ("chatty", "called"):
            return False
        # «сделай мем про Геру», «про меня мем сделай», «мем про потных?» — глагол может стоять где угодно.
        explicit = called and bool(REQUEST.search(text) or (MEME_WORD.search(text) and (
            MAKE_VERB.search(text) or len(text.split()) <= 3 or SUBJECT.search(text))))
        if not explicit and (called or mode != "chatty" or random.random() >= CHAT_CHANCE):
            return False
        now = time.monotonic()
        channel_id = message.channel.id
        wait = REQUEST_COOLDOWN if explicit else CHANNEL_COOLDOWN
        if channel_id in self.busy or now - self.last_sent.get(channel_id, -wait) < wait:
            if explicit:
                # Молчание выглядит как сбой — коротко объясняем.
                await self._say(message, BUSY_LINE if channel_id in self.busy else COOLDOWN_LINE)
            return explicit
        subject = SUBJECT.search(text) if explicit else None
        self.schedule(message.channel, message, subject["subject"] if subject else "", explicit=explicit)
        return True

    async def maybe_quiz_meme(self, channel, *, topic: str, answer: str, winner_id: int | None) -> None:
        """Иногда победителю викторины — демотиватор с его аватаркой."""
        if winner_id is None or random.random() >= QUIZ_CHANCE or self.mode(channel, winner_id) != "chatty":
            return
        now = time.monotonic()
        if channel.id in self.busy or now - self.last_sent.get(channel.id, -CHANNEL_COOLDOWN) < CHANNEL_COOLDOWN:
            return
        member = channel.guild.get_member(winner_id)
        if member is None:
            return
        task = (f"{member.display_name} первым ответил в викторине: правильный ответ «{answer}». "
                "Сделай про это демотиватор с его аватаркой — по-доброму, как награда знатоку.")
        self.schedule(channel, None, task, explicit=False, hero=member)

    def schedule(self, channel, message, subject: str, *, explicit: bool, hero=None) -> None:
        self.busy.add(channel.id)
        self.last_sent[channel.id] = time.monotonic()
        task = asyncio.create_task(self._make_and_send(channel, message, subject, explicit, hero))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    # --- изготовление ------------------------------------------------------------

    async def _make_and_send(self, channel, message, subject: str, explicit: bool, hero) -> None:
        chat = self.chat()
        try:
            async with channel.typing() if explicit else _null():
                made = await asyncio.wait_for(self._make(chat, channel, message, subject, hero, explicit=explicit),
                                              GENERATION_TIMEOUT)
            if isinstance(made, str):
                if explicit:
                    await self._say(message, made)
                return
            image, plan = made
            if self.mode(channel, getattr(getattr(message, "author", None), "id", None)) == "off":
                return
            file = discord.File(io.BytesIO(image), filename="oleg-meme.png")
            if message is not None and explicit:
                sent = await message.reply(file=file, mention_author=False,
                                           allowed_mentions=discord.AllowedMentions.none())
            else:
                sent = await channel.send(file=file, allowed_mentions=discord.AllowedMentions.none())
            self.last_sent[channel.id] = time.monotonic()
            # Реакции на мем копятся в отзывах (feedback.py): какие форматы и темы заходят этой компании.
            caption = " / ".join(part for part in (getattr(plan, "hook", ""), plan.top, plan.bottom) if part)
            if chat is not None and feedback.remember(getattr(chat, "store", None), channel.guild.id, sent, kind="meme",
                                                      text=caption, channel_id=channel.id, format=plan.format,
                                                      topic=feedback.topic_of(caption)):
                await chat.save_reply_history()
            log.info("Мем в #%s: %s, «%s»", channel, plan.format, plan.top)
        except (LLMUnavailable, TimeoutError):
            if explicit:
                await self._say(message, NO_MODEL_LINE)
        except (discord.HTTPException, aiohttp.ClientError, OSError) as error:
            log.warning("Мем не отправлен в #%s (%s)", channel, type(error).__name__)
        finally:
            self.busy.discard(channel.id)

    async def _make(self, chat, channel, message, subject: str, hero, *, explicit: bool = True):
        guild = channel.guild
        lines, speakers = await self._history(chat, message)
        people = self._people(chat, message, speakers, hero)
        author = getattr(message, "author", None)
        named = self._named_target(subject, guild, chat, author=author)
        if named is False:
            return OPTED_OUT_LINE
        if named is not None:
            people.setdefault(named.id, named)
        if not people:
            return "Не вижу, про кого тут делать мем, — поболтайте немного, и я придумаю."
        banned = _banned_names(chat, guild)
        lines = [line for line in lines if not _mentions(line, banned)]
        chat_pairs = [pair for pair in map(_split_line, lines) if pair]
        persons = self._persons(chat, guild, people, chat_pairs)
        facts = meme_mix.build_facts(persons, chat_pairs)
        forced_hero, kind, order = None, None, ""
        if hero is not None:
            forced_hero, kind = hero.id, "quiz"
            facts += meme_mix.build_facts([], [], order=subject, order_hero=hero.id, order_kind="quiz",
                                          heroes=[p for p in persons if p.id == hero.id])
        elif named is not None:
            forced_hero = named.id
            order = f"Мем заказали про {named.display_name}. Он и должен быть героем мема."
            if not any(fact.hero_id == named.id for fact in facts):
                facts.append(meme_mix.Fact(
                    "order", named.id, _one_line(named.display_name),
                    f"Мем заказали про {named.display_name}; свежих фактов о нём нет — шути про то, как он играет "
                    "кастомки с друзьями, без выдуманных событий"))
        elif subject:
            kind, order = "order", f"Мем заказали на тему: {subject}"
            requester = author.id if author is not None and author.id in people else None
            facts += meme_mix.build_facts([], [], order=order, order_hero=requester, heroes=persons)
        if not facts:
            facts = [meme_mix.Fact("order", p.id, p.name, f"{p.name} сейчас болтает в чате сервера") for p in persons]
        history = self._meme_history(chat, guild.id)
        fact, fmt = meme_mix.choose(facts, history, hero_id=forced_hero, kind=kind)
        used = [h.get("top", "") for h in history if h.get("hero") == fact.hero_id and h.get("top")][-3:]
        prompt = _prompt(fact, fmt, facts, lines, people, order, used)
        # Что заходит этой компании (реакции на прошлые мемы) — подсказка модели, не приказ.
        taste = feedback.meme_hint(getattr(chat, "store", None), guild.id, memes.FORMATS)
        if taste:
            prompt = f"<taste>{taste}</taste>\n\n{prompt}"
        # Заказанный мем («Олег, кинь мем») может взять и сильные модели с маленьким суточным лимитом.
        reply = await chat.client.complete(
            memes.SYSTEM, prompt, temperature=1.0, economy=not explicit,
            validate=lambda text: bool(memes.parse_variants(text, fmt, quotes=fact.quotes, banned=banned)[0]))
        plans, best = memes.parse_variants(reply.text, fmt, quotes=fact.quotes, banned=banned)
        plan = meme_mix.pick_best(plans, best, fact, [h.get("top", "") for h in history])
        if plan is None:
            return "Не придумалось — попробуй ещё раз."
        plan = memes.with_facts(plan, window=fact.window, rows=fact.rows)
        star = people.get(fact.hero_id)
        first, second, shown = await self._pictures(plan, star, people, (named, hero, author))
        log.info("Мем: модель %s, %s про %s (%s), вариантов %d, картинка «%s»",
                 reply.model, fmt, fact.hero, fact.kind, len(plans), plan.picture)
        image = await asyncio.to_thread(memes.render, plan, first, second, author=shown)
        meme_mix.remember(history, fact, fmt, plan.caption)
        saver = getattr(chat, "save_reply_history", None)
        if saver is not None:
            await saver()  # тот же oleg.json; ошибки записи он сам переживает
        return image, plan

    async def _pictures(self, plan, star, people, fallbacks):
        """Картинки мема и имя автора. Свои форматы — аватарка героя; иначе то, что назвала модель."""
        first, shown = None, _one_line(star.display_name) if star is not None else ""
        if plan.format not in OWN_PICTURE and plan.picture:
            first, _named_as = await self._picture(plan.picture, people)
        # Модель назвала не того или не то («трон», «тапок»): картинка — тот, про кого мем, иначе заказчик.
        for member in (star, *fallbacks):
            if first is not None:
                break
            if member is not None and member.id in people:
                first = await _avatar(member)
        if first is None:
            first, _ = await self._random_champion()
        second = None
        if plan.format in ("versus", "drake"):
            second = (await self._picture(plan.picture2, people))[0] or (await self._random_champion())[0]
        return first, second, shown

    @staticmethod
    async def _history(chat, message) -> tuple[list[str], dict]:
        if message is None:
            return [], {}
        try:
            return await chat.collect_history(message)
        except (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError):
            return [], {}

    @staticmethod
    def _people(chat, message, speakers, hero) -> dict[int, discord.Member]:
        """Участники свежего разговора, которых можно изображать."""
        people: dict[int, discord.Member] = {}
        if hero is not None and not chat.opted_out(hero.id):
            people[hero.id] = hero
        if message is not None:
            for member in (message.author, *speakers.values(), *getattr(message, "mentions", ())):
                if isinstance(member, discord.Member) and not member.bot and not chat.opted_out(member.id):
                    people.setdefault(member.id, member)
        return people

    def _persons(self, chat, guild, people, chat_pairs) -> list[meme_mix.Person]:
        """Настоящие факты о каждом: что писал, цифры кастомок, серия, соперник, сбор, память."""
        stats_cog = self.bot.get_cog("Stats")
        games: list[dict] = []
        if stats_cog is not None:
            try:
                games = stats_cog.stats.games_since(guild.id, time.time() - STATS_DAYS * 86400)
            except (ValueError, KeyError, AttributeError):
                games = []
        lobby = self._lobby_notes(guild)
        day_ago = time.time() - 86400
        persons = []
        for member in people.values():
            name = _one_line(member.display_name)
            record = chat.player_stats(guild.id, member.id)
            day = [g for g in games if g.get("at", 0) >= day_ago and member.id in g["winners"] + g["losers"]]
            nemesis = ""
            if games:
                rival, _victim = stats_module.rivals(games, member.id)
                other = guild.get_member(rival.user_id) if rival is not None else None
                if other is not None and not chat.opted_out(other.id):
                    nemesis = f"{_one_line(other.display_name)} ({rival.wins}:{rival.losses})"
            has_games = record is not None and getattr(record, "games", 0) > 0
            persons.append(meme_mix.Person(
                id=member.id, name=name, said=[text for who, text in chat_pairs if who == name], record=record,
                results=[won for won, _delta in stats_module.player_games(games, member.id)],
                today=(sum(member.id in g["winners"] for g in day), len(day)), nemesis=nemesis,
                sweat=(sweat.title(record) or "") if has_games else "",
                chill=has_games and sweat.is_chill(record),
                lobby=lobby.get(member.id, ""), memory=list(chat.memory.about(guild.id, member.id)),
            ))
        return persons

    def _lobby_notes(self, guild) -> dict[int, str]:
        """Кто как записан на ближайший сбор."""
        lobby_cog = self.bot.get_cog("Lobby")
        if lobby_cog is None:
            return {}
        try:
            found = lobby_cog.latest_open_record(guild)
        except (KeyError, AttributeError, TypeError):
            return {}
        if not found:
            return {}
        record = found[1]
        when = f"на {record['time']}" if record.get("time") else "ближайший"
        going, target = len(record.get("in") or []), record.get("target")
        texts = {
            "in": f"записался играть на сбор {when}" + (f" (пока записались {going} из {target})" if target else ""),
            "sub": f"записан в запас на сбор {when}",
            "out": f"отметил, что не сможет прийти на сбор {when}",
        }
        notes = {}
        for key, text in texts.items():
            for user_id in record.get(key) or []:
                try:
                    notes[int(user_id)] = text
                except (TypeError, ValueError):
                    continue
        return notes

    def _meme_history(self, chat, guild_id: int) -> list[dict]:
        """Последние мемы сервера (герой, зацепка, формат, подпись) — в oleg.json, рядом с историей реплик."""
        store = getattr(chat, "store", None)
        data = store.data if store is not None else self._local_history
        return data.setdefault(HISTORY_KEY, {}).setdefault(str(guild_id), [])

    @staticmethod
    def _named_target(subject: str, guild, chat, *, author=None):
        """Участник из «мем про Геру», «про меня», «про самый низкий винрейт».
        None — не участник; False — он просил его не трогать."""
        if not subject:
            return None
        ids = [int(value) for value in re.findall(r"<@!?(\d+)>", subject)]
        candidates = [m for m in guild.members if not m.bot]
        words = re.findall(r"\w+", subject)
        found = []
        if ids:
            found = [m for m in candidates if m.id == ids[0]]
        elif words and SELF_WORD.match(words[0]) and author is not None:
            found = [author]
        elif LOWEST.search(subject) or HIGHEST.search(subject):
            found = _stats_extreme(chat, guild, candidates, lowest=bool(LOWEST.search(subject)))
        else:
            for word in words[:4]:
                found = _find_members(word, candidates)
                if len(found) == 1:
                    break
            found = found if len(found) == 1 else []
        if not found:
            return None
        return False if chat.opted_out(found[0].id) else found[0]

    async def _random_champion(self) -> tuple[bytes | None, str]:
        try:
            champions = await POOL.all()
        except ChampionsUnavailable:
            return None, ""
        champion = random.choice(champions) if champions else None
        if champion is None:
            return None, ""
        return await self._download(SPLASH_URL.format(champion_id=champion.id)), champion.name

    async def _picture(self, name: str, people: dict[int, discord.Member]) -> tuple[bytes | None, str]:
        """Аватарка участника из списка или арт чемпиона; иначе None."""
        if not name:
            return None, ""
        key = _norm(name)
        matched = _find_members(name, list(people.values())) if key else []
        if len(matched) == 1:
            return await _avatar(matched[0]), matched[0].display_name
        for member in people.values():
            if key and key in {_norm(member.display_name), _norm(member.name),
                               _norm(getattr(member, "global_name", None) or "")}:
                return await _avatar(member), member.display_name
        try:
            champions = await POOL.all()
        except ChampionsUnavailable:
            return None, name
        champion = next((c for c in champions if _norm(c.name) == key or _norm(c.id) == key), None)
        if champion is None:
            return None, name
        return await self._download(SPLASH_URL.format(champion_id=champion.id)), champion.name

    async def _download(self, url: str) -> bytes | None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        try:
            async with self._session.get(url) as response:
                if response.status != 200:
                    return None
                # read(n) отдаёт только то, что уже пришло (~16 КБ), — обрезанный JPEG выходил серым квадратом.
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data += chunk
                    if len(data) > PICTURE_BYTES:
                        return None
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError, OSError):
            return None

    @staticmethod
    async def _say(message, text: str) -> None:
        if message is None:
            return
        try:
            await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass


def _one_line(text: str) -> str:
    """Ник так же, как его пишет история чата (one_line в cogs/chat.py)."""
    return " ".join((text or "").split()).replace("<", "‹").replace(">", "›")


def _split_line(line: str) -> tuple[str, str] | None:
    """«Ник ↪ Кому: текст» из истории чата → (ник, текст); паузы и пустое — None."""
    if line.startswith("— прошло"):
        return None
    who, sep, text = line.partition(": ")
    if not sep or not text.strip():
        return None
    who = who.split(" ↪ ")[0]
    return (memes.OLEG_NAME if who == "Олег (ты)" else who), text.strip()


def _banned_names(chat, guild) -> tuple[str, ...]:
    """Ники тех, кто попросил не трогать: их нет ни в подписях, ни в «скриншотах» переписки."""
    names = set()
    for member in getattr(guild, "members", ()):
        if getattr(member, "bot", False) or not chat.opted_out(member.id):
            continue
        for name in (member.display_name, member.name, getattr(member, "global_name", None)):
            if name and len(name.strip()) >= 3:
                names.add(name.strip())
    return tuple(sorted(names))


def _mentions(text: str, names) -> bool:
    lowered = text.casefold()
    return any(name.casefold() in lowered for name in names)


def _prompt(fact, fmt: str, facts, lines: list[str], people, order: str, used=()) -> str:
    """Задание модели: уже выбранные герой, зацепка и формат плюс фон, на котором шутка понятнее."""
    more = [f.text for f in facts if f.hero_id == fact.hero_id and f.kind != fact.kind][:4]
    names = ", ".join(_one_line(m.display_name) for m in people.values())
    parts = [
        f"<hero>{fact.hero}</hero>",
        f"<fact>{fact.text}</fact>",
        ("<more>Ещё о герое (фон, не тема мема):\n" + "\n".join(f"- {t}" for t in more) + "\n</more>") if more else "",
        ("<quotes>\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(fact.quotes)) + "\n</quotes>")
        if fmt == "quote" else "",
        ("<window>\n" + "\n".join(f"{w}: {t}" for w, t in fact.window) + "\n</window>") if fmt == "chat" else "",
        ("<rows>\n" + "\n".join(f"{label}: {value}" for label, value in fact.rows) + "\n</rows>")
        if fmt == "statcard" else "",
        f"<people>{names}</people>",
        ("<chat>Свежий чат (фон, не тема мема):\n" + "\n".join(lines[-12:]) + "\n</chat>") if lines else "",
        f"<order>{order}</order>" if order else "",
        ("<used>Эти мемы про героя уже были — не повторяй ни их слов, ни их мысли:\n"
         + "\n".join(f"- {caption}" for caption in used) + "\n</used>") if used else "",
        memes.plan_prompt(fmt),
    ]
    return "\n\n".join(part for part in parts if part)


def _find_members(name: str, candidates) -> list:
    """Участник по нику, его первому слову или по-русски склонённому сокращению: «Костю» → «Костяныч (Токс)»."""
    found = lobby_requests.matching_members(name, candidates)
    if found:
        return found
    key = lobby_requests.normalize(name)
    stem = key.rstrip(VOWELS)
    if len(stem) < 4:
        return []
    return [m for m in candidates if any(nick.startswith(stem) for nick in lobby_requests.name_keys(m))]


def _stats_extreme(chat, guild, candidates, *, lowest: bool) -> list:
    """Самый низкий или высокий винрейт в кастомках (от 5 каток)."""
    rated = []
    for member in candidates:
        record = chat.player_stats(guild.id, member.id)
        if record is not None and record.games >= 5 and not chat.opted_out(member.id):
            rated.append((record.winrate, member))
    if not rated:
        return []
    return [min(rated, key=lambda item: item[0])[1] if lowest else max(rated, key=lambda item: item[0])[1]]


async def _avatar(member) -> bytes | None:
    try:
        return await member.display_avatar.replace(size=512, static_format="png").read()
    except (discord.HTTPException, AttributeError, OSError, ValueError):
        return None


class _null:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Memes(bot))
