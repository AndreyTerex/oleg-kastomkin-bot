"""Точка входа: бот для организации скримов и каток по League of Legends."""
from __future__ import annotations

import logging
import asyncio
import os
import sys
import threading
import time

import discord
from discord import app_commands
from discord.ext import commands

import champions
import config
import datasync
import health
import local_mirror
import netroute
from llm import build_providers
import portraits
from sync import Sync
from storage import recover_transactions, configure_shared
from shared_state import IDLE_SESSION_TIMEOUT_MS, SharedStateDeadline
from vpn import VPN_CLIENT
from utils import WARNING, interaction_expired, respond

log = logging.getLogger("scrimbot")

# Как часто резервный экземпляр проверяет, не освободилась ли общая база.
SHARED_RETRY_SECONDS = 15
# Бот упал (нет интернета, Discord недоступен, сбой библиотеки) — перезапуск в том же процессе с паузой:
# 5 с, 10 с, 20 с … до минуты. Проработал дольше 10 минут — снова с 5 с. Пауза переживает перезапуск.
# Не дольше минуты: пропадание сети при включении VPN на компьютере длится секунды, а не часы.
RESTART_DELAY_ENV = "OLEG_RESTART_DELAY"
RESTART_DELAY_MIN = 5
RESTART_DELAY_MAX = 60
RESTART_RESET_AFTER = 600
# Сильный экземпляр (у него работает Gemini) главнее в общей базе (PREFER_STRONG_INSTANCE=0 — выключить):
# слабый, увидев, что база освободилась после владельца с Gemini (тот, например, перезапускается после обновления),
# ждёт ещё WEAK_GRACE_SECONDS, чтобы сильный вернулся первым; сильный резервный забирает базу у слабого владельца,
# простаивающего дольше TAKEOVER_IDLE_SECONDS (не чаще раза в TAKEOVER_COOLDOWN).
WEAK_GRACE_SECONDS = 45
TAKEOVER_IDLE_SECONDS = 90
TAKEOVER_COOLDOWN = 1800
# Простаивающую сессию владельца сервер закрывает через 3 минуты, и замок достаётся резервному экземпляру. Сильный
# владелец, рядом с которым замечен второй экземпляр, раз в KEEPALIVE_SECONDS шлёт лёгкий запрос, чтобы базу не
# подхватил слабый, — KEEPALIVE_HOURS после последнего признака второго экземпляра. Без второго экземпляра запросов
# по таймеру нет (Neon спокойно засыпает).
KEEPALIVE_SECONDS = 150
KEEPALIVE_HOURS = 12


def _expired_view_error(original):
    """Кнопки и меню: «Discord не дождался ответа» — одна строка в логе, а не трассировка."""
    async def on_error(self, interaction, error, item):
        if interaction_expired(error):
            health.interaction_expired("button")
            log.warning("Нажатие «%s» не успело получить ответ: %s", getattr(item, "label", None) or
                        getattr(item, "placeholder", None) or type(item).__name__, getattr(error, "text", error))
            return
        await original(self, interaction, error, item)
    return on_error


discord.ui.View.on_error = _expired_view_error(discord.ui.View.on_error)
# Переподключение к Discord — не дольше 15 с, а кнопки сами подтверждают нажатие, если обработчик задумался.
netroute.install_capped_backoff()
netroute.install_auto_defer()

EXTENSIONS = ("cogs.roles", "cogs.scrim", "cogs.stats", "cogs.lobby", "cogs.extras", "cogs.chat", "cogs.feedback", "cogs.memes", "cogs.vpn_admin", "cogs.ops", "cogs.health", "cogs.matchday", "cogs.sync", "cogs.profile", "cogs.quiz", "cogs.patchnotes")


class ScrimBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        # Members — чтобы видеть роли участников, Voice States — чтобы читать состав каналов.
        intents.members = True
        intents.voice_states = True
        # Чтение сообщений нужно, когда настроен хотя бы один провайдер чата.
        intents.message_content = bool(build_providers())
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        # Работа без общей базы (она недоступна): с какого момента. None — база подключена или не задана.
        self.offline_since: float | None = None
        # После закрытия запустить процесс заново (main): база вернулась или пропала посреди работы.
        self.restart_requested = False
        self.database_watch: asyncio.Task | None = None
        # Постоянный ID этого бота в базе (shared_state.local_instance_id).
        self.shared_instance: str | None = None
        self.shared_other_owner = False
        # Почему этот экземпляр владеет базой или ждёт в резерве — для /oleg-status.
        self.shared_role: str | None = None
        self.last_takeover: float | None = None  # monotonic() на свежей машине меньше TAKEOVER_COOLDOWN — не 0
        # Когда (monotonic) последний раз видели второй экземпляр на той же базе.
        self.saw_other_instance: float | None = None
        self.keepalive_task: asyncio.Task | None = None

    async def login(self, token: str) -> None:
        netroute.bind_loop(asyncio.get_running_loop())
        netroute.PC_WATCH.start()
        # Начальный поиск мешает входу только когда Discord явно настроен через VPN.
        if config.VPN_FOR_DISCORD:
            await VPN_CLIENT.start()
            if VPN_CLIENT.ready:
                log.info("Discord подключается через VPN")
        else:
            await VPN_CLIENT.start(background=True)
        # Запасной DNS и смена маршрута Discord (напрямую ↔ VPN бота ↔ VPN компьютера) — до первого запроса.
        netroute.DISCORD.attach(self)
        netroute.on_network_change(self.network_changed)
        await super().login(token)

    async def network_changed(self, reason: str) -> None:
        """Сеть поменялась (VPN компьютера включили/выключили, пропал DNS): VPN бота перепроверит серверы, а
        соединение с базой переподключится сейчас, а не на первом нажатии кнопки (у Discord на ответ 3 с)."""
        if VPN_CLIENT.started:
            VPN_CLIENT.wakeup.set()
        backend = getattr(self, "shared_state", None)
        if backend is None or backend.failed:
            return
        await asyncio.sleep(2)
        try:
            await backend.arun("ping")
        except Exception as error:
            log.warning("Общая база после смены сети (%s) не ответила: %s", reason, type(error).__name__)

    async def acquire_shared(self, SharedState, SharedStateError, bounded_call):
        """Право записи в общую базу, или None — база недоступна, работаем на локальных файлах.

        Занято другим экземпляром — ждём в резерве (а не падаем: Docker иначе перезапускает бота по кругу),
        и стоит владельцу остановиться, резервный бот подхватит работу сам. А вот если базы просто не видно
        (VPN не подключился, нет связи с облаком) дольше DATABASE_WAIT_SECONDS или подключение зависло —
        бесконечно не ждём: бот запускается на своей локальной копии (local_mirror.py). Но только если он и
        был последним владельцем базы (local_mirror.may_run_offline): резервный бот ждёт дальше, иначе при
        общем сбое базы в Discord оказались бы два Олега."""
        waited = 0
        unreachable_since: float | None = None
        offline_refused_logged: float | None = None  # monotonic() считает от загрузки системы — не 0
        holder_was_strong = grace_done = False
        while True:
            connection_done = threading.Event()
            strong, why = await netroute.gemini_strength()
            try:
                tunnel = VPN_CLIENT.database_port()
                instance = self.shared_instance
                def connect():
                    try:
                        return SharedState(config.DATABASE_URL, config.SHARED_STATE_KEY, config.DATA_DIR,
                                           datasync.SYNC_FILES, tunnel_port=tunnel, instance_id=instance,
                                           app_suffix=None)
                    finally:
                        connection_done.set()
                backend = await bounded_call(
                    connect,
                    discard=lambda late: late.close(),
                )
            except SharedStateDeadline:
                allowed, reason = await self.offline_allowed(explain=True)
                if allowed:
                    log.error("Подключение к общей базе зависло — работаю без неё")
                    return None
                log.warning("Подключение к общей базе зависло. Жду базу: %s.", reason)
                # Не запускать второй поток подключения, пока первый ещё внутри libpq.
                await asyncio.sleep(SHARED_RETRY_SECONDS)
                while not connection_done.is_set():
                    await asyncio.sleep(SHARED_RETRY_SECONDS)
                continue
            except SharedStateError as error:
                now = time.monotonic()
                unreachable_since = unreachable_since if unreachable_since is not None else now
                left = config.DATABASE_WAIT_SECONDS - (now - unreachable_since)
                if left <= 0:
                    allowed, reason = await self.offline_allowed(explain=True)
                    if allowed:
                        log.warning("Общая база недоступна %d с (%s) — работаю без неё",
                                    config.DATABASE_WAIT_SECONDS, error)
                        return None
                    if offline_refused_logged is None or now - offline_refused_logged >= 300:
                        offline_refused_logged = now
                        log.warning("Общая база недоступна (%s). Без неё не запускаюсь: %s. Жду базу, "
                                    "проверяю раз в %d с.", error, reason, SHARED_RETRY_SECONDS)
                    await asyncio.sleep(SHARED_RETRY_SECONDS)
                    waited += SHARED_RETRY_SECONDS
                    continue
                backend, message = None, (f"База недоступна ({error}). Пробую снова через {SHARED_RETRY_SECONDS} с; "
                                          f"не появится за {left:.0f} с — начну работать без неё, "
                                          f"если этот компьютер — её последний владелец.")
            else:
                unreachable_since = None
                try:
                    if config.PREFER_STRONG_INSTANCE and holder_was_strong and not strong and not grace_done:
                        # Базой владел экземпляр с Gemini, а у этого его нет: даём сильному (перезапуск после
                        # обновления, смена сети) вернуться первым. Владелец был без Gemini — берём базу сразу.
                        grace_done = True
                        if await backend.arun("holder") is None:
                            await backend.aclose()
                            log.info("Общая база освободилась. У этого экземпляра %s — жду ещё %d с: если рядом "
                                     "есть экземпляр с Gemini, базу заберёт он", why, WEAK_GRACE_SECONDS)
                            await asyncio.sleep(WEAK_GRACE_SECONDS)
                            waited += WEAK_GRACE_SECONDS
                            continue
                    if await backend.arun("acquire"):
                        log.info("Общая база: подключение %s; этот экземпляр: %s", self.route_name(backend), why)
                        if waited:
                            log.info("Общая база освободилась после %d с ожидания", waited)
                        self.shared_role = f"владеет записью ({why})"
                        return backend
                    grace_done = False
                    self.saw_other_instance = time.monotonic()
                    # Отказ в праве записи уже подтверждён, даже если запрос имени владельца зависнет.
                    self.shared_other_owner = True
                    await self.note_other_owner()
                    if strong and await self.take_over_weak(backend, why):
                        return backend
                    try:
                        holder = await backend.arun("lock_holder")
                    except SharedStateError:
                        holder = "имя владельца недоступно"
                except SharedStateDeadline:
                    await backend.aclose()
                    allowed, reason = await self.offline_allowed(explain=True)
                    if allowed:
                        log.error("Общая база перестала отвечать посреди подключения — работаю без неё")
                        return None
                    log.warning("Общая база: истёк срок получения права записи. Жду базу: %s.", reason)
                    await asyncio.sleep(SHARED_RETRY_SECONDS)
                    continue
                except SharedStateError as error:
                    await backend.aclose()
                    log.warning("Общая база: не удалось проверить право записи (%s). Жду базу.", error)
                    await asyncio.sleep(SHARED_RETRY_SECONDS)
                    continue
                holder_strong = holder_was_strong = holder_is_strong(holder)
                plan = ""
                if config.PREFER_STRONG_INSTANCE and strong and not holder_strong:
                    plan = (f" У того экземпляра Gemini не отмечен, а у этого {why}: заберу базу, как только он "
                            f"простоит {TAKEOVER_IDLE_SECONDS} с без дела.")
                message = (
                    f"Общей базой владеет другой экземпляр бота: {holder}"
                    f" ({'с Gemini' if holder_strong else 'без Gemini'}). Этот экземпляр: {why}.{plan} "
                    f"Жду в резерве, проверяю раз в {SHARED_RETRY_SECONDS} с. Если второго бота нет — это "
                    f"оборванное подключение, база закроет его сама за {IDLE_SESSION_TIMEOUT_MS // 60000} мин."
                )
                self.shared_role = "в резерве: базой владеет " + holder.split(",")[0]
                # Новое подключение на каждую попытку: простаивающее сервер всё равно закроет.
                await backend.aclose()
            if waited == 0 or waited % 300 < SHARED_RETRY_SECONDS:
                log.warning("%s", message)
            await asyncio.sleep(SHARED_RETRY_SECONDS)
            waited += SHARED_RETRY_SECONDS

    async def take_over_weak(self, backend, why: str) -> bool:
        """Этот экземпляр сильный (работает Gemini), а базой владеет слабый и простаивает: забираем базу.
        Единственный владелец сохраняется — замок общий, слабый при следующем событии увидит чужой замок,
        ничего не запишет и уйдёт в резерв. Не чаще раза в TAKEOVER_COOLDOWN: без «пинг-понга»."""
        if not config.PREFER_STRONG_INSTANCE or (
                self.last_takeover is not None and time.monotonic() - self.last_takeover < TAKEOVER_COOLDOWN):
            return False
        from shared_state import SharedStateError
        try:
            taken = await backend.arun("take_over_idle", "oleg:%", netroute.STRONG_MARK, TAKEOVER_IDLE_SECONDS)
        except SharedStateError as error:
            log.warning("Общая база: забрать право записи у слабого экземпляра не вышло (%s)", error)
            return False
        if not taken:
            return False
        self.last_takeover = time.monotonic()
        self.shared_other_owner = False
        log.warning("Общая база: забрал право записи у экземпляра без Gemini — он простаивал дольше %d с, а у этого "
                    "экземпляра %s. Тот уйдёт в резерв сам.", TAKEOVER_IDLE_SECONDS, why)
        self.shared_role = f"владеет записью — забрал у экземпляра без Gemini ({why})"
        return True

    async def offline_allowed(self, explain: bool = False):
        if self.shared_other_owner:
            reason = "последним базой владел другой экземпляр бота — он может работать и сейчас"
            return (False, reason) if explain else False
        try:
            allowed, reason = await asyncio.to_thread(local_mirror.may_run_offline, config.DATA_DIR,
                                                      config.SHARED_STATE_KEY)
        except OSError as error:
            allowed, reason = False, f"отметку не прочитать ({type(error).__name__})"
        return (allowed, reason) if explain else allowed

    async def note_other_owner(self) -> None:
        try:
            await asyncio.to_thread(local_mirror.note_other_owner, config.DATA_DIR, config.SHARED_STATE_KEY)
        except OSError:
            log.warning("Не удалось записать, что базой владеет другой экземпляр", exc_info=True)

    @staticmethod
    def route_name(backend) -> str:
        if not backend.via_tunnel:
            return "напрямую"
        if VPN_CLIENT.current is None:
            return "через туннель Xray (рабочего VPN-сервера нет — по сути напрямую)"
        return f"через VPN бота ({VPN_CLIENT.current.name})"

    async def connect_shared(self) -> bool:
        """Подключить общую базу: True — работаем с ней, False — она недоступна, бот на локальных файлах."""
        from shared_state import SharedState, SharedStateError, local_instance_id
        from async_db import bounded_call, OPERATION_TIMEOUT
        try:
            self.shared_instance = await asyncio.to_thread(local_instance_id, config.DATA_DIR)
        except OSError:
            self.shared_instance = None  # без постоянного ID: свою оборванную сессию прошлого запуска подождём
        while True:
            backend = await self.acquire_shared(SharedState, SharedStateError, bounded_call)
            if backend is None:
                return False
            try:
                await backend.arun("require_initialized")
            except SharedStateDeadline:
                await backend.aclose()
                allowed, reason = await self.offline_allowed(explain=True)
                if allowed:
                    log.warning("Общая база: право записи получено, но чтение состояния зависло. "
                                "Запускаюсь с локальной копией.")
                    return False
                log.warning("Общая база: право записи получено, но чтение состояния зависло. "
                            "Жду базу: %s.", reason)
                await asyncio.sleep(SHARED_RETRY_SECONDS)
            except SharedStateError as error:
                await backend.aclose()
                allowed, reason = await self.offline_allowed(explain=True)
                if allowed:
                    log.warning("Общая база: право записи получено, но состояние не прочитано (%s). "
                                "Запускаюсь с локальной копией.", error)
                    return False
                log.error("Общая база: право записи получено, но состояние не прочитано (%s). "
                          "Локальный запуск запрещён: %s.", error, reason)
                raise
            except BaseException:
                await backend.aclose()
                raise
            else:
                break
        try:
            # Перенос сделанного без базы и свежая локальная копия; может записывать в базу — даём запас.
            message = await bounded_call(backend.reconcile_offline, timeout=OPERATION_TIMEOUT * 3,
                                         invalidate=backend.invalidate)
        except SharedStateError as error:
            await backend.aclose()
            if not await self.offline_allowed():
                raise
            log.error("Общая база подключилась, но работать с ней не вышло (%s) — работаю без неё", error)
            return False
        except BaseException:
            await backend.aclose()
            raise
        if message:
            log.warning("Общая база: %s", message)
        loop = asyncio.get_running_loop()
        def failed():
            log.critical("Общая база пропала посреди работы — перезапускаюсь: вернусь на неё "
                         "или продолжу на локальной копии")
            self.restart_requested = True
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.close()))
        backend.on_failure = failed
        self.shared_other_owner = False
        log.info("Общая база: экземпляр oleg:%s получил право записи", backend.instance_id)
        backend.runtime = True
        self.shared_state = backend
        configure_shared(backend)
        self.keepalive_task = asyncio.create_task(self.keep_strong_ownership(backend))
        from shared_discord import install_discord_guard
        install_discord_guard(self, backend)
        return True

    async def keep_strong_ownership(self, backend) -> None:
        """Сильный владелец (работает Gemini) не отдаёт базу слабому из-за простоя: см. KEEPALIVE_SECONDS."""
        while not backend.failed:
            await asyncio.sleep(KEEPALIVE_SECONDS)
            seen = self.saw_other_instance
            if (not config.PREFER_STRONG_INSTANCE or seen is None
                    or time.monotonic() - seen > KEEPALIVE_HOURS * 3600 or not netroute.strength_cached()[0]):
                continue
            try:
                await backend.arun("ping")
            except Exception as error:
                log.warning("Общая база: поддержать подключение не вышло (%s)", type(error).__name__)
                return

    async def go_offline(self) -> None:
        """База недоступна: работаем на локальной копии и ждём, когда база вернётся."""
        self.offline_since = time.time()
        try:
            marker = await asyncio.to_thread(local_mirror.mark_offline, config.DATA_DIR, config.SHARED_STATE_KEY)
            self.offline_since = marker.get("offline_since") or self.offline_since
            copy = "локальной копии базы" if marker.get("files") is not None else (
                "локальных файлах data/ (копии базы на этом компьютере ещё не было — данные могут быть старыми)")
        except OSError as error:
            copy = f"локальных файлах data/ (отметку записать не вышло: {type(error).__name__})"
        log.warning("Работаю без общей базы, на %s. Проверяю базу раз в %d мин; появится — перенесу "
                    "сделанное и перезапущусь на ней.", copy, config.DATABASE_RETRY_MINUTES)
        self.database_watch = asyncio.create_task(self.watch_database())

    async def watch_database(self) -> None:
        """Без базы: раз в DATABASE_RETRY_MINUTES проверяем её. Вернулась — перезапуск: при запуске бот
        перенесёт в базу сделанное без неё и продолжит работать с ней."""
        from shared_state import SharedStateError, database_ready
        from async_db import bounded_call
        pending: threading.Event | None = None
        while True:
            await asyncio.sleep(config.DATABASE_RETRY_MINUTES * 60)
            if pending is not None and not pending.is_set():
                continue  # прошлая проверка ещё висит в своём потоке — новую не добавляем
            done = pending = threading.Event()
            tunnel = VPN_CLIENT.database_port()
            def probe(done=done, tunnel=tunnel, instance=self.shared_instance):
                try:
                    return database_ready(config.DATABASE_URL, config.SHARED_STATE_KEY, config.DATA_DIR,
                                          datasync.SYNC_FILES, tunnel, instance)
                finally:
                    done.set()
            try:
                ready = await bounded_call(probe)
            except SharedStateError:
                ready = False
            except Exception:
                log.exception("Проверка общей базы не удалась")
                ready = False
            if ready:
                log.warning("Общая база снова доступна — перезапускаюсь, чтобы вернуться на неё")
                self.restart_requested = True
                await self.close()
                return

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_tree_error
        self.shared_state = None
        if config.DATABASE_URL and not await self.connect_shared():
            await self.go_offline()
        # До загрузки модулей: если бот уже работает на другом компьютере — ждём; свежие данные — из канала.
        if self.shared_state is None:
            recover_transactions(config.DATA_DIR)
        self.sync = Sync(self)
        await self.sync.prepare()

        for extension in EXTENSIONS:
            await self.load_extension(extension)
            log.info("Модуль загружен: %s", extension)

        if config.GUILD_ID:
            guild = discord.Object(id=config.GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            commands_synced = await self.tree.sync(guild=guild)
            log.info("Команд синхронизировано для сервера %s: %d", config.GUILD_ID, len(commands_synced))
            # Снимаем глобальные копии, иначе команды двоятся в списке у пользователей.
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
        else:
            commands_synced = await self.tree.sync()
            log.info(
                "Глобальных команд синхронизировано: %d (появятся у пользователей в течение часа)",
                len(commands_synced),
            )

    async def close(self) -> None:
        sync = getattr(self, "sync", None)
        if sync is not None and not self.is_closed():
            try:
                await sync.push(force=True)
            except Exception:
                log.exception("Не удалось выложить снимок данных при выключении")
        if self.database_watch is not None and self.database_watch is not asyncio.current_task():
            self.database_watch.cancel()
        if self.keepalive_task is not None:
            self.keepalive_task.cancel()
        await champions.POOL.close()
        await portraits.close()
        await netroute.PC_WATCH.stop()
        netroute.DNS.save(force=True)
        await VPN_CLIENT.close()
        try:
            await super().close()
        finally:
            backend = getattr(self, "shared_state", None)
            if backend is not None:
                await backend.aclose()
                # Keep the failed backend installed: late tasks must never fall back to local files.

    async def on_message(self, message: discord.Message) -> None:
        # Текстовых команд у бота нет — только слэш-команды. Без этого «@Олег привет»
        # разбиралось бы как команда и сыпало в логи ошибками «команда не найдена».
        return

    async def on_ready(self) -> None:
        netroute.DISCORD.gateway_connected()
        log.info("Бот в сети: %s (серверов: %d), Discord — %s", self.user, len(self.guilds),
                 netroute.DISCORD.describe())
        await self.change_presence(activity=discord.Game("скримы LoL · /scrim"))

    async def on_resumed(self) -> None:
        netroute.DISCORD.gateway_connected()

    async def on_tree_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            await respond(interaction, f"⏳ Слишком часто. Повторите через {error.retry_after:.0f} с.")
            return
        if isinstance(error, (app_commands.MissingPermissions, app_commands.CheckFailure)):
            await respond(interaction, "⛔ У вас недостаточно прав для этой команды.")
            return
        if interaction_expired(error):
            # Discord не дождался ответа (3 секунды) — ответить уже нельзя, это не ошибка команды.
            health.interaction_expired("command")
            log.warning("Команда /%s не успела ответить: %s", getattr(interaction.command, "name", "?"),
                        getattr(getattr(error, "original", error), "text", error))
            return
        if isinstance(error, app_commands.CommandInvokeError) and isinstance(
            error.original, discord.Forbidden
        ):
            await respond(interaction, "⛔ Боту не хватает прав на это действие. Проверьте настройки роли бота.")
            return

        log.exception("Ошибка при выполнении команды", exc_info=error)
        embed = discord.Embed(
            title="Не удалось выполнить команду",
            description="Произошла непредвиденная ошибка. Подробности записаны в логи бота.",
            color=WARNING,
        )
        await respond(interaction, embed=embed)


def holder_is_strong(holder: str) -> bool:
    """В имени подключения владельца базы есть метка силы (netroute.STRONG_MARK): у него работает Gemini."""
    return netroute.STRONG_MARK.strip() in holder.split(",")[0].split()


def restart(delay: int = 0) -> None:
    """Запустить бота заново в том же процессе (и в Docker, и без него): потоки, зависшие на сети,
    исчезают вместе со старым образом процесса. delay — пауза перед этим запуском (для следующей)."""
    log.warning("Перезапуск бота")
    os.environ[RESTART_DELAY_ENV] = str(delay)
    logging.shutdown()
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def restart_delay(uptime: float) -> int:
    """Пауза перед перезапуском после падения: удваивается, пока бот падает сразу после старта."""
    try:
        previous = int(os.environ.get(RESTART_DELAY_ENV, "0"))
    except ValueError:
        previous = 0
    if uptime >= RESTART_RESET_AFTER:
        previous = 0
    return min(RESTART_DELAY_MAX, max(RESTART_DELAY_MIN, previous * 2))


def database_hint() -> str:
    """Почему база может не отвечать и что сделать — для лога. Частая причина: бот в России без VPN, соединение
    с облачной базой открывается, а чтение данных подвисает."""
    if not VPN_CLIENT.subscription and VPN_CLIENT.current is None:
        return ("Бот ходит обычным интернетом компьютера, а из России облачная база часто отвечает только через "
                "VPN. Включите VPN на компьютере (v2rayN, Hiddify, Clash, NekoRay…) — бот сам найдёт его "
                "(если не находит — в VPN-клиенте включите «Разрешить подключения из локальной сети»), "
                "или впишите в .env ту же строку VPN_SUBSCRIPTION, что у владельца бота.")
    if not config.VPN_FOR_DATABASE:
        return "VPN_FOR_DATABASE=0 — база идёт мимо VPN бота; уберите эту строку из .env."
    if VPN_CLIENT.current is None:
        return "Рабочего VPN-сервера сейчас нет, база идёт напрямую — бот повторит, когда VPN найдёт сервер."
    return "Возможно, база перегружена или засыпает — бот повторит сам."


def network_error(error: BaseException) -> bool:
    """Нет связи (DNS, отказ соединения, Discord недоступен) — не ошибка в коде, трассировка не нужна."""
    import aiohttp
    if isinstance(error, (aiohttp.ClientError, OSError, TimeoutError, discord.GatewayNotFound, discord.ConnectionClosed)):
        return True
    return isinstance(error, discord.DiscordServerError)


def main() -> None:
    discord.utils.setup_logging(level=logging.INFO)

    if not config.TOKEN:
        log.critical(
            "Переменная окружения DISCORD_TOKEN не задана. "
            "Скопируйте .env.example в .env и укажите токен бота."
        )
        sys.exit(1)

    bot = ScrimBot()
    started = time.monotonic()
    try:
        bot.run(config.TOKEN, log_handler=None)
        if bot.restart_requested:
            restart()
    except discord.LoginFailure:
        log.critical("Discord отклонил токен. Сбросьте его в Developer Portal и обновите .env.")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        log.critical(
            "В Developer Portal → Bot включите привилегированные интенты Server Members Intent "
            "и Message Content Intent (второй нужен, когда настроен провайдер чата)."
        )
        sys.exit(1)
    except Exception as error:
        # Безотказность: что бы ни уронило бота (нет интернета, Discord лежит, сбой библиотеки), он не
        # выходит, а перезапускается сам — всё реже, пока причина не пройдёт.
        delay = restart_delay(time.monotonic() - started)
        cause = getattr(error, "__cause__", None) or error
        if isinstance(error, SharedStateDeadline):
            # Без трассировки: это связь с базой, а не ошибка в коде. И подсказка, что сделать.
            log.error("Общая база не ответила вовремя — перезапуск через %d с. %s", delay, database_hint())
        elif network_error(error) or network_error(cause):
            log.error("Нет связи (%s: %s) — перезапуск через %d с", type(cause).__name__, cause, delay)
        else:
            log.exception("Бот упал — перезапуск через %d с", delay)
        time.sleep(delay)
        restart(delay)


if __name__ == "__main__":
    main()
