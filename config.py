"""Конфигурация бота: токен, идентификаторы ролей и описание линий LoL."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

try:
    from dotenv import load_dotenv
except ImportError:  # без python-dotenv переменные задаются окружением (так работает Docker)
    load_dotenv = None

# Файл .env рядом с bot.py подхватывается и при запуске без Docker. Уже заданные переменные
# окружения (например, из docker compose) важнее файла и не перезаписываются.
if load_dotenv is not None:
    load_dotenv(Path(__file__).resolve().with_name(".env"), override=False)


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float = 0.0) -> float:
    raw = os.getenv(name, "").strip().replace(",", ".")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


# Токен берётся только из окружения — в коде и в репозитории его быть не должно.
TOKEN: str = os.getenv("DISCORD_TOKEN", "").strip()

# Если указать GUILD_ID, команды синхронизируются мгновенно на одном сервере.
# Без него — глобально, но обновление у клиентов занимает до часа.
GUILD_ID: int = _env_int("GUILD_ID")

# Groq — быстрый резерв для чата.
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
# Модели по порядку: если у первой кончился лимит, отвечает следующая.
GROQ_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b").split(",")
    if model.strip()
]

CLOUDFLARE_ACCOUNT_ID: str = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CLOUDFLARE_API_TOKEN: str = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
CLOUDFLARE_MODEL: str = os.getenv("CLOUDFLARE_MODEL", "").strip() or "@cf/zai-org/glm-4.7-flash"
AI_GATEWAY_API_KEY: str = os.getenv("AI_GATEWAY_API_KEY", "").strip()
VERCEL_MODEL: str = os.getenv("VERCEL_MODEL", "").strip() or "nvidia/nemotron-3.5-lightning-free"

# Бесплатный ключ OpenRouter для моделей из OPENROUTER_MODELS.
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("OPENROUTER_MODELS", "nvidia/nemotron-3-ultra-550b-a55b:free").split(",")
    if model.strip()
]

# Ключ TokenHarbor: бесплатные модели DeepSeek с недельным лимитом, никогда не списывают деньги.
TOKENHARBOR_API_KEY: str = os.getenv("TOKENHARBOR_API_KEY", "").strip()
TOKENHARBOR_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("TOKENHARBOR_MODELS", "deepseek-v4.1-flash:free,deepseek-v4-flash:free").split(",")
    if model.strip()
]

# Токен Puter (puter.com): сильные модели разных компаний через OpenAI-совместимый API. Платит владелец токена:
# сначала тратится бесплатная месячная квота аккаунта, потом Puter просит пополнить баланс — бот тогда
# пропускает Puter и отвечает другими моделями. По умолчанию — Grok: сначала быстрый и недорогой 4.1 Fast
# (квоты хватает дольше), потом флагманский 4.6, в конце самая дешёвая GPT.
PUTER_AUTH_TOKEN: str = os.getenv("PUTER_AUTH_TOKEN", "").strip()
PUTER_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("PUTER_MODELS", "x-ai/grok-4.1-fast,x-ai/grok-4.6,gpt-5.4-nano").split(",")
    if model.strip()
]

# Ключ AgentRouter (agentrouter.org → Console → API Tokens): платный баланс, модели GPT через OpenAI-совместимый
# API (доступные модели — в консоли → Личные настройки). Модели по порядку; если AgentRouter не пускает (неверный
# ключ или «unauthorized client»), бот откладывает его на несколько часов и отвечает другими моделями.
AGENTROUTER_API_KEY: str = os.getenv("AGENTROUTER_API_KEY", "").strip()
AGENTROUTER_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("AGENTROUTER_MODELS", "gpt-6.1-sol,gpt-5.6-sol").split(",")
    if model.strip()
]

# Ключ Z.ai (z.ai, регистрация по почте → профиль → API Keys): бесплатные модели GLM Flash, около запроса в секунду.
ZAI_API_KEY: str = os.getenv("ZAI_API_KEY", "").strip()
ZAI_MODELS: list[str] = [
    model.strip() for model in os.getenv("ZAI_MODELS", "glm-4.7-flash,glm-4.5-flash").split(",") if model.strip()
]

# Токен Hugging Face: сильные модели (по умолчанию DeepSeek V3.2), но всего $0.10 бесплатно в месяц —
# это около 170 ответов. Суффикс :cheapest выбирает самого дешёвого провайдера модели.
HF_TOKEN: str = os.getenv("HF_TOKEN", "").strip()
HF_MODELS: list[str] = [
    model.strip()
    for model in os.getenv("HF_MODELS", "deepseek-ai/DeepSeek-V3.2:cheapest").split(",")
    if model.strip()
]

# Для прямых обращений сначала Flash 3.6; список можно заменить в GEMINI_MODELS.
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODELS: list[str] = [
    model.strip()
    for model in os.getenv(
        "GEMINI_MODELS",
        "gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash",
    ).split(",")
    if model.strip()
]
# Модели с крошечным бесплатным лимитом (20 запросов в день): их берегут для прямых обращений к Олегу
# и не переспрашивают при перегрузке. Считаются все Gemini с этими словами в названии, кроме «-lite».
GEMINI_SCARCE: list[str] = [
    part.strip().lower() for part in os.getenv("GEMINI_SCARCE", "flash").split(",") if part.strip()
]
# Бесплатные суточные лимиты Gemini (запросов на модель; сброс в полночь по тихоокеанскому времени).
GEMINI_FLASH_DAILY: int = max(1, _env_int("GEMINI_FLASH_DAILY", 20))
GEMINI_LITE_DAILY: int = max(1, _env_int("GEMINI_LITE_DAILY", 500))
# Бюджет моделей с суточным лимитом: такую долю лимита держим для прямых вопросов к Олегу (обращения без вопроса
# и заказанные мемы её не трогают), а такую — для обращений (не тратят реплики, которые Олег вставил сам).
# Резерв тает к сбросу лимита: утром держим полный, к полуночи по Тихоокеанскому — ноль.
LLM_DIRECT_RESERVE: float = min(1.0, max(0.0, _env_float("LLM_DIRECT_RESERVE", 0.5)))
LLM_REQUEST_RESERVE: float = min(1.0, max(LLM_DIRECT_RESERVE, _env_float("LLM_REQUEST_RESERVE", 0.8)))
# Модели от сильной к слабой (точные названия; по прогону tools/eval_models.py). На прямой вопрос сначала
# спрашиваем сильные, а забракованный ответ переспрашиваем у более сильной. Неназванные — слабее всех.
# Nemotron по знанию игры не хуже DeepSeek, но отвечает ~13 с и часто не укладывается в LLM_PROVIDER_TIMEOUT.
LLM_STRONG_MODELS: list[str] = [
    model.strip() for model in os.getenv(
        "LLM_STRONG_MODELS",
        "gemini-3.6-flash,gemini-3.8-flash,gemini-3.7-flash,gemini-3.5-flash,"
        "deepseek-v4.1-flash:free,deepseek-v4-flash:free,gemini-3.5-flash-lite,openai/gpt-oss-120b,"
        "nvidia/nemotron-3-ultra-550b-a55b:free,qwen/qwen3.8-27b",
    ).split(",") if model.strip()
]

# VPN для нейросетей, закрытых из России (см. vpn.py): подписка и/или ключи vless://, trojan://, vmess://.
# Бот сам запускает Xray как локальный прокси и ходит через него к нейросетям (LLM_PROXY_FOR) и к Discord.
VPN_SUBSCRIPTION: str = os.getenv("VPN_SUBSCRIPTION", "").strip()
VPN_SUBSCRIPTION_NATIVE: str = os.getenv("VPN_SUBSCRIPTION_NATIVE", "").strip()
VPN_URL: str = os.getenv("VPN_URL", "").strip()
# VPN этого компьютера (v2rayN, Hiddify, Clash, NekoRay…): auto — если ключей нет или ни один не работает, бот ищет
# локальный прокси VPN-клиента компьютера (host.docker.internal, порты 10808, 10809, 2080, 12334, 7890, 7891, 1080)
# и ходит через него к базе и нейросетям; off — не искать; или явно: socks5://адрес:порт / http://адрес:порт.
PC_PROXY: str = os.getenv("PC_PROXY", "auto").strip() or "auto"
PC_PROXY_ENABLED: bool = PC_PROXY.lower() not in ("off", "0", "no", "false", "нет")
VPN_PORT: int = _env_int("VPN_PORT", 10809)
# Страны ВЫХОДА, через которые не ходим: там Gemini и другие нейросети не работают.
VPN_EXCLUDE_COUNTRIES: list[str] = [
    code.strip().upper()
    for code in os.getenv("VPN_EXCLUDE_COUNTRIES", "RU,BY,CN,HK,MO,IR,KP,CU,SY").split(",")
    if code.strip()
]
# Фрагментация TLS ClientHello против DPI: auto — пробовать без неё, а если сервер не отвечает — с ней.
VPN_FRAGMENT: str = (os.getenv("VPN_FRAGMENT", "auto").strip().lower() or "auto")
if VPN_FRAGMENT not in ("auto", "on", "off"):
    VPN_FRAGMENT = "auto"
# Как часто проверять текущий сервер (минуты; один лёгкий запрос) и как часто перепроверять ВСЕ серверы (часы).
# Полная проверка идёт и сразу, если текущий сервер перестал отвечать.
VPN_RECHECK_MINUTES: int = max(1, _env_int("VPN_RECHECK_MINUTES", 12))
try:
    VPN_FULL_CHECK_HOURS: float = max(0.25, float(os.getenv("VPN_FULL_CHECK_HOURS", "3")))
except ValueError:
    VPN_FULL_CHECK_HOURS = 3.0
# Насколько новый сервер должен быть быстрее текущего, чтобы переключиться (0.3 = на 30%).
try:
    VPN_SWITCH_THRESHOLD: float = min(0.9, max(0.0, float(os.getenv("VPN_SWITCH_THRESHOLD", "0.3"))))
except ValueError:
    VPN_SWITCH_THRESHOLD = 0.3
# …и минимум на столько миллисекунд: смена сервера на секунды рвёт соединение с Discord.
VPN_SWITCH_MIN_GAIN_MS: int = max(0, _env_int("VPN_SWITCH_MIN_GAIN_MS", 150))
# Сколько серверов проверять одновременно и сколько секунд ждать ответа от каждого.
VPN_PROBE_CONCURRENCY: int = max(1, _env_int("VPN_PROBE_CONCURRENCY", 8))
VPN_PROBE_TIMEOUT: int = max(3, _env_int("VPN_PROBE_TIMEOUT", 6))
XRAY_BIN: str = os.getenv("XRAY_BIN", "xray").strip() or "xray"

# Google не пускает к Gemini из России («User location is not supported»). Если есть HTTP-прокси за рубежом,
# укажите его: http://логин:пароль@адрес:порт. С VPN_SUBSCRIPTION / VPN_URL прокси подставляется сам.
# Прокси доступен как запасной маршрут для провайдеров из LLM_PROXY_FOR (по умолчанию all).
VPN_PROXY_URL: str = f"http://127.0.0.1:{VPN_PORT}" if (
    VPN_SUBSCRIPTION or VPN_SUBSCRIPTION_NATIVE or VPN_URL or PC_PROXY_ENABLED
) else ""
LLM_PROXY: str = os.getenv("LLM_PROXY", "").strip() or VPN_PROXY_URL
# Общий бюджет генерации и бюджет одной модели на одном маршруте, включая повторы.
LLM_REPLY_TIMEOUT: int = max(5, _env_int("LLM_REPLY_TIMEOUT", 35))
LLM_PROVIDER_TIMEOUT: int = max(2, _env_int("LLM_PROVIDER_TIMEOUT", 12))
LLM_OVERLOAD_RETRIES: int = max(0, _env_int("LLM_OVERLOAD_RETRIES", 3))
LLM_PROXY_FOR: list[str] = [
    name.strip().lower() for name in os.getenv("LLM_PROXY_FOR", "all").split(",") if name.strip()
]
# Если доступные маршруты исчерпаны, ждём смену VPN не дольше этого значения и 3 секунд.
LLM_VPN_WAIT: int = max(0, _env_int("LLM_VPN_WAIT", 25))
# Предпочитаемые API при проверке серверов VPN. Прямой маршрут определяется фактическим ответом API.
LLM_VPN_ONLY: list[str] = [
    name.strip().lower() for name in os.getenv("LLM_VPN_ONLY", "gemini").split(",") if name.strip()
]
# Выбирая VPN-сервер, проверять, что через него отвечает Gemini (а не «страна не поддерживается»).
VPN_CHECK_GEMINI: bool = bool(GEMINI_API_KEY) and ("all" in LLM_PROXY_FOR or "gemini" in LLM_PROXY_FOR) and (
    os.getenv("VPN_CHECK_GEMINI", "1").strip().lower() not in ("0", "false", "no", "off", "нет")
)
# Discord через VPN (VPN_FOR_DISCORD=1). По умолчанию напрямую: через нестабильный VPN-сервер соединение
# с Discord рвалось, и нажатия кнопок в это время пропадали («Приложение не ответило вовремя»).
VPN_FOR_DISCORD: bool = os.getenv("VPN_FOR_DISCORD", "0").strip().lower() not in ("0", "false", "no", "off", "нет")
# Общая база (DATABASE_URL) через VPN бота: из России облачные базы часто недоступны напрямую, а VPN на самом
# компьютере включают и выключают. По умолчанию включено, когда задан VPN бота. VPN_DB_PORT — локальный порт туннеля.
VPN_FOR_DATABASE: bool = os.getenv("VPN_FOR_DATABASE", "1").strip().lower() not in ("0", "false", "no", "off", "нет")
VPN_DB_PORT: int = _env_int("VPN_DB_PORT", VPN_PORT - 1)

# Cloudflare (GLM-4.7) ниже TokenHarbor и OpenRouter: в прогоне tools/eval_models.py он чаще всех писал бессвязное.
DEFAULT_LLM_ORDER = "gemini,groq,tokenharbor,openrouter,cloudflare,zai,huggingface,agentrouter,puter"
# Watchtower сохраняет окружение контейнера, в том числе прежние значения по умолчанию из Compose.
_PREVIOUS_COMPOSE_ORDERS = {
    "groq,openrouter,tokenharbor,gemini,zai,huggingface,agentrouter,puter",
    "groq,cloudflare,openrouter,tokenharbor,gemini,zai,huggingface,agentrouter,puter",
    "gemini,groq,cloudflare,openrouter,tokenharbor,zai,huggingface,agentrouter,puter",
}


def provider_order() -> list[str]:
    pinned = os.getenv("LLM_ORDER_OVERRIDE", "").strip()
    setting = os.getenv("LLM_ORDER", DEFAULT_LLM_ORDER)
    if not pinned and setting in _PREVIOUS_COMPOSE_ORDERS:
        setting = DEFAULT_LLM_ORDER
    return [name.strip().lower() for name in (pinned or setting).split(",") if name.strip()]


LLM_ORDER = provider_order()

# Каталог для сохранения состояния (в Docker смонтирован как volume).
DATA_DIR: str = os.getenv("DATA_DIR", "data")
# Общие данные: direct PostgreSQL URL (Neon), только вне репозитория.
DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()
SHARED_STATE_KEY: str = os.getenv("SHARED_STATE_KEY", "oleg").strip()
# Базы не видно при запуске (VPN не подключился, нет связи с облаком) — столько секунд ждём, потом работаем
# на локальной копии в data/ (local_mirror.py). Без базы проверяем её раз в DATABASE_RETRY_MINUTES минут.
DATABASE_WAIT_SECONDS: int = max(0, _env_int("DATABASE_WAIT_SECONDS", 60))
DATABASE_RETRY_MINUTES: int = max(1, _env_int("DATABASE_RETRY_MINUTES", 5))
# Два экземпляра на одной базе: главным становится тот, у кого работает Gemini (сильные модели). Слабый уступает
# освободившуюся базу сильному, а сильный забирает её у простаивающего слабого. 0 — кто первый, тот и главный.
PREFER_STRONG_INSTANCE: bool = os.getenv("PREFER_STRONG_INSTANCE", "1").strip().lower() not in (
    "0", "false", "no", "off", "нет")

# Канал для тревог (ошибки, VPN лежит, все нейросети на лимите). Пусто — тревоги не шлются, /oleg-status работает.
ALERT_CHANNEL_ID: int = _env_int("ALERT_CHANNEL_ID")
# Сводка здоровья (/oleg-health): короткий пост раз в сутки в этот час по TIMEZONE. -1 — не публиковать.
HEALTH_DAILY_HOUR: int = min(23, _env_int("HEALTH_DAILY_HOUR", -1))
# Куда публиковать сводку. Пусто — в ALERT_CHANNEL_ID.
HEALTH_CHANNEL_ID: int = _env_int("HEALTH_CHANNEL_ID")
# Серьёзный сбой (10+ минут без нейросетей или общей базы): одно сообщение в личку. Пусто — владельцу
# приложения бота из Developer Portal; 0 в HEALTH_ALERT_DM — не писать в личку (тогда в ALERT_CHANNEL_ID).
HEALTH_ALERT_USER_ID: int = _env_int("HEALTH_ALERT_USER_ID")
HEALTH_ALERT_DM: bool = os.getenv("HEALTH_ALERT_DM", "1").strip().lower() not in ("0", "false", "no", "off")
# Синхронизация данных между компьютерами через закрытый канал Discord (см. sync.py). Пусто — выключена.
SYNC_CHANNEL_ID: int = _env_int("SYNC_CHANNEL_ID")
# Как часто выкладывать снимок данных, если они изменились (минуты).
SYNC_MINUTES: int = max(1, _env_int("SYNC_MINUTES", 5))
# Через сколько секунд без обновления замка считается, что основной бот выключен.
SYNC_LOCK_STALE: int = max(90, _env_int("SYNC_LOCK_STALE", 180))
# Сколько ежедневных копий data/ хранить в data/backups.
BACKUP_KEEP: int = max(1, _env_int("BACKUP_KEEP", 7))
# Сторожевой таймер: бот перезапускается, если завис или не может подключиться к Discord столько минут.
WATCHDOG_DISCONNECT_MINUTES: int = max(0, _env_int("WATCHDOG_DISCONNECT_MINUTES", 15))

# Канал для объявлений бота: итоги недели и приглашения на кастомку. Пусто — канал, где отмечали последнюю катку.
ANNOUNCE_CHANNEL_ID: int = _env_int("ANNOUNCE_CHANNEL_ID")
# Итоги недели: день (0 — понедельник … 5 — суббота) и час по TIMEZONE. RECAP_HOUR=-1 — не публиковать.
RECAP_WEEKDAY: int = min(6, max(0, _env_int("RECAP_WEEKDAY", 5)))
RECAP_HOUR: int = min(23, _env_int("RECAP_HOUR", 11))
# С какого часа (по TIMEZONE) Олег зовёт на кастомку, если сегодня сбора нет. -1 — не звать.
LOBBY_INVITE_HOUR: int = min(22, _env_int("LOBBY_INVITE_HOUR", 17))
# Викторина в чате: канал (пусто — канал объявлений), как часто (минуты, 0 — только по /quiz), в какие часы,
# сколько секунд на ответ, сколько коинов за верный ответ и сколько минут канал считается «живым» после сообщения.
QUIZ_CHANNEL_ID: int = _env_int("QUIZ_CHANNEL_ID")
QUIZ_MINUTES: int = max(0, _env_int("QUIZ_MINUTES", 20))
QUIZ_HOURS: str = os.getenv("QUIZ_HOURS", "12-24").strip() or "12-24"
QUIZ_ANSWER_SECONDS: int = max(20, _env_int("QUIZ_ANSWER_SECONDS", 180))
QUIZ_COINS: int = max(0, _env_int("QUIZ_COINS", 50))
QUIZ_ACTIVE_MINUTES: int = max(5, _env_int("QUIZ_ACTIVE_MINUTES", 120))
QUIZ_REFILL_DAILY_LIMIT: int = max(0, _env_int("QUIZ_REFILL_DAILY_LIMIT", 12))
# Патчноуты после обновлений бота: 1 — писать в канал объявлений, 0 — нет.
PATCH_NOTES: bool = os.getenv("PATCH_NOTES", "1").strip().lower() not in ("0", "false", "no", "off")
# Fearless-драфт: чемпионы прошлых каток серии не выпадают и недоступны никому. 0 — выключить.
FEARLESS_DRAFT: bool = os.getenv("FEARLESS_DRAFT", "1").strip().lower() not in ("0", "false", "no", "off")
# Сколько минут после раздачи принимаются ставки на катку.
BET_MINUTES: int = max(1, _env_int("BET_MINUTES", 10))
# Дуэли (/duel): сколько часов ждать катки, где дуэлянты окажутся в разных командах, потом коины возвращаются.
DUEL_HOURS: int = max(1, _env_int("DUEL_HOURS", 24))
# Охота на голову: столько коинов каждому, кто обыграл лидера таблицы по Elo. 0 — выключить.
BOUNTY_COINS: int = max(0, _env_int("BOUNTY_COINS", 100))
# Потные: с какого винрейта (в процентах) и скольких каток Олежка презирает игрока за потение в кастомках.
# SWEAT_WINRATE=0 — выключить и потных, и заечек.
SWEAT_WINRATE: float = max(0, _env_int("SWEAT_WINRATE", 60)) / 100
SWEAT_MIN_GAMES: int = max(1, _env_int("SWEAT_MIN_GAMES", 10))
# Заечки: винрейт не выше этого (в процентах) при SWEAT_MIN_GAMES катках — играют по кайфу, Олежка их хвалит.
CHILL_WINRATE: float = max(0, _env_int("CHILL_WINRATE", 50)) / 100
# Сколько минут идёт голосование за MVP после отмеченной катки (до 14 — дольше Discord не даёт
# обновить сообщение). 0 — не голосовать.
MVP_VOTE_MINUTES: int = min(14, max(0, _env_int("MVP_VOTE_MINUTES", 10)))

# Часовой пояс, в котором организаторы пишут время сбора («сегодня 21:00»). Игроки видят его в своём поясе.
try:
    TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow")
except (ZoneInfoNotFoundError, ValueError):
    TIMEZONE = ZoneInfo("Europe/Moscow")

# За сколько минут до начала сбора бот зовёт записавшихся. 0 — не напоминать.
REMIND_MINUTES: int = _env_int("REMIND_MINUTES", 15)

TEAM_SIZE = 5


@dataclass(frozen=True)
class Lane:
    """Линия в League of Legends и связанная с ней роль Discord."""

    key: str
    label: str
    title: str
    emoji: str
    description: str
    style: discord.ButtonStyle
    role_id: int


LANES: tuple[Lane, ...] = (
    Lane(
        key="top",
        label="Top",
        title="Топ",
        emoji="🗡️",
        description="верхняя линия",
        style=discord.ButtonStyle.danger,
        role_id=_env_int("ROLE_ID_TOP", 1544004430049968148),
    ),
    Lane(
        key="jungle",
        label="Jungle",
        title="Лес",
        emoji="🌲",
        description="лесник, контроль объектов",
        style=discord.ButtonStyle.success,
        role_id=_env_int("ROLE_ID_JUNGLE", 1544004604893729010),
    ),
    Lane(
        key="mid",
        label="Mid",
        title="Мид",
        emoji="☄️",
        description="центральная линия",
        style=discord.ButtonStyle.primary,
        role_id=_env_int("ROLE_ID_MID", 1544004754315681924),
    ),
    Lane(
        key="adc",
        label="ADC",
        title="Стрелок",
        emoji="🏹",
        description="нижняя линия, основной урон",
        style=discord.ButtonStyle.secondary,
        role_id=_env_int("ROLE_ID_ADC", 1544004593967435887),
    ),
    Lane(
        key="support",
        label="Support",
        title="Саппорт",
        emoji="🛡️",
        description="поддержка на нижней линии",
        style=discord.ButtonStyle.secondary,
        role_id=_env_int("ROLE_ID_SUPPORT", 1544004811886829719),
    ),
)

LANE_BY_KEY: dict[str, Lane] = {lane.key: lane for lane in LANES}
