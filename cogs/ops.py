"""Эксплуатация бота: /oleg-status, тревоги в админ-канал, ежедневные бэкапы data/ и сторожевой таймер.

- /oleg-status (только админы, ответ виден лишь вызвавшему): нейросети и их лимиты, VPN, аптайм,
  последние ошибки и последний бэкап.
- Тревоги в ALERT_CHANNEL_ID: ошибки в логах (не чаще раза в 10 минут), VPN не работает дольше 10 минут,
  все нейросети на лимите — и сообщение, когда всё починилось.
- Раз в сутки копия data/*.json в data/backups/ГГГГ-ММ-ДД, хранятся последние BACKUP_KEEP.
- Сторожевой таймер: если цикл событий завис на 3 минуты или Discord недоступен дольше
  WATCHDOG_DISCONNECT_MINUTES, процесс завершается, и Docker (restart: unless-stopped) поднимает его заново.
  Для Docker HEALTHCHECK бот раз в 20 секунд обновляет файл data/heartbeat.

Секретов здесь нет и быть не должно: из текста ошибок вырезаются IP-адреса, ссылки и uuid.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import datasync
from llm import PRIORITY_TITLES, REQUEST, daily_limit, reserve
import feedback
import netroute
from storage import shared_backend
from utils import NEUTRAL, WARNING
from vpn import VPN_CLIENT

log = logging.getLogger("scrimbot.ops")

STARTED_AT = time.time()
HEARTBEAT_FILE = "heartbeat"
LOOP_STALL_SECONDS = 180
ERROR_ALERT_EVERY = 600
VPN_DOWN_ALERT_AFTER = 600
LLM_DOWN_ALERT_AFTER = 300

_IP = re.compile(r"\b(?!127\.0\.0\.1\b)\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_KEYISH = re.compile(r"\b(key|token|password|pass|secret|auth)=\S+", re.I)


def sanitize(text: str, limit: int = 220) -> str:
    """Текст ошибки для Discord: без адресов, ссылок, uuid и ключей, одной строкой."""
    text = _URL.sub("<ссылка>", text)
    text = _UUID.sub("<uuid>", text)
    text = _IP.sub("<адрес>", text)
    text = _KEYISH.sub(lambda m: f"{m.group(1)}=<скрыто>", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ErrorBuffer(logging.Handler):
    """Запоминает последние ошибки из логов — для /oleg-status и тревог."""

    def __init__(self, size: int = 20) -> None:
        super().__init__(level=logging.ERROR)
        self.recent: deque[tuple[float, str]] = deque(maxlen=size)
        self.unreported = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == log.name:
            return  # не тревожим о сбоях самих тревог
        try:
            text = record.getMessage().splitlines()[0] if record.getMessage() else ""
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                text = f"{text} ({type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''})"
            self.recent.append((record.created, f"{record.name}: {sanitize(text)}"))
            self.unreported += 1
        except Exception:
            pass


class Outage:
    """Что-то сломано дольше порога → «down» один раз; починилось после тревоги → «up» один раз."""

    def __init__(self, threshold: float) -> None:
        self.threshold = threshold
        self.since: float | None = None
        self.alerted = False

    def update(self, broken: bool, now: float) -> str | None:
        if broken:
            if self.since is None:
                self.since = now
            if not self.alerted and now - self.since >= self.threshold:
                self.alerted = True
                return "down"
            return None
        self.since = None
        if self.alerted:
            self.alerted = False
            return "up"
        return None


def backups_dir(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / "backups"


_SNAPSHOT_UNSET = object()


def make_backup(data_dir: str | os.PathLike[str], day: str, keep: int,
                shared_snapshot=_SNAPSHOT_UNSET) -> Path | None:
    """Копирует data/*.json в data/backups/<day>; удаляет старые копии сверх keep. None — если копия уже есть."""
    target = backups_dir(data_dir) / day
    if target.exists():
        return None
    files = sorted(Path(data_dir).glob("*.json"))
    backend = shared_backend(data_dir)
    snapshot = ((backend.snapshot() if backend is not None else None)
                if shared_snapshot is _SNAPSHOT_UNSET else shared_snapshot)
    tmp = target.with_name(f".{day}.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for path in files:
        if snapshot is not None and path.name in datasync.SYNC_FILES:
            continue
        shutil.copy2(path, tmp / path.name)
    if snapshot is not None:
        for name, value in snapshot.items():
            (tmp / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    prune_backups(data_dir, keep)
    return target


def prune_backups(data_dir: str | os.PathLike[str], keep: int) -> None:
    days = sorted(p for p in backups_dir(data_dir).iterdir() if p.is_dir() and not p.name.startswith("."))
    for old in days[: max(0, len(days) - keep)]:
        shutil.rmtree(old, ignore_errors=True)


def last_backup(data_dir: str | os.PathLike[str]) -> tuple[str, float] | None:
    root = backups_dir(data_dir)
    if not root.exists():
        return None
    days = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not days:
        return None
    return days[-1].name, days[-1].stat().st_mtime


def usage_hint(provider, used: int, rejected: int = 0) -> str:
    """Запросы за сегодня (из суточного лимита, если он известен) и сколько ответов модели забраковали."""
    limit = daily_limit(provider)
    parts = [f"{used}/{limit} сегодня" if limit is not None else f"{used} сегодня" if used else ""]
    if rejected:
        parts.append(f"брак {rejected}")
    return " · ".join(part for part in parts if part)


def budget_lines(client) -> list[str]:
    """Остаток суточного лимита сильных моделей и сколько из него держим для прямых вопросов."""
    lines = []
    for provider in client.providers:
        limit = daily_limit(provider)
        if limit is None or not provider.scarce:
            continue
        left = client.budget_left(provider)
        held = min(reserve(limit, REQUEST), left)
        lines.append(f"`{provider.model}` — осталось ~{left} из {limit}"
                     + (f", {held} держу для вопросов" if held else ""))
    return lines


def last_reply_text(client) -> str:
    last = getattr(client, "last_reply", None)
    if last is None:
        return "с запуска ещё не отвечала"
    text = f"`{last.model}` <t:{int(last.at)}:R> · {PRIORITY_TITLES.get(last.priority, '—')}"
    if last.rejected:
        text += f" · до этого забраковала {last.rejected}"
    return text


def uptime_text(seconds: float) -> str:
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин"


class Ops(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.errors = ErrorBuffer()
        self.vpn_outage = Outage(VPN_DOWN_ALERT_AFTER)
        self.offline_reported = False
        self.llm_outage = Outage(LLM_DOWN_ALERT_AFTER)
        self.last_error_alert = 0.0
        self.beat = time.monotonic()
        self.disconnected_since: float | None = time.monotonic()
        self._stop = threading.Event()

    async def cog_load(self) -> None:
        logging.getLogger().addHandler(self.errors)
        self.heartbeat.start()
        self.checks.start()
        if config.WATCHDOG_DISCONNECT_MINUTES:
            threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    async def cog_unload(self) -> None:
        logging.getLogger().removeHandler(self.errors)
        self.heartbeat.cancel()
        self.checks.cancel()
        self._stop.set()

    # --- сторожевой таймер ------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self.disconnected_since = None

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        self.disconnected_since = None

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        if self.disconnected_since is None:
            self.disconnected_since = time.monotonic()

    @tasks.loop(seconds=20)
    async def heartbeat(self) -> None:
        self.beat = time.monotonic()
        try:
            (Path(config.DATA_DIR) / HEARTBEAT_FILE).touch()
        except OSError:
            pass

    def _watchdog(self) -> None:
        limit = config.WATCHDOG_DISCONNECT_MINUTES * 60
        while not self._stop.wait(15):
            now = time.monotonic()
            if now - self.beat > LOOP_STALL_SECONDS:
                reason = f"бот завис: цикл событий не отвечает {now - self.beat:.0f} с"
            elif self.disconnected_since is not None and now - self.disconnected_since > limit:
                reason = f"нет связи с Discord {(now - self.disconnected_since) / 60:.0f} мин"
            else:
                continue
            log.critical("Сторожевой таймер: %s — перезапускаюсь", reason)
            logging.shutdown()
            os._exit(1)

    # --- тревоги и бэкапы ---------------------------------------------------

    def chat_client(self):
        chat = self.bot.get_cog("Chat")
        return getattr(chat, "client", None)

    def vpn_broken(self) -> bool:
        status = VPN_CLIENT.status()
        # Только явно настроенный VPN: автопоиск VPN компьютера, не нашедший его, — обычный интернет, а не сбой.
        return bool(status["enabled"] and status.get("required", True)) and not (
            status["running"] and VPN_CLIENT.current is not None)

    @tasks.loop(seconds=60)
    async def checks(self) -> None:
        await self.backup_if_due()
        if not config.ALERT_CHANNEL_ID or not self.bot.is_ready():
            return
        now = time.time()
        messages: list[str] = []

        change = self.vpn_outage.update(self.vpn_broken(), now)
        if change == "down":
            messages.append("🛑 **VPN не работает больше 10 минут** — Gemini недоступен, Олег отвечает слабыми моделями.")
        elif change == "up":
            status = VPN_CLIENT.status()
            messages.append(f"✅ VPN снова работает: {status['server']} ({status['country'] or '—'}).")

        offline = getattr(self.bot, "offline_since", None)
        if offline and not self.offline_reported:
            self.offline_reported = True
            messages.append(f"🛑 **Общая база недоступна** с <t:{int(offline)}:f> — Олег работает на локальной "
                            "копии данных. Когда база вернётся, он перенесёт сделанное и перезапустится на ней.")

        client = self.chat_client()
        if client is not None and client.enabled:
            change = self.llm_outage.update(client.all_blocked(), now)
            if change == "down":
                messages.append("🛑 **Все нейросети на лимите** — Олег молчит, пока не отпустит.")
            elif change == "up":
                messages.append("✅ Нейросети снова отвечают.")

        if self.errors.unreported and now - self.last_error_alert >= ERROR_ALERT_EVERY:
            count = self.errors.unreported
            latest = list(self.errors.recent)[-min(3, count):]
            lines = "\n".join(f"- <t:{int(at)}:T> `{text}`" for at, text in latest)
            messages.append(f"⚠️ Ошибок в логах: **{count}** (последние ниже, подробности — в `docker logs`)\n{lines}")
            self.errors.unreported = 0
            self.last_error_alert = now

        if messages:
            await self.alert("\n\n".join(messages))

    @checks.before_loop
    async def _before_checks(self) -> None:
        await self.bot.wait_until_ready()

    async def alert(self, text: str) -> None:
        channel = self.bot.get_channel(config.ALERT_CHANNEL_ID)
        if channel is None:
            log.warning("ALERT_CHANNEL_ID указывает на канал, которого бот не видит")
            return
        try:
            await channel.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Не удалось отправить тревогу: %s", exc)

    async def backup_if_due(self) -> None:
        day = datetime.now(config.TIMEZONE).strftime("%Y-%m-%d")
        if (backups_dir(config.DATA_DIR) / day).exists():
            return
        try:
            backend = shared_backend(config.DATA_DIR)
            snapshot = await backend.arun("snapshot") if backend is not None else None
            made = await asyncio.to_thread(make_backup, config.DATA_DIR, day, config.BACKUP_KEEP, snapshot)
        except OSError:
            log.exception("Не удалось сделать резервную копию data/")
            return
        if made is not None:
            log.info("Резервная копия data/ сохранена: backups/%s", day)

    # --- /oleg-status --------------------------------------------------------

    def status_embed(self, guild_id: int | None = None) -> discord.Embed:
        latency = self.bot.latency * 1000 if self.bot.latency == self.bot.latency else None
        embed = discord.Embed(title="Состояние Олега", color=NEUTRAL)
        embed.add_field(name="Работает", value=f"{uptime_text(time.time() - STARTED_AT)} (с <t:{int(STARTED_AT)}:f>)")
        embed.add_field(name="Discord", value=f"{latency:.0f} мс" if latency is not None else "—")
        backend = shared_backend(config.DATA_DIR)
        offline = getattr(self.bot, "offline_since", None)
        if backend is not None:
            strong, why = netroute.strength_cached()
            embed.add_field(name="Данные", value="Общая PostgreSQL-база · " +
                            ("связь потеряна, запись остановлена" if backend.failed else "этот экземпляр владеет записью")
                            + (" · через VPN бота" if getattr(backend, "via_tunnel", False) else " · напрямую")
                            + f"\nЭтот экземпляр: {why}"
                            + ("" if strong or not config.GEMINI_API_KEY else
                               " — экземпляр с работающим Gemini заберёт базу, когда этот простоит без дела"),
                            inline=False)
        elif offline:
            embed.add_field(name="Данные", value=(
                f"⚠️ Общая база недоступна с <t:{int(offline)}:f> — работаю на локальной копии. "
                f"Проверяю базу раз в {config.DATABASE_RETRY_MINUTES} мин; вернётся — перенесу сделанное и перезапущусь."
            ), inline=False)
            embed.color = WARNING

        client = self.chat_client()
        if client is None or not client.enabled:
            models = "Ключей нейросетей нет — Олег молчит."
        else:
            lines = []
            for provider, state in client.provider_states():
                hint = usage_hint(provider, client.requests_today(provider.label),
                                  client.rejections_today(provider.label))
                mark = "🟢" if state == "готова" else "🟡"
                lines.append(f"{mark} `{provider.label}` — {state}" + (f" · {hint}" if hint else ""))
            models = "\n".join(lines)
            if client.all_blocked():
                embed.color = WARNING
        embed.add_field(name="Нейросети (по порядку)", value=models[:1024], inline=False)
        if client is not None and client.enabled:
            embed.add_field(name="Последний ответ", value=last_reply_text(client), inline=False)
            budget = budget_lines(client)
            if budget:
                embed.add_field(name="Лимит сильных моделей (сброс в 00:00 по Тихоокеанскому)",
                                value="\n".join(budget)[:1024], inline=False)
        chat = self.bot.get_cog("Chat")
        if chat is not None and guild_id is not None:
            embed.add_field(name="Что заходит", value=feedback.summary(chat.store, guild_id)[:1024], inline=False)

        status = VPN_CLIENT.status()
        if not status["enabled"]:
            vpn = "выключен"
        elif not status.get("required", True) and VPN_CLIENT.current is None:
            vpn = "не настроен, VPN на компьютере не найден — обычный интернет"
        elif self.vpn_broken():
            vpn = "⚠️ рабочего сервера нет — нейросети идут напрямую"
            embed.color = WARNING
        else:
            ms = f", {status['latency_ms']:.0f} мс" if status["latency_ms"] is not None else ""
            vpn = f"{status['server']} ({status['country'] or '—'}{ms})"
        embed.add_field(name="VPN", value=vpn, inline=False)
        routes = "\n".join(netroute.status_lines(self.bot, client))
        embed.add_field(name="Маршруты", value=routes[:1024], inline=False)

        backup = last_backup(config.DATA_DIR)
        embed.add_field(
            name="Последний бэкап",
            value=f"{backup[0]} (<t:{int(backup[1])}:R>)" if backup else "ещё не было",
            inline=False,
        )
        recent = list(self.errors.recent)[-5:]
        errors = "\n".join(f"<t:{int(at)}:R> `{text}`" for at, text in reversed(recent)) or "нет 🎉"
        embed.add_field(name="Последние ошибки", value=errors[:1024], inline=False)
        if not config.ALERT_CHANNEL_ID:
            embed.set_footer(text="Тревоги выключены: задайте ALERT_CHANNEL_ID в .env")
        return embed

    @app_commands.command(name="oleg-status", description="Здоровье Олега: нейросети, лимиты, VPN, ошибки, бэкапы")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def status(self, interaction: discord.Interaction) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Команда только для администраторов сервера.", ephemeral=True)
            return
        await interaction.response.send_message(embed=self.status_embed(interaction.guild_id), ephemeral=True)

    # --- перенос данных между установками ---------------------------------------

    @app_commands.command(name="oleg-export", description="Выгрузить статистику, память и настройки Олега архивом")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def export_data(self, interaction: discord.Interaction) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Команда только для администраторов сервера.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild_ids = [guild.id for guild in self.bot.guilds]
        backend = shared_backend(config.DATA_DIR)
        if backend is not None:
            snapshot = await backend.arun("snapshot")
            payload, files = await asyncio.to_thread(datasync.archive_entries, snapshot, guild_ids)
        else:
            payload, files = await asyncio.to_thread(datasync.build_archive, config.DATA_DIR, guild_ids)
        name = f"oleg-data-{datetime.now(config.TIMEZONE).strftime('%Y-%m-%d_%H-%M')}.zip"
        instructions = (
            "Это резервная копия общей базы. Для восстановления остановите бота и используйте shared_admin restore. "
            if shared_backend(config.DATA_DIR) is not None else
            "Чтобы перенести их в другого бота, там выполните `/oleg-import` и приложите этот файл. "
        )
        await interaction.followup.send(
            f"Данные Олега: {', '.join(files) or 'пусто'}.\n"
            + instructions + "Кэша VPN и ключей в архиве нет.",
            file=discord.File(io.BytesIO(payload), filename=name),
            ephemeral=True,
        )
        log.info("Данные выгружены по просьбе %s (%s)", interaction.user, ", ".join(files))

    @app_commands.command(name="oleg-import", description="Загрузить данные из архива /oleg-export (заменит текущие)")
    @app_commands.describe(archive="ZIP-файл из /oleg-export")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def import_data(self, interaction: discord.Interaction, archive: discord.Attachment) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Команда только для администраторов сервера.", ephemeral=True)
            return
        if shared_backend(config.DATA_DIR) is not None:
            await interaction.response.send_message(
                "Общая база включена. Для восстановления остановите бота и используйте shared_admin restore "
                "с проверкой снимка и резервной копией.", ephemeral=True,
            )
            return
        if getattr(self.bot, "offline_since", None):
            await interaction.response.send_message(
                "Общая база сейчас недоступна, бот работает на локальной копии. Импорт заменил бы её, "
                "а потом и базу — дождитесь, пока база вернётся.", ephemeral=True,
            )
            return
        if archive.size > datasync.MAX_ARCHIVE_BYTES:
            await interaction.response.send_message("Архив слишком большой.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            files, meta = datasync.read_archive(await archive.read())
        except datasync.ImportError_ as error:
            await interaction.followup.send(f"Не получилось: {error}", ephemeral=True)
            return
        except discord.HTTPException:
            await interaction.followup.send("Не удалось скачать файл из Discord, попробуйте ещё раз.", ephemeral=True)
            return
        warning = ""
        if str(interaction.guild.id) not in (meta.get("guilds") or []):
            warning = (
                "\n⚠️ Архив выгружен с другого Discord-сервера: статистика привязана к серверу, "
                "поэтому здесь её видно не будет."
            )
        view = ImportConfirm(self, files, interaction.user.id)
        await interaction.followup.send(
            f"Архив {datasync.describe_meta(meta)}.{warning}\n"
            "Текущие данные будут **заменены** (копия сохранится в `data/backups-import`), "
            "а бот перезапустится. Продолжить?",
            view=view, ephemeral=True,
        )

    def apply_import(self, files: dict[str, bytes]) -> None:
        """Записывает данные и сразу перезапускает процесс: модули держат старые данные в памяти
        и иначе перезаписали бы новые. Docker (restart: unless-stopped) поднимает бота заново."""
        backup = datasync.apply_archive(config.DATA_DIR, files)
        log.warning("Данные заменены из архива (%s), копия прежних — %s. Перезапускаюсь", ", ".join(files), backup)
        logging.shutdown()
        os._exit(0)


class ImportConfirm(discord.ui.View):
    def __init__(self, cog: Ops, files: dict[str, bytes], user_id: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.files = files
        self.user_id = user_id

    @discord.ui.button(label="Заменить данные и перезапустить", emoji="📥", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Подтверждает тот, кто загрузил архив.", ephemeral=True)
            return
        await interaction.response.edit_message(
            content="📥 Загружаю данные и перезапускаюсь — через минуту Олег вернётся с новыми данными.", view=None,
        )
        self.stop()
        # Ответ должен уйти до выхода процесса.
        await asyncio.sleep(1)
        self.cog.apply_import(self.files)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Импорт отменён, данные не тронуты.", view=None)
        self.stop()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ops(bot))
