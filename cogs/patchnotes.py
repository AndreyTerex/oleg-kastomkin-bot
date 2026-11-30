"""Патчноут Олежки: после обновления бота — пост в канале объявлений, что нового (changelog.py)."""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
from pathlib import Path

import aiohttp
import discord
from discord.ext import commands

import changelog
import config
from shared_state import SharedStateError
from storage import JsonStore
from utils import NEUTRAL

log = logging.getLogger("scrimbot.patchnotes")
RETRY_DELAYS = (30, 120, 300, 900)
# Доставка идёт в фоне и никого не задерживает: даём нейросети время на живую реплику Олежки
# (2 секунд почти никогда не хватало — в канал уходила заглушка).
COMMENT_TIMEOUT = 20
FALLBACK_COMMENT = "Я обновилась ♡ Вот что нового."


def build_embed(entries: list[tuple[int, str, list[str]]], comment: str | None) -> discord.Embed:
    version = entries[0][0]
    items = [item for _version, _date, entry_items in entries for item in entry_items]
    embed = discord.Embed(
        title=f"📝 Патчноут Олежки · v{version}",
        description=(comment + "\n\n" if comment else "") + "\n".join(f"• {item}" for item in items),
        color=NEUTRAL,
    )
    embed.set_footer(text="Если что-то сломалось — пишите админам, я всё передам ♡")
    return embed


class PatchNotes(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.store = JsonStore(Path(config.DATA_DIR) / "patchnotes.json")
        self.delivery_task: asyncio.Task | None = None
        self.save_pending = False
        self.failures: dict[int, str] = {}
        self.comment: str | None = None

    async def cog_load(self) -> None:
        self.store.load()

    async def cog_unload(self) -> None:
        if self.delivery_task is not None:
            self.delivery_task.cancel()
            await asyncio.gather(self.delivery_task, return_exceptions=True)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not config.PATCH_NOTES or (self.delivery_task is not None and not self.delivery_task.done()):
            return
        self.delivery_task = asyncio.create_task(self.deliver())

    async def deliver(self) -> None:
        for attempt in itertools.count():
            if await self.deliver_pending():
                return
            await asyncio.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])

    async def persist_marker(self) -> bool:
        if not self.save_pending:
            return True
        try:
            await self.store.save()
        except (OSError, SharedStateError) as error:
            log.warning("Патчноут уже отправлен, отметка не сохранена (%s). Повторю только сохранение.",
                        type(error).__name__)
            return False
        self.save_pending = False
        return True

    async def deliver_pending(self) -> bool:
        if not await self.persist_marker():
            return False
        latest = changelog.latest_version()
        complete = True
        recipients = tuple(self.bot.guilds)
        for guild in recipients:
            key = str(guild.id)
            seen = self.store.data.get(key)
            # Новая установка — рассказываем только о последнем обновлении, не обо всей истории.
            entries = changelog.entries_after(seen if seen is not None else latest - 1)
            if not entries:
                continue
            try:
                sent = await self.post(guild, entries)
            except discord.HTTPException as error:
                self.record_failure(guild.id, f"Discord HTTP {error.status}")
                complete = False
                continue
            except SharedStateError:
                self.record_failure(guild.id, "право записи в общую базу не подтверждено")
                complete = False
                continue
            except (aiohttp.ClientError, OSError, TimeoutError) as error:
                self.record_failure(guild.id, type(error).__name__)
                complete = False
                continue
            if not sent:
                self.record_failure(guild.id, "нет канала объявлений (ANNOUNCE_CHANNEL_ID)")
                complete = False
                continue
            self.failures.pop(guild.id, None)
            self.store.data[key] = entries[0][0]
            self.save_pending = True
            if not await self.persist_marker():
                return False
        return complete

    def record_failure(self, guild_id: int, reason: str) -> None:
        if self.failures.get(guild_id) != reason:
            self.failures[guild_id] = reason
            log.warning("Патчноут для сервера %s отложен (%s). Повторю в фоне.", guild_id, reason)

    async def post(self, guild: discord.Guild, entries) -> bool:
        stats = self.bot.get_cog("Stats")
        channel = stats.announce_channel(guild.id) if stats is not None else None
        if channel is None:
            return False
        version = entries[0][0]
        if self.comment is None:
            self.comment = FALLBACK_COMMENT
            chat = self.bot.get_cog("Chat")
            if chat is not None and hasattr(chat, "oleg_line"):
                items = "; ".join(entries[0][2])
                try:
                    async with asyncio.timeout(COMMENT_TIMEOUT):
                        comment = await chat.oleg_line(
                            "Тебя только что обновили. Похвастайся всем в канале, что у тебя нового — коротко, 1–2 "
                            f"предложения, позови попробовать самое интересное. Что нового: {items}",
                            economy=True, limit=350,
                        )
                    if comment:
                        self.comment = comment
                except Exception as error:
                    log.debug("Комментарий к патчноуту недоступен (%s)", type(error).__name__)
        # В версиях discord.py с enforce_nonce Discord избегает дубля при недавней отправке.
        nonce = hashlib.blake2s(f"{guild.id}:{version}".encode(), digest_size=12).hexdigest()
        await channel.send(embed=build_embed(entries, self.comment),
                           allowed_mentions=discord.AllowedMentions.none(), nonce=nonce)
        log.info("Доставка патчноута v%d на сервер %s подтверждена Discord", version, guild.id)
        return True


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PatchNotes(bot))
