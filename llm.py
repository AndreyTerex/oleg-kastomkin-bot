"""Бесплатные языковые модели для болтовни Олега: OpenRouter и Groq.

Провайдеры перебираются по порядку: если у одного кончился лимит или он молчит,
отвечает следующий. Ключи бессрочные, лимиты сбрасываются сами.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

import aiohttp

import config
import health
import netroute
from vpn import VPN_CLIENT

log = logging.getLogger("scrimbot.llm")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
HF_URL = "https://router.huggingface.co/v1/chat/completions"
TOKENHARBOR_URL = "https://tokenharbor.ai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
PUTER_URL = "https://api.puter.com/puterai/openai/v1/chat/completions"
ZAI_URL = "https://api.z.ai/api/paas/v4/chat/completions"
AGENTROUTER_URL = "https://agentrouter.org/v1/chat/completions"

# HTTP 402 — кончились бесплатные кредиты (Hugging Face даёт $0.10 в месяц). Проверяем раз в несколько часов.
QUOTA_PAUSE = 6 * 3600.0
# После успешного обхода сетевого сбоя снова проверяем прямой маршрут: сначала через минуту, а если он
# раз за разом не работает — всё реже (вдвое), но не реже DIRECT_RECHECK_MAX. Иначе почти каждая реплика
# Олега (люди пишут реже раза в минуту) сначала ждала бы отказа прямого пути.
DIRECT_RECHECK_SECONDS = 60.0
DIRECT_RECHECK_MAX = 30 * 60.0
# Провайдер не пускает из этой страны напрямую (Gemini из России) — столько не пробуем прямой путь вовсе.
REGION_RECHECK_SECONDS = 30 * 60.0
# Модель зависает несколько запросов подряд — короткая пауза, растущая вдвое (до STALL_PAUSE_MAX).
# Одиночный таймаут паузы не даёт: следующий запрос может застать сеть живой.
STALL_STRIKES = 2
STALL_PAUSE = 60.0
STALL_PAUSE_MAX = 10 * 60.0


def decode_json_reply(text: str):
    """Accept a JSON document with or without a single Markdown code fence."""
    fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n\s*```\s*", text, re.IGNORECASE | re.DOTALL)
    return json.loads(fenced[1] if fenced else text)


def _message_text(payload: dict) -> str:
    """Только текст ответа, без скрытых рассуждений. Прокси иногда возвращают повреждённые части."""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "".join(
            chunk["text"] for chunk in content
            if isinstance(chunk, dict) and chunk.get("type") == "text" and isinstance(chunk.get("text"), str)
        )
    return content.strip() if isinstance(content, str) else ""


# У моделей Groq рассуждения прячутся по-разному: у gpt-oss — include_reasoning,
# у qwen — reasoning_format. Олегу они не нужны, только сам ответ.
GROQ_OPTIONS = {
    "openai/": {"reasoning_effort": "low", "include_reasoning": False},
    "qwen/": {"reasoning_effort": "none", "reasoning_format": "hidden"},
}

_RETRY_RE = re.compile(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s")
# Google кладёт паузу в подробности ошибки: "retryDelay": "48s".
_RETRY_DELAY_RE = re.compile(r"retryDelay['\"]?\s*:\s*['\"]([\d.]+)s")
# Сбои на стороне провайдера («модель перегружена») — пропускаем его ненадолго.
OVERLOAD_PAUSE = 20.0
# Сколько ждать подключения (вместе с прокси и TLS), прежде чем считать сервер недоступным.
CONNECT_TIMEOUT = 8.0
# Gemini часто отвечает 503 «high demand», но через пару секунд обычно отвечает. Модель с большим лимитом
# (Flash Lite, Groq) переспрашиваем с нарастающей паузой (LLM_OVERLOAD_RETRIES раз), «редкую» — нет.
OVERLOAD_RETRY_DELAYS = (2.0, 4.0, 8.0)
_OVERLOADED = "перегружен"
_REJECTED = "ответ забракован"
_REGION_BLOCKED = "недоступен в регионе"
_ROUTE_FAILED = "маршрут недоступен"
_REGION_RE = re.compile(
    r"location is not supported|not available in your (country|region)|unsupported_country|region is not supported",
    re.IGNORECASE,
)


def is_out_of_credits(text: str) -> bool:
    """Провайдер отказал из-за баланса: «insufficient funds», «not enough credits» и т. п."""
    return bool(re.search(
        r"insufficient[ _](funds|balance|credit)|not enough (funds|credits|balance)|out of credits"
        r"|exceeded your (monthly |free )?(usage|allowance)|upgrade (your plan|to continue)",
        text or "", re.IGNORECASE,
    ))


def is_auth_error(status: int, text: str) -> bool:
    """Ключ не принят: неверный или отозванный ключ, у AgentRouter — «unauthorized client detected».
    Повтор через минуту ничего не изменит, а каждый такой запрос задерживает ответ Олега."""
    if status == 401:
        return True
    return status == 403 and bool(re.search(
        r"unauthori[sz]ed|unauthenticated|invalid[ _-]?(api[ _-]?)?(key|token)|incorrect api key",
        text or "", re.IGNORECASE,
    ))


def is_unknown_model(status: int, text: str) -> bool:
    """Модели с таким названием у провайдера нет (переименовали или убрали) — она не появится через минуту."""
    return status in (400, 404) and bool(re.search(
        r"model[^.]{0,80}(not found|does not exist|not exist|is not supported|unavailable)|no such model"
        r"|unknown model|invalid model",
        text or "", re.IGNORECASE,
    ))


def is_budget_pool_exhausted(text: str) -> bool:
    """AgentRouter: дневной общий пул Claude и GPT разобрали («Budget pool quota has been exhausted»).
    Модели GLM и DeepSeek при этом работают, а пул пополняют дважды в сутки."""
    return bool(re.search(
        r"\bbudget[ _]pool(?:[ _]quota)?(?: has been| is)?[ _]exhausted\b", text or "", re.IGNORECASE,
    ))


# AgentRouter выдаёт пул Claude и GPT партиями в 07:00 и 19:00 по Пекину (23:00 и 11:00 UTC).
AGENTROUTER_BATCH_HOURS_UTC = (11, 23)


def seconds_until_agentrouter_batch(now: float | None = None) -> float:
    """Секунды до ближайшей раздачи пула AgentRouter (плюс пара минут запаса)."""
    current = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    candidates = [
        (current + timedelta(days=day)).replace(hour=hour, minute=2, second=0, microsecond=0)
        for day in (0, 1) for hour in AGENTROUTER_BATCH_HOURS_UTC
    ]
    return max(min((c - current).total_seconds() for c in candidates if c > current), 60.0)


def is_region_block(status: int, text: str) -> bool:
    """Отказ по стране: Google отвечает 400 FAILED_PRECONDITION «User location is not supported»."""
    return status in (400, 403, 451) and bool(_REGION_RE.search(text))


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    api_key: str
    model: str
    options: dict = field(default_factory=dict)
    max_tokens_field: str = "max_tokens"
    max_tokens: int = 900
    timeout: float = 30.0
    proxy: str | None = None
    # Модель с крошечным суточным лимитом (Gemini Flash на бесплатном тарифе — 20 запросов в день):
    # не переспрашиваем её при перегрузке и не тратим на необязательные реплики.
    scarce: bool = False

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"


@dataclass
class _Attempt:
    provider: Provider
    retries: int = 0
    deadline: float = 0.0
    ready_at: float = 0.0
    overload_until: float = 0.0


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    tokens: int


ReserveAttempt = Callable[[], Awaitable[bool]]


class RequestLimitReached(Exception):
    """Локальный лимит вызывающей функции исчерпан."""


class LLMUnavailable(Exception):
    """Ни один провайдер не ответил: лимиты или сбой сети."""

    def __init__(self, message: str, *, retry_after: float = 0.0, daily: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.daily = daily


def is_scarce_gemini(model: str) -> bool:
    """У бесплатного Gemini «Flash» — 20 запросов в день на модель, у «Flash Lite» — сотни (см. GEMINI_SCARCE)."""
    return any(part in model for part in config.GEMINI_SCARCE) and "lite" not in model


def build_providers() -> list[Provider]:
    """Цепочка провайдеров в порядке LLM_ORDER (по умолчанию Groq → остальные)."""
    providers: list[Provider] = []
    for model in config.GEMINI_MODELS:
        providers.append(Provider(
            name="gemini",
            url=GEMINI_URL,
            api_key=config.GEMINI_API_KEY,
            model=model,
            # Немного размышлений улучшает шутки, но всё сверх этого — только задержка.
            options={"reasoning_effort": "low"},
            max_tokens=1500,  # вместе с размышлениями
            # Flash отвечает за несколько секунд; дольше — почти всегда тормозит VPN, ждать 25 с незачем.
            timeout=18.0,
            scarce=is_scarce_gemini(model),
        ))
    for model in config.AGENTROUTER_MODELS:
        providers.append(Provider(
            name="agentrouter",
            url=AGENTROUTER_URL,
            api_key=config.AGENTROUTER_API_KEY,
            model=model,
            max_tokens=1200,
            timeout=25.0,
        ))
    for model in config.PUTER_MODELS:
        providers.append(Provider(
            name="puter",
            url=PUTER_URL,
            api_key=config.PUTER_AUTH_TOKEN,
            model=model,
            max_tokens=900,
            timeout=25.0,
        ))
    for model in config.ZAI_MODELS:
        providers.append(Provider(
            name="zai",
            url=ZAI_URL,
            api_key=config.ZAI_API_KEY,
            model=model,
            # GLM по умолчанию «думает» вслух: для реплик в чате это лишняя задержка.
            options={"thinking": {"type": "disabled"}},
            max_tokens=900,
            # Бесплатный GLM либо отвечает за несколько секунд, либо висит в очереди — ждать 25 с незачем.
            timeout=12.0,
        ))
    for model in config.TOKENHARBOR_MODELS:
        providers.append(Provider(
            name="tokenharbor",
            url=TOKENHARBOR_URL,
            api_key=config.TOKENHARBOR_API_KEY,
            model=model,
            max_tokens=1500,
            timeout=25.0,
        ))
    for model in config.OPENROUTER_MODELS:
        providers.append(Provider(
            name="openrouter",
            url=OPENROUTER_URL,
            api_key=config.OPENROUTER_API_KEY,
            model=model,
            options={"reasoning": {"effort": "low", "exclude": True}},
            max_tokens=1500,  # вместе с рассуждениями
            timeout=25.0,
        ))
    for model in config.HF_MODELS:
        providers.append(Provider(
            name="huggingface",
            url=HF_URL,
            api_key=config.HF_TOKEN,
            model=model,
            max_tokens=700,
            timeout=25.0,
        ))
    for model in config.GROQ_MODELS:
        options = next((opts for prefix, opts in GROQ_OPTIONS.items() if model.startswith(prefix)), {})
        providers.append(Provider(
            name="groq",
            url=GROQ_URL,
            api_key=config.GROQ_API_KEY,
            model=model,
            options=options,
            max_tokens_field="max_completion_tokens",
        ))
    cloudflare_token = config.CLOUDFLARE_API_TOKEN
    gateway_key = config.AI_GATEWAY_API_KEY
    # Если один ключ указан для двух сервисов, нельзя определить, кому он принадлежит.
    distinct_credentials = cloudflare_token != gateway_key
    if cloudflare_token and distinct_credentials and re.fullmatch(r"[a-fA-F0-9]{32}", config.CLOUDFLARE_ACCOUNT_ID):
        providers.append(Provider(
            name="cloudflare",
            url=f"https://api.cloudflare.com/client/v4/accounts/{config.CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions",
            api_key=cloudflare_token,
            model=config.CLOUDFLARE_MODEL,
            max_tokens_field="max_completion_tokens",
            options={
                "options": {"rejectIfBusy": True},
                **({"chat_template_kwargs": {"enable_thinking": False}}
                   if config.CLOUDFLARE_MODEL == "@cf/zai-org/glm-4.7-flash" else {}),
            },
        ))
    # Cloudflare и Vercel оба называют свой сервис AI Gateway. Токен Cloudflare остаётся у Cloudflare.
    if ("vercel" in config.LLM_ORDER and gateway_key and distinct_credentials
            and not gateway_key.startswith(("cfut_", "cfat_", "cfk_"))):
        providers.append(Provider(
            name="vercel",
            url="https://ai-gateway.vercel.sh/v1/chat/completions",
            api_key=gateway_key,
            model=config.VERCEL_MODEL,
        ))
    if config.LLM_PROXY:
        providers = [
            replace(provider, proxy=config.LLM_PROXY)
            if provider.name in config.LLM_PROXY_FOR or "all" in config.LLM_PROXY_FOR else provider
            for provider in providers
        ]
    return order_providers([provider for provider in providers if provider.api_key], config.LLM_ORDER)


def proxy_for(provider: Provider) -> str | None:
    """Прокси запроса. Встроенный VPN не запущен (нет Xray вне Docker) или только что уронил соединение —
    идём через VPN компьютера, если его включили (netroute.PC_WATCH), иначе напрямую, а не ждём таймаутов
    через сломанный сервер."""
    if (provider.proxy and provider.proxy == config.VPN_PROXY_URL
            and (not VPN_CLIENT.healthy or VPN_CLIENT.current is None or not VPN_CLIENT.current.api_reachable)):
        return netroute.PC_WATCH.http_proxy
    return provider.proxy


def _vpn_unavailable(provider: Provider) -> bool:
    if not provider.proxy or provider.proxy != config.VPN_PROXY_URL or provider.name not in config.LLM_VPN_ONLY:
        return False
    if provider.name == "gemini" and (VPN_CLIENT.required or VPN_CLIENT.current is not None):
        return not VPN_CLIENT.gemini_ready
    return VPN_CLIENT.broken


def order_providers(providers: list[Provider], order: list[str]) -> list[Provider]:
    """Сортирует по LLM_ORDER; порядок моделей внутри провайдера сохраняется, неназванные — в конце."""
    rank = {name: index for index, name in enumerate(order)}
    return sorted(providers, key=lambda provider: rank.get(provider.name, len(rank)))


def seconds_until_google_reset(now: float | None = None) -> float:
    """Секунды до полуночи по тихоокеанскому времени — тогда Google обнуляет суточные лимиты Gemini."""
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("America/Los_Angeles")
    except Exception:  # нет базы часовых поясов — берём зимнее смещение, ошибка максимум на час
        zone = timezone(timedelta(hours=-8))
    current = datetime.fromtimestamp(time.time() if now is None else now, zone)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max((midnight - current).total_seconds(), 60.0)


def _rate_limit_wait(message: str, headers, daily: bool) -> float:
    retry = headers.get("retry-after")
    if retry:
        try:
            return float(retry)
        except ValueError:
            pass
    delay = _RETRY_DELAY_RE.search(message)
    if delay:
        return float(delay.group(1))
    match = _RETRY_RE.search(message)
    if match:
        hours, minutes, seconds = match.groups()
        return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds)
    reset = headers.get("x-ratelimit-reset")  # OpenRouter: момент сброса в миллисекундах
    if reset:
        try:
            return max(float(reset) / 1000 - time.time(), 1.0)
        except ValueError:
            pass
    return 3600.0 if daily else 60.0


def usage_day(now: float | None = None) -> str:
    """Сутки для подсчёта запросов — как у Google: от полуночи по тихоокеанскому времени."""
    return datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).astimezone(
        _pacific()
    ).strftime("%Y-%m-%d")


def _pacific():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Los_Angeles")
    except Exception:
        return timezone(timedelta(hours=-8))


# Кому нужнее сильная модель с крошечным суточным лимитом (меньше — важнее).
DIRECT = 0   # прямой вопрос к Олегу, /oleg-roast
REQUEST = 1  # обращение без вопроса, заказанный мем, итоги и приглашения по заданию кода
AMBIENT = 2  # Олег встрял сам, разбор «запомни», комментарии к патчноуту и скриншотам
PRIORITY_TITLES = {DIRECT: "прямой вопрос", REQUEST: "обращение", AMBIENT: "сама встряла"}


def daily_limit(provider: Provider) -> int | None:
    """Известный бесплатный суточный лимит модели (запросов) или None, если лимит большой или неизвестен."""
    if provider.name != "gemini":
        return None
    if "lite" in provider.model:
        return config.GEMINI_LITE_DAILY
    return config.GEMINI_FLASH_DAILY if provider.scarce else None


def strength(provider: Provider) -> int:
    """Насколько модель умна по LLM_STRONG_MODELS: чем больше, тем сильнее; неназванные — 0."""
    ranking = config.LLM_STRONG_MODELS
    for index, model in enumerate(ranking):
        if provider.model == model or provider.label == model:
            return len(ranking) - index
    return 0


def day_left(now: float | None = None) -> float:
    """Какая доля суток Google осталась до сброса лимитов (1.0 — только что сбросились)."""
    return min(seconds_until_google_reset(now) / 86400.0, 1.0)


def reserve(limit: int, priority: int, now: float | None = None) -> int:
    """Сколько запросов модели не трогать репликам с этим приоритетом — их держим для более важных."""
    share = {DIRECT: 0.0, REQUEST: config.LLM_DIRECT_RESERVE}.get(priority, config.LLM_REQUEST_RESERVE)
    return math.ceil(limit * share * day_left(now))


@dataclass(frozen=True)
class LastReply:
    model: str
    at: float
    priority: int
    # Сколько ответов забраковали, прежде чем этот прошёл проверку.
    rejected: int = 0


class LLMClient:
    def __init__(self, providers: list[Provider], usage_store=None) -> None:
        self.providers = providers
        self._session: aiohttp.ClientSession | None = None
        self._blocked_until: dict[str, float] = {}
        self._blocked_daily: dict[str, bool] = {}
        self._working_proxy: dict[str, tuple[str, str | None, float]] = {}
        # Сколько раз подряд прямой путь провайдера не работал, а обходной выручил (для паузы перепроверки).
        self._direct_strikes: dict[str, int] = {}
        # До какого момента (monotonic) провайдер не пускает напрямую из этой страны.
        self._direct_region_until: dict[str, float] = {}
        # Сколько запросов подряд модель зависала (таймаут) — по label.
        self._stalls: dict[str, int] = {}
        # Сколько запросов к каждой модели за сегодня — для /oleg-status (JsonStore, переживает перезапуски).
        self.usage_store = usage_store
        # Какая модель ответила последней — для /oleg-status.
        self.last_reply: LastReply | None = None

    async def count_request(self, label: str) -> None:
        if self.usage_store is None:
            return
        data = self.usage_store.data
        day = usage_day()
        if data.get("day") != day:
            data.clear()
            data["day"] = day
        counts = data.setdefault("counts", {})
        counts[label] = counts.get(label, 0) + 1
        try:
            await self.usage_store.save()
        except OSError:
            log.warning("Не удалось сохранить счётчик запросов к нейросетям")

    def requests_today(self, label: str) -> int:
        if self.usage_store is None or self.usage_store.data.get("day") != usage_day():
            return 0
        return self.usage_store.data.get("counts", {}).get(label, 0)

    def note_rejection(self, label: str) -> None:
        """Ответ модели забраковали — для /oleg-status (сохраняется вместе со следующим запросом)."""
        if self.usage_store is None:
            return
        data = self.usage_store.data
        if data.get("day") != usage_day():
            data.clear()
            data["day"] = usage_day()
        rejected = data.setdefault("rejected", {})
        rejected[label] = rejected.get(label, 0) + 1

    def rejections_today(self, label: str) -> int:
        if self.usage_store is None or self.usage_store.data.get("day") != usage_day():
            return 0
        return self.usage_store.data.get("rejected", {}).get(label, 0)

    def budget_left(self, provider: Provider) -> int | None:
        """Сколько запросов модели осталось сегодня по нашему счёту (None — лимит неизвестен)."""
        limit = daily_limit(provider)
        return None if limit is None else max(limit - self.requests_today(provider.label), 0)

    def budget_allows(self, provider: Provider, priority: int) -> bool:
        """Можно ли потратить на реплику с этим приоритетом запрос модели с маленьким суточным лимитом.

        Прямому вопросу можно всё (лимит проверит сам Google: наш счёт приблизителен). Остальные не трогают
        резерв более важных, а он тает к сбросу — к ночи по Тихоокеанскому остаток можно тратить на всё.
        «Редкие» модели (20 запросов в день) на реплики, которые Олег вставил сам, не тратим вовсе."""
        if priority >= AMBIENT and provider.scarce:
            return False
        limit = daily_limit(provider)
        if limit is None or priority <= DIRECT:
            return True
        return limit - self.requests_today(provider.label) > reserve(limit, priority)

    def provider_states(self) -> list[tuple[Provider, str]]:
        """Для /oleg-status: модель и её состояние словами."""
        now = time.time()
        states = []
        for provider in self.providers:
            until = self._blocked_until.get(provider.label, 0)
            if until <= now:
                state = "готова"
            elif self._blocked_daily.get(provider.label):
                state = f"суточный лимит до <t:{int(until)}:t>"
            else:
                state = f"пауза до <t:{int(until)}:t>"
            states.append((provider, state))
        return states

    def all_blocked(self) -> bool:
        now = time.time()
        return bool(self.providers) and all(self._blocked_until.get(p.label, 0) > now for p in self.providers)

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _preferred_proxy(self, provider: Provider) -> str | None:
        saved = self._working_proxy.get(provider.name)
        if saved:
            proxy, fingerprint, expires = saved
            current = VPN_CLIENT.current if proxy == config.VPN_PROXY_URL else None
            if (time.monotonic() < expires and proxy_for(provider) == proxy
                    and fingerprint == (current.fingerprint if current else None)):
                return proxy
            self._working_proxy.pop(provider.name, None)
        return None

    async def complete(
        self, system: str, user: str | list, *, temperature: float = 1.0,
        validate: Callable[[str], bool] | None = None, economy: bool = False,
        only: set[str] | None = None, priority: int | None = None,
        reserve_attempt: ReserveAttempt | None = None,
    ) -> Reply:
        """Общий срок включает VPN, переключение моделей, повторы и переспрос после брака.

        priority — DIRECT, REQUEST или AMBIENT (см. budget_allows); по умолчанию REQUEST, при economy=True — AMBIENT.
        reserve_attempt выделяет одну попытку перед обращением к любому провайдеру, включая повторы.
        """
        if priority is None:
            priority = AMBIENT if economy else REQUEST
        try:
            reply = await asyncio.wait_for(
                self._complete(system, user, temperature=temperature, validate=validate, only=only,
                               priority=priority, reserve_attempt=reserve_attempt),
                timeout=config.LLM_REPLY_TIMEOUT,
            )
        except asyncio.TimeoutError as error:
            # Фоновая задача могла ждать записи своего бюджета и ещё не обратиться к модели.
            if reserve_attempt is None:
                health.llm_failure("истекло время ожидания ответа")
            raise LLMUnavailable("истекло время ожидания ответа") from error
        except LLMUnavailable as error:
            health.llm_failure(str(error))
            raise
        health.llm_reply(reply.model)
        return reply

    async def _complete(
        self,
        system: str,
        user: str | list,
        *,
        temperature: float = 1.0,
        validate: Callable[[str], bool] | None = None,
        only: set[str] | None = None,
        priority: int = REQUEST,
        reserve_attempt: ReserveAttempt | None = None,
    ) -> Reply:
        """Первый годный ответ по цепочке. `validate` бракует ответ — тогда переспрашиваем более сильную модель.

        Модели с маленьким суточным лимитом тратятся по бюджету приоритета (budget_allows): реплики, которые
        Олег вставил сам, их не трогают, обращения — не трогают резерв прямых вопросов. На прямой вопрос
        сначала спрашиваем сильные модели (LLM_STRONG_MODELS). После брака ответа бюджет на ступень щедрее.
        user — текст или список частей OpenAI-формата (текст и картинки); only — только эти провайдеры (по имени).
        """
        if self._session is None or self._session.closed:
            self._session = netroute.session()  # с запасным DNS: после смены сети Docker DNS молчит

        economy = priority >= AMBIENT
        budget_priority = priority
        errors: list[str] = []
        failed_routes = set()
        waiting_for_route = []
        candidates = [provider for provider in self.providers if only is None or provider.name in only]
        pending = [_Attempt(provider) for provider in candidates if self.budget_allows(provider, priority)]
        # Отложенные бюджетом модели — запас для переспроса, если ответ забракуют.
        held = [provider for provider in candidates if not self.budget_allows(provider, priority)]
        if priority <= DIRECT:
            pending.sort(key=lambda item: -strength(item.provider))
        rejected = 0
        stronger_than: int | None = None
        loop = asyncio.get_running_loop()
        tried_backends: set[str] = set()
        prefer_new_backend = False
        while pending:
            if prefer_new_backend or stronger_than is not None:
                # После брака — сначала модели сильнее забракованной. При перегрузке или таймауте сначала
                # новый провайдер, затем его соседи, затем повторы.
                pending.sort(key=lambda item: (
                    stronger_than is not None and strength(item.provider) <= stronger_than,
                    prefer_new_backend and item.provider.name in tried_backends,
                    item.ready_at if prefer_new_backend else 0.0,
                ))
            attempt = pending.pop(0)
            provider = attempt.provider
            blocked = self._blocked_until.get(provider.label, 0)
            if blocked > time.time() and blocked != attempt.overload_until:
                continue
            if not attempt.deadline:
                attempt.deadline = loop.time() + min(provider.timeout, config.LLM_PROVIDER_TIMEOUT)
            if max(loop.time(), attempt.ready_at) >= attempt.deadline:
                continue
            if attempt.ready_at > loop.time():
                await asyncio.sleep(attempt.ready_at - loop.time())
            # Пока ждали повтор, параллельный запрос мог получить суточную квоту или отказ по ключу.
            blocked = self._blocked_until.get(provider.label, 0)
            if blocked > time.time() and blocked != attempt.overload_until:
                continue
            tried_backends.add(provider.name)
            first = self._preferred_proxy(provider)
            skip_direct = first is None and self._direct_region_until.get(provider.name, 0) > time.monotonic()
            if skip_direct:
                # Напрямую недавно отказали по стране — сразу идём обходным путём, не тратя запрос.
                failed_routes.add((provider.name, None, None))
                first = proxy_for(provider)
                if first is None:
                    if provider.proxy and provider.proxy == config.VPN_PROXY_URL:
                        waiting_for_route.append(provider)
                    continue
            result = await self._try_route(provider, first, system, user, temperature, validate, errors, failed_routes,
                                           priority=budget_priority, reserve_attempt=reserve_attempt,
                                           timeout=attempt.deadline - loop.time(),
                                           direct_fallback=first is not None and not skip_direct)
            if result in (_ROUTE_FAILED, _REGION_BLOCKED):
                fallback = None if first else proxy_for(provider)
                if first or fallback:
                    result = await self._try_route(provider, fallback, system, user, temperature, validate, errors,
                                                   failed_routes, priority=budget_priority, reserve_attempt=reserve_attempt)
                if result in (_ROUTE_FAILED, _REGION_BLOCKED):
                    prefer_new_backend = True
                    if provider.proxy and provider.proxy == config.VPN_PROXY_URL:
                        waiting_for_route.append(provider)
                    continue
            if isinstance(result, Reply):
                if attempt.overload_until and self._blocked_until.get(provider.label) == attempt.overload_until:
                    self._blocked_until.pop(provider.label)
                    self._blocked_daily.pop(provider.label, None)
                self.last_reply = LastReply(result.model, time.time(), priority, rejected)
                return result
            if result == _REJECTED:
                rejected += 1
                self.note_rejection(provider.label)
                errors.append(f"{provider.label}: {_REJECTED}")
                stronger_than = strength(provider)
                if priority < AMBIENT:
                    # Бракованный ответ на обращение — повод потратить резерв на ступень важнее.
                    budget_priority = max(DIRECT, priority - 1)
                    pending.extend(_Attempt(p) for p in held if self.budget_allows(p, budget_priority))
                    held = []
                continue
            if result != _OVERLOADED:
                errors.append(result)
                continue
            prefer_new_backend = True
            errors.append(f"{provider.label}: перегружен")
            if self._blocked_until.get(provider.label, 0) != blocked:
                continue
            attempt.overload_until = time.time() + OVERLOAD_PAUSE
            self._blocked_until[provider.label] = attempt.overload_until
            self._blocked_daily[provider.label] = False
            if not provider.scarce and attempt.retries < config.LLM_OVERLOAD_RETRIES:
                delay = OVERLOAD_RETRY_DELAYS[min(attempt.retries, len(OVERLOAD_RETRY_DELAYS) - 1)]
                attempt.ready_at = loop.time() + delay
                attempt.retries += 1
                pending.append(attempt)
        # Ожидание смены сервера имеет смысл только после исчерпания доступных маршрутов.
        if waiting_for_route and not economy and VPN_CLIENT.started:
            current = VPN_CLIENT.current
            available = proxy_for(waiting_for_route[0])
            if config.LLM_VPN_WAIT:
                wait = min(config.LLM_VPN_WAIT, 3)
                if not available:
                    await VPN_CLIENT.wait_healthy(wait)
                elif current and all((provider.name, available, current.fingerprint) in failed_routes
                                     for provider in waiting_for_route):
                    await VPN_CLIENT.wait_healthy(wait, after=current.fingerprint)
            for provider in waiting_for_route:
                if self._blocked_until.get(provider.label, 0) > time.time():
                    continue
                if proxy := proxy_for(provider):
                    result = await self._try_route(provider, proxy, system, user, temperature, validate, errors,
                                                   failed_routes, priority=budget_priority, reserve_attempt=reserve_attempt)
                    if isinstance(result, Reply):
                        self.last_reply = LastReply(result.model, time.time(), priority, rejected)
                        return result
        last_error = errors[-1] if errors else "нет доступных моделей"
        now = time.time()
        blocked = [p.label for p in self.providers if self._blocked_until.get(p.label, 0) > now]
        if blocked and len(blocked) == len(self.providers):
            raise LLMUnavailable(
                "все модели на лимите",
                retry_after=min(self._blocked_until[label] for label in blocked) - now,
                daily=all(self._blocked_daily.get(label) for label in blocked),
            )
        raise LLMUnavailable(last_error)

    def _note_stall(self, provider: Provider) -> None:
        """Модель снова не уложилась в срок: со второго раза подряд — пауза, растущая вдвое."""
        stalls = self._stalls.get(provider.label, 0) + 1
        self._stalls[provider.label] = stalls
        if stalls < STALL_STRIKES:
            return
        pause = min(STALL_PAUSE * 2 ** (stalls - STALL_STRIKES), STALL_PAUSE_MAX)
        self._blocked_until[provider.label] = time.time() + pause
        self._blocked_daily[provider.label] = False
        log.warning("%s зависает %d раз подряд — пропускаем её %.0f с", provider.label, stalls, pause)

    async def _try_route(self, provider, proxy, system, user, temperature, validate, errors, failed_routes,
                         *, timeout=None, direct_fallback=False, priority=REQUEST, reserve_attempt=None):
        managed = bool(proxy and proxy == config.VPN_PROXY_URL)
        active = VPN_CLIENT.current if managed else None
        route = (provider.name, proxy, active.fingerprint if active else None)
        if route in failed_routes:
            return _ROUTE_FAILED

        reserved_on = None
        if reserve_attempt is not None:
            if managed and _vpn_unavailable(provider):
                return _ROUTE_FAILED
            if not self.budget_allows(provider, priority):
                return f"{provider.label}: остаток сохранён для более важных запросов"
            # Запись может ждать PostgreSQL. У неё общий срок complete(), а таймер сети начинается ниже.
            reserved_on = datetime.now(timezone.utc).date()
            if not await reserve_attempt():
                raise RequestLimitReached

        if not self.budget_allows(provider, priority):
            return f"{provider.label}: остаток сохранён для более важных запросов"
        await self.count_request(provider.label)
        # Пока сохранялись счётчики, могли начаться новые сутки. Учитываем их до отправки.
        while reserve_attempt is not None and reserved_on != (today := datetime.now(timezone.utc).date()):
            reserved_on = today
            if not await reserve_attempt():
                raise RequestLimitReached

        try:
            network_timeout = min(provider.timeout, config.LLM_PROVIDER_TIMEOUT) if timeout is None else timeout
            async with asyncio.timeout(network_timeout):
                result = await self._ask(provider, system, user, temperature, validate, proxy)
            if direct_fallback and result == _OVERLOADED:
                result = _ROUTE_FAILED
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError) as error:
            failed_routes.add(route)
            if managed and active is VPN_CLIENT.current:
                if isinstance(error, TimeoutError) and not isinstance(error, getattr(aiohttp, "ConnectionTimeoutError", ())):
                    VPN_CLIENT.report_failure()
                elif isinstance(error, aiohttp.ClientConnectionError):
                    VPN_CLIENT.report_failure(connection=True)
            if isinstance(error, TimeoutError) and ("stall", provider.label) not in failed_routes:
                # Зависание считаем раз за запрос: оба пути одной модели в одном запросе — один «страйк».
                failed_routes.add(("stall", provider.label))
                self._note_stall(provider)
            errors.append(f"{provider.label}: {type(error).__name__}")
            result = _ROUTE_FAILED
        else:
            if result == _ROUTE_FAILED:
                failed_routes.add(route)
                errors.append(f"{provider.label}: маршрут недоступен")
        if isinstance(result, Reply):
            self._stalls.pop(provider.label, None)
            if not proxy:
                self._working_proxy.pop(provider.name, None)
                self._direct_strikes.pop(provider.name, None)
                self._direct_region_until.pop(provider.name, None)
            elif (provider.name, None, None) in failed_routes and (not managed or active is VPN_CLIENT.current):
                strikes = self._direct_strikes.get(provider.name, 0) + 1
                self._direct_strikes[provider.name] = strikes
                recheck = min(DIRECT_RECHECK_SECONDS * 2 ** (strikes - 1), DIRECT_RECHECK_MAX)
                self._working_proxy[provider.name] = (proxy, route[2], time.monotonic() + recheck)
        elif result == _REGION_BLOCKED:
            failed_routes.add(route)
            if managed and active is VPN_CLIENT.current:
                VPN_CLIENT.report_failure(region=True)
            elif not proxy:
                # Отказ по стране не случаен: прямой путь не пробуем полчаса, VPN (если есть) пойдёт сразу.
                self._direct_region_until[provider.name] = time.monotonic() + REGION_RECHECK_SECONDS
            errors.append(f"{provider.name}: недоступен из этой страны")
        if proxy and route in failed_routes:
            saved = self._working_proxy.get(provider.name)
            if saved and saved[:2] == route[1:]:
                self._working_proxy.pop(provider.name, None)
        return result

    async def _ask(self, provider, system, user, temperature, validate, proxy=None) -> Reply | str:
        """Один запрос. Ответ — Reply, _OVERLOADED или текст ошибки (паузы провайдера уже выставлены)."""
        body = {
            "model": provider.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            provider.max_tokens_field: provider.max_tokens,
            **provider.options,
        }
        headers = {"Authorization": f"Bearer {provider.api_key}", "X-Title": "Oleg Kastomkin"}
        if proxy and proxy == config.VPN_PROXY_URL and _vpn_unavailable(provider):
            return _ROUTE_FAILED
        try:
            async with self._session.post(
                provider.url, json=body, headers=headers, proxy=proxy, allow_redirects=False,
                # Подключение (с прокси и TLS) — отдельно и коротко: сломанный VPN-сервер не должен
                # держать каждую модель по 25 секунд.
                timeout=aiohttp.ClientTimeout(total=provider.timeout, connect=CONNECT_TIMEOUT),
            ) as response:
                if response.status in (500, 503):
                    return _OVERLOADED
                if response.status in (407, 451, 502, 504):
                    return _ROUTE_FAILED
                payload = await response.json(content_type=None)
                if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
                    # Google отдаёт ошибки списком из одного объекта.
                    payload = payload[0]
                if not isinstance(payload, dict):
                    # Прокси и балансировщики иногда отдают строку или список вместо объекта.
                    payload = {"error": {"message": str(payload)[:300]}}
                if (provider.name == "agentrouter" and response.status in (402, 429)
                        and is_budget_pool_exhausted(str(payload))):
                    # Общий дневной пул AgentRouter пуст — ждём следующую раздачу, а не 6 часов.
                    wait = seconds_until_agentrouter_batch()
                    until = time.time() + wait
                    for other in self.providers:
                        family = other.model.rsplit("/", 1)[-1].lower()
                        if other.name == provider.name and (other == provider or family.startswith(("claude", "gpt"))):
                            self._blocked_until[other.label] = until
                            self._blocked_daily[other.label] = True
                    log.warning(
                        "%s: дневной пул разобран, пауза до следующей раздачи (%.1f ч)", provider.label, wait / 3600,
                    )
                    return f"{provider.label}: дневной пул разобран"
                if response.status == 429:
                    # Обычно ошибка лежит в error, у некоторых провайдеров — прямо в корне ответа.
                    error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
                    message = (
                        f"{error.get('message', '')} {error.get('metadata', '')} "
                        f"{error.get('details', '')}"
                    )
                    daily = bool(re.search(
                        r"per[ _-]?day|month|week|7-day|allowance|quota", message, re.IGNORECASE
                    ))
                    wait = _rate_limit_wait(message, response.headers, daily)
                    if provider.name == "gemini" and "PerDay" in message:
                        # Кончился суточный лимит модели (…RequestsPerDay…): Google сбрасывает его в полночь
                        # по тихоокеанскому времени, а retryDelay в ответе — секунды, из-за которых
                        # закончившуюся модель дёргали бы каждые полминуты.
                        wait = max(wait, seconds_until_google_reset())
                    # Короткая пауза — это поминутный лимит, даже если в тексте есть слово «quota».
                    daily = daily and wait >= 3600
                    log.warning(
                        "Лимит %s (%s), пауза %.0f с",
                        provider.label, "суточный" if daily else "временный", wait,
                    )
                    self._blocked_until[provider.label] = time.time() + wait
                    self._blocked_daily[provider.label] = daily
                    return f"{provider.label}: лимит"
                if response.status >= 400 and is_out_of_credits(str(payload)):
                    # Кончился баланс (у Puter — бесплатная месячная квота): не дёргаем провайдера часами.
                    for other in self.providers:
                        if other.name == provider.name:
                            self._blocked_until[other.label] = time.time() + QUOTA_PAUSE
                            self._blocked_daily[other.label] = True
                    log.warning(
                        "%s: кончился баланс или бесплатная квота (HTTP %s), пропускаем его %.0f ч",
                        provider.name, response.status, QUOTA_PAUSE / 3600,
                    )
                    return f"{provider.name}: кончился баланс"
                if response.status == 402:
                    self._blocked_until[provider.label] = time.time() + QUOTA_PAUSE
                    self._blocked_daily[provider.label] = True
                    error_text = f"{provider.label}: кончились бесплатные кредиты"
                    log.warning(
                        "%s: кончились бесплатные кредиты (HTTP 402), пропускаем его %.0f ч",
                        provider.label, QUOTA_PAUSE / 3600,
                    )
                    return error_text
                if is_region_block(response.status, str(payload)):
                    return _REGION_BLOCKED
                if is_auth_error(response.status, str(payload)):
                    # Ключ не принят — отключаем все модели провайдера надолго, иначе каждая реплика Олега
                    # сначала ждала бы отказа от него.
                    until = time.time() + QUOTA_PAUSE
                    for other in self.providers:
                        if other.name == provider.name:
                            self._blocked_until[other.label] = until
                            self._blocked_daily[other.label] = False
                    log.warning(
                        "%s не принял ключ (HTTP %s). Пропускаем его %.0f ч — проверьте ключ в .env.",
                        provider.name, response.status, QUOTA_PAUSE / 3600,
                    )
                    return f"{provider.name}: ключ не принят"
                if is_unknown_model(response.status, str(payload)):
                    self._blocked_until[provider.label] = time.time() + QUOTA_PAUSE
                    self._blocked_daily[provider.label] = False
                    log.warning(
                        "%s: модель недоступна (HTTP %s) — пропускаем её %.0f ч",
                        provider.label, response.status, QUOTA_PAUSE / 3600,
                    )
                    return f"{provider.label}: нет такой модели"
                if response.status >= 400:
                    error_text = f"{provider.label}: HTTP {response.status}"
                    log.warning("%s ответил ошибкой HTTP %s", provider.label, response.status)
                    if response.status == 403:
                        return _ROUTE_FAILED  # причина неясна: другой маршрут может ответить
                    return error_text
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
            raise
        except aiohttp.ClientHttpProxyError as error:
            raise aiohttp.ClientConnectionError("HTTP CONNECT failed") from error
        except (aiohttp.ClientError, ValueError) as error:
            log.warning("Ошибка ответа %s: %s", provider.label, type(error).__name__)
            return _ROUTE_FAILED

        text = _message_text(payload)
        if not text:
            # Бывает у моделей с рассуждениями: всё ушло в мысли. Пробуем следующего.
            error_text = f"{provider.label}: пустой ответ"
            log.warning("%s вернул пустой ответ", provider.label)
            return error_text
        if validate is not None and not validate(text):
            log.warning("%s: ответ забракован проверкой", provider.label)
            return _REJECTED
        usage = payload.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        return Reply(text, provider.label, tokens if isinstance(tokens, int) else 0)


def image_message(text: str, image: bytes, mime: str) -> list:
    """Сообщение с картинкой для OpenAI-совместимого API (Gemini понимает data:-ссылки)."""
    import base64

    encoded = base64.b64encode(image).decode("ascii")
    return [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
    ]
