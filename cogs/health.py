"""/oleg-health — сводка здоровья Олега за сутки, ежедневный пост и уведомление о серьёзном сбое.

- /oleg-health (только админы, ответ виден лишь вызвавшему): сколько ответов и какими моделями, отказы и таймауты,
  когда кончались суточные лимиты, сбои связи с Discord, базой и VPN и их длительность, кто владеет общей базой,
  сколько кнопок и команд не успели ответить.
- HEALTH_DAILY_HOUR (по умолчанию выключено): раз в сутки короткий пост в HEALTH_CHANNEL_ID или ALERT_CHANNEL_ID.
- Серьёзный сбой — 10+ минут без нейросетей или общей базы: одно сообщение владельцу бота в личку (или в канал
  тревог), не чаще раза в час; когда починится, то же сообщение дополняется строкой «починилось».

Счётчики — в health.py. Здесь только выборка состояния раз в 30 секунд и вывод.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import health
from health import HEALTH
from storage import shared_backend
from utils import NEUTRAL, WARNING
from vpn import VPN_CLIENT

log = logging.getLogger("scrimbot.health")

ALERT_COOLDOWN = 3600
SAVE_EVERY = 60


def vpn_broken() -> bool:
    """Как в /oleg-status: сбой — только у явно настроенного VPN, у которого нет рабочего сервера."""
    status = VPN_CLIENT.status()
    return bool(status["enabled"] and status.get("required", True)) and not (
        status["running"] and VPN_CLIENT.current is not None)


def database_state(bot) -> tuple[bool, float | None]:
    backend = shared_backend(config.DATA_DIR)
    if backend is not None:
        return bool(getattr(backend, "failed", False)), None
    offline = getattr(bot, "offline_since", None)
    return bool(offline), offline


def limited_models(client, now: float) -> dict[str, float]:
    """Модели на суточном лимите: label → до какого времени."""
    blocked = getattr(client, "_blocked_until", {}) or {}
    daily = getattr(client, "_blocked_daily", {}) or {}
    return {label: until for label, until in blocked.items() if until > now and daily.get(label)}


def database_text(bot) -> str:
    backend = shared_backend(config.DATA_DIR)
    offline = getattr(bot, "offline_since", None)
    if backend is not None:
        me = f"`oleg:{getattr(backend, 'instance_id', '?')}`"
        if getattr(backend, "failed", False):
            return f"⚠️ Связь с базой потеряна, запись остановлена (этот экземпляр {me})."
        route = "через VPN бота" if getattr(backend, "via_tunnel", False) else "напрямую"
        return (f"Владеет **этот** экземпляр {me}, связь {route}. "
                "Второй, если запущен, ждёт в резерве и в Discord не заходит.")
    if offline:
        return (f"⚠️ Недоступна с <t:{int(offline)}:f> — этот экземпляр работает на локальной копии. "
                "Второй, если запущен, ждёт в резерве.")
    if config.DATABASE_URL:
        return "Не подключена."
    return "Не используется: данные лежат в папке data/ этого компьютера."


def vpn_text() -> str:
    status = VPN_CLIENT.status()
    if not status["enabled"]:
        return "VPN бота выключен"
    if VPN_CLIENT.current is None:
        if not status.get("required", True):
            return "VPN на этом компьютере не найден — обычный интернет"
        return "⚠️ рабочего VPN-сервера нет — нейросети и база идут напрямую"
    return f"VPN: {status['server']} ({status['country'] or '—'})"


class Health(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.ready_seen = False
        self.alert_active = False
        self.alert_message: discord.Message | None = None
        self.alert_user_cache: discord.abc.User | None = None
        self.last_save = 0.0

    async def cog_load(self) -> None:
        path = Path(config.DATA_DIR) / health.HEALTH_FILE
        saved = await asyncio.to_thread(HEALTH.read, path)  # файл читаем в потоке, а счётчики трогаем в цикле
        HEALTH.attach(path, saved)
        HEALTH.meta.setdefault("since", time.time())
        self.sample.start()

    async def cog_unload(self) -> None:
        self.sample.cancel()
        try:
            HEALTH.save()
        except OSError:
            log.warning("Сводка здоровья не сохранилась при остановке")

    # --- Discord ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self.ready_seen = True
        HEALTH.set_state("discord", False)

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        HEALTH.set_state("discord", False)

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        if self.ready_seen:
            HEALTH.set_state("discord", True)

    # --- выборка состояния ------------------------------------------------------

    def chat_client(self):
        return getattr(self.bot.get_cog("Chat"), "client", None)

    def collect(self) -> None:
        now = time.time()
        broken, since = database_state(self.bot)
        HEALTH.set_state("database", broken, since)
        HEALTH.set_state("vpn", vpn_broken())
        client = self.chat_client()
        if client is not None and client.enabled:
            HEALTH.sample_llm(client.all_blocked(), limited_models(client, now))

    @tasks.loop(seconds=30)
    async def sample(self) -> None:
        try:
            self.collect()
        except Exception:
            log.exception("Сводка здоровья: выборка состояния не удалась")
        now = time.time()
        if now - self.last_save >= SAVE_EVERY:
            self.last_save = now
            try:
                payload = HEALTH.to_json()
                if HEALTH.path is not None:
                    await asyncio.to_thread(HEALTH.write, HEALTH.path, payload)
                    HEALTH.dirty = False
            except OSError as error:
                log.warning("Сводка здоровья не сохранилась (%s)", type(error).__name__)
        if not self.bot.is_ready():
            return
        await self.check_serious(now)
        await self.daily_if_due()

    @sample.before_loop
    async def _before_sample(self) -> None:
        await self.bot.wait_until_ready()

    # --- серьёзный сбой ------------------------------------------------------------

    async def check_serious(self, now: float) -> None:
        found = HEALTH.serious(now)
        if found and not self.alert_active:
            self.alert_active = True
            if now - float(HEALTH.meta.get("alert_at") or 0) < ALERT_COOLDOWN:
                return  # уже предупреждали недавно — без спама
            HEALTH.meta["alert_at"] = now
            HEALTH.dirty = True
            context = vpn_text() + "."
            self.alert_message = await self.notify(health.serious_text(found, context))
        elif not found and self.alert_active:
            self.alert_active = False
            message, self.alert_message = self.alert_message, None
            if message is not None:
                try:
                    await message.edit(content=f"{message.content}\n✅ Починилось <t:{int(now)}:t>.")
                except discord.HTTPException:
                    pass

    async def alert_user(self) -> discord.abc.User | None:
        if self.alert_user_cache is not None:
            return self.alert_user_cache
        try:
            if config.HEALTH_ALERT_USER_ID:
                user = await self.bot.fetch_user(config.HEALTH_ALERT_USER_ID)
            else:
                app = await self.bot.application_info()
                user = app.team.owner if app.team and app.team.owner else app.owner
        except discord.HTTPException as error:
            log.warning("Не удалось узнать, кому писать о сбое: %s", error)
            return None
        self.alert_user_cache = user
        return user

    async def notify(self, text: str) -> discord.Message | None:
        if config.HEALTH_ALERT_DM:
            user = await self.alert_user()
            if user is not None:
                try:
                    return await user.send(text[:1900])
                except discord.HTTPException as error:
                    log.warning("Не удалось написать о сбое в личку (%s) — пробую канал тревог", error)
        channel = self.bot.get_channel(config.HEALTH_CHANNEL_ID or config.ALERT_CHANNEL_ID)
        if channel is None:
            log.warning("Серьёзный сбой, но сообщить некуда: личка закрыта, канал тревог не задан")
            return None
        try:
            return await channel.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as error:
            log.warning("Не удалось сообщить о серьёзном сбое: %s", error)
            return None

    # --- ежедневный пост ------------------------------------------------------------

    async def daily_if_due(self) -> None:
        if config.HEALTH_DAILY_HOUR < 0:
            return
        local = datetime.now(config.TIMEZONE)
        today = local.strftime("%Y-%m-%d")
        if local.hour < config.HEALTH_DAILY_HOUR or HEALTH.meta.get("daily") == today:
            return
        HEALTH.meta["daily"] = today
        HEALTH.dirty = True
        channel = self.bot.get_channel(config.HEALTH_CHANNEL_ID or config.ALERT_CHANNEL_ID)
        if channel is None:
            log.warning("HEALTH_DAILY_HOUR задан, но канал для сводки не найден (HEALTH_CHANNEL_ID / ALERT_CHANNEL_ID)")
            return
        try:
            await channel.send(health.daily_text(HEALTH.summary())[:1900],
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as error:
            log.warning("Не удалось опубликовать сводку здоровья: %s", error)

    # --- /oleg-health ------------------------------------------------------------------

    def health_embed(self) -> discord.Embed:
        try:
            self.collect()  # самое свежее состояние, не ждать выборки
        except Exception:
            log.exception("Сводка здоровья: выборка состояния не удалась")
        now = time.time()
        summary = HEALTH.summary(now)
        embed = discord.Embed(title="Здоровье Олега за сутки", description=health.verdict(summary),
                              color=WARNING if summary.serious else NEUTRAL)
        embed.add_field(name="Нейросети", value=health.replies_text(summary)[:1024], inline=False)
        embed.add_field(name="Суточные лимиты", value=health.limits_text(summary)[:1024], inline=False)
        embed.add_field(name="Сбои связи", value=health.outages_text(summary)[:1024], inline=False)
        embed.add_field(name="Не успели ответить", value=health.expired_text(summary)[:1024], inline=False)
        embed.add_field(name="Общая база", value=database_text(self.bot)[:1024], inline=False)
        embed.add_field(name="Этот экземпляр", value=vpn_text()[:1024], inline=False)
        footer = [f"Запусков бота за сутки: {summary.starts}"]
        since = HEALTH.meta.get("since")
        if isinstance(since, (int, float)) and now - since < health.WINDOW:
            footer.append(f"данные собираются с {datetime.fromtimestamp(since, config.TIMEZONE):%d.%m %H:%M}")
        footer.append("состояние прямо сейчас — /oleg-status")
        embed.set_footer(text=" · ".join(footer))
        return embed

    @app_commands.command(name="oleg-health", description="Сводка здоровья Олега за сутки: ответы, отказы, сбои связи")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def health_command(self, interaction: discord.Interaction) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Команда только для администраторов сервера.", ephemeral=True)
            return
        await interaction.response.send_message(embed=self.health_embed(), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Health(bot))
