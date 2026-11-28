"""VPN бота: сам находит рабочий зарубежный сервер из подписки для нейросетей (Gemini закрыт из России) и Discord.

Как работает:
1. Скачивает подписку (VPN_SUBSCRIPTION) и/или ключи (VPN_URL), разбирает их (vpn_links.py) и сразу
   отсеивает мусор: служебные записи («Осталось 12 дней», «Сайт»), адреса-заглушки, дубли.
2. Проверяет ВСЕ серверы настоящим запросом: временный Xray с отдельным портом на каждый сервер, через него —
   https://www.gstatic.com/generate_204 (задержка) и https://www.cloudflare.com/cdn-cgi/trace (страна ВЫХОДА).
   Годится сервер, который ответил и выходит не в исключённой стране (VPN_EXCLUDE_COUNTRIES).
   Провайдер режет по DPI — повторяет проверку с фрагментацией TLS ClientHello и запоминает, кому она нужна.
3. Держится одного выбранного сервера: основной Xray слушает 127.0.0.1:VPN_PORT, через него идут нейросети
   из LLM_PROXY_FOR (по умолчанию все) и, если VPN_FOR_DISCORD=1, Discord. Рабочих серверов нет — тот же порт
   пускает трафик напрямую, чтобы бот не отваливался.
   Меняет сервер, только если текущий перестал работать или новый быстрее
   на VPN_SWITCH_THRESHOLD (по умолчанию 30%) — без прыжков туда-сюда.
4. Бережёт ресурсы машины: раз в VPN_RECHECK_MINUTES проверяет одним запросом только текущий сервер,
   а все серверы — раз в VPN_FULL_CHECK_HOURS или сразу, если текущий перестал отвечать (в том числе когда
   запрос к нейросети через прокси упал). Проверочный Xray работает на одном ядре с низким приоритетом,
   упавшие серверы 2 часа не перепроверяются.
5. Помнит выбор в data/vpn.json — только отпечаток ключа (sha256), название, страну, задержку, время.
   При старте сразу поднимает сохранённый сервер и не ждёт полной проверки.

В логи и в data/vpn.json никогда не попадают ссылка подписки, uuid, пароли и адреса серверов.
Скачивание подписки и картинки чемпионов идут напрямую.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

import config
from storage import JsonStore
from vpn_links import Server, parse_subscription, usable

log = logging.getLogger("scrimbot.vpn")

PROBE_URL = "https://www.gstatic.com/generate_204"
# Список моделей Gemini: проверяет, пускает ли Google с этого сервера, и не тратит лимит генераций.
GEMINI_CHECK_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
# Сколько кандидатов подряд проверять на Gemini за одну перепроверку.
GEMINI_CHECK_TRIES = 8
STANDBY_COUNT = 2
STANDBY_TTL = 6 * 3600
# Быстрая замена сбойного сервера: столько серверов (сначала работавшие раньше, затем случайные),
# а не все сотни из подписки — полная проверка идёт по расписанию.
QUICK_CHECK_SIZE = 48
QUICK_CHECK_KNOWN = 32
# Повторять упавшие с фрагментацией, только если без неё нашлось меньше стольких рабочих: экономит полпрохода.
FRAGMENT_RETRY_BELOW = 3
TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
# Так подписку отдают списком ключей: многие сервисы для «незнакомых» клиентов отвечают YAML для Clash.
SUBSCRIPTION_USER_AGENT = "v2rayN/7.0"
SUBSCRIPTION_REFRESH = 6 * 3600
SUBSCRIPTION_RETRY = 5 * 60
# Упавший сервер не перепроверяем столько секунд (если есть другие рабочие).
BLACKLIST_TTL = 2 * 3600
# Сколько серверов проверяет один временный Xray (по порту на сервер).
PROBE_BATCH = 32
# Xray бота работает на одном ядре: трафика у него немного, а машину он не нагружает.
XRAY_ENV = {**os.environ, "GOMAXPROCS": "1"}
# Сообщения «прокси упал» от нейросети чаще этого не запускают новую проверку.
FAILURE_DEBOUNCE = 60
# Прокси не довёз запрос — столько секунд считаем VPN сломанным (нейросети идут напрямую),
# пока проверка не подтвердит рабочий сервер.
BROKEN_PAUSE = 180
# Без рабочего сервера (режим «напрямую») все серверы перепроверяются так часто. Каждая следующая неудачная
# полная проверка удваивает паузу (полчаса, час, два…, но не реже VPN_FULL_CHECK_HOURS): бот не долбит
# сотни мёртвых серверов без конца, а спокойно работает напрямую.
DIRECT_RETRY_HOURS = 0.5
# VPN этого компьютера: локальный прокси VPN-клиента (v2rayN, Hiddify, Clash, NekoRay…), из Docker — по этому имени.
PC_PROXY_HOST = "host.docker.internal"
PC_PROXY_PORTS = ((10808, "socks"), (10809, "http"), (2080, "socks"), (12334, "http"), (7890, "http"),
                  (7891, "socks"), (1080, "socks"))
PC_PREFIX = "pc-"
FRAGMENT_TAG = "fragment"
PROXY_TAG = "proxy"
DB_TAG = "db-in"

FRAGMENT_OUTBOUND = {
    "tag": FRAGMENT_TAG,
    "protocol": "freedom",
    "settings": {"fragment": {"packets": "tlshello", "length": "100-200", "interval": "10-20"}},
    "streamSettings": {"sockopt": {"tcpNoDelay": True}},
}

# Адреса, uuid и host:port в строках Xray — вырезаем перед выводом в лог.
_SECRET_PATTERNS = (
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE),
    re.compile(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b"),
    re.compile(r"\[?\b(?:[0-9a-f]{0,4}:){2,}[0-9a-f]{0,4}\]?(:\d+)?", re.IGNORECASE),
    re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}(:\d+)?\b", re.IGNORECASE),
)


_TIMESTAMP = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d(\.\d+)?\s*")


def sanitize(line: str) -> str:
    line = _TIMESTAMP.sub("", line)  # время у логгера бота своё
    for pattern in _SECRET_PATTERNS:
        line = pattern.sub("‹скрыто›", line)
    return line


# --- результаты проверки и выбор ----------------------------------------------------


@dataclass
class ProbeResult:
    fingerprint: str
    name: str
    ok: bool
    latency_ms: float | None = None
    country: str | None = None
    fragment: bool = False
    # Gemini через этот сервер ответил «страна не поддерживается» — сервер не годится.
    gemini_blocked: bool = False
    gemini_confirmed: bool = False

    def usable(self, excluded: set[str]) -> bool:
        return self.ok and bool(self.country) and self.country not in excluded and not self.gemini_blocked


def quick_sample(candidates: list[Server], good: dict[str, float], size: int = QUICK_CHECK_SIZE,
                 *, standbys: tuple[str, ...] = ()) -> list[Server]:
    """Сначала резерв Gemini и ранее рабочие серверы, остальное — случайные."""
    known = sorted((s for s in candidates if s.fingerprint in standbys or s.fingerprint in good),
                   key=lambda s: (s.fingerprint not in standbys, good.get(s.fingerprint, float("inf"))))
    picked = known[:min(size, QUICK_CHECK_KNOWN)]
    rest = [s for s in candidates if s.fingerprint not in good and s.fingerprint not in standbys]
    picked += random.sample(rest, min(len(rest), max(0, size - len(picked))))
    return picked


def gemini_verdict(status: int, text: str) -> bool | None:
    """Ответ Gemini на проверку: 200 — пускает, «location is not supported» — нет, иное — непонятно."""
    if status == 200:
        return True
    if "location is not supported" in (text or "").lower():
        return False
    return None


def parse_trace(text: str) -> str | None:
    """Страна выхода из ответа Cloudflare trace (строка loc=DE)."""
    match = re.search(r"^loc=([A-Za-z]{2})\s*$", text or "", re.MULTILINE)
    return match.group(1).upper() if match else None


def choose(
    current: str | None, results: dict[str, ProbeResult], excluded: set[str], threshold: float,
    min_gain_ms: float = 0.0,
) -> ProbeResult | None:
    """Какой сервер держать. Текущий оставляем, пока он работает и новый не быстрее на threshold (0.3 = 30%)
    и хотя бы на min_gain_ms: смена сервера перезапускает Xray и на секунды рвёт соединение с Discord."""
    candidates = [result for result in results.values() if result.usable(excluded)]
    if not candidates:
        return None
    best = min(candidates, key=lambda result: result.latency_ms or float("inf"))
    kept = results.get(current) if current else None
    if kept is not None and kept.usable(excluded):
        new, old = best.latency_ms or 0, kept.latency_ms or 0
        if best.fingerprint != kept.fingerprint and new <= old * (1 - threshold) and old - new >= min_gain_ms:
            return best
        return kept
    return best


# --- VPN этого компьютера ------------------------------------------------------------


def pc_proxy_candidates() -> list[tuple[str, str, int]]:
    """Где искать прокси VPN-клиента компьютера: (socks|http, адрес, порт)."""
    value = config.PC_PROXY
    if value.lower() == "auto":
        return [(scheme, PC_PROXY_HOST, port) for port, scheme in PC_PROXY_PORTS]
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value if "://" in value else f"socks5://{value}")
        port = parts.port
    except ValueError:
        return []
    scheme = "http" if parts.scheme in ("http", "https") else "socks"
    return [(scheme, parts.hostname, port)] if parts.hostname and port else []


def pc_server(scheme: str, host: str, port: int) -> Server:
    """Прокси VPN-клиента компьютера как ещё один «сервер»: дальше его проверяют и выбирают как любой другой."""
    outbound = {"protocol": scheme, "settings": {"servers": [{"address": host, "port": port}]}}
    return Server(f"💻 VPN этого компьютера ({scheme} :{port})", scheme, f"{PC_PREFIX}{scheme}-{host}-{port}",
                  outbound, host, port)


async def _port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def find_pc_proxies() -> list[Server]:
    """Открытые порты прокси VPN-клиента компьютера (проверка, что он реально выводит в интернет, — потом)."""
    candidates = pc_proxy_candidates()
    opened = await asyncio.gather(*(_port_open(host, port) for _scheme, host, port in candidates))
    return [pc_server(*candidate) for candidate, ok in zip(candidates, opened) if ok]


# --- состояние в data/vpn.json ------------------------------------------------------


class VpnState:
    """Только отпечатки ключей, названия, страны, задержки и время — без секретов."""

    def __init__(self, path: Path) -> None:
        self.store = JsonStore(path)

    def load(self) -> None:
        data = self.store.load()
        data.setdefault("selected", None)
        data.setdefault("blacklist", {})
        data.setdefault("fragment", {})
        data.setdefault("good", {})  # отпечаток → задержка последней удачной проверки (для быстрой замены)
        data.setdefault("standbys", {})  # sha256 → время ответа API Gemini
        data.setdefault("last_check", None)

    @property
    def data(self) -> dict:
        return self.store.data

    @property
    def selected(self) -> dict | None:
        return self.store.data.get("selected")

    def select(self, result: ProbeResult) -> None:
        self.store.data["standbys"].pop(result.fingerprint, None)
        self.store.data["selected"] = {
            "fingerprint": result.fingerprint,
            "name": result.name,
            "country": result.country,
            "latency_ms": round(result.latency_ms) if result.latency_ms is not None else None,
            "fragment": result.fragment,
            "checked_at": time.time(),
        }

    def blacklisted(self, now: float) -> set[str]:
        return {fp for fp, at in self.store.data["blacklist"].items() if now - at < BLACKLIST_TTL}

    def recent_standbys(self, now: float) -> dict[str, float]:
        recent = {fp: at for fp, at in self.data["standbys"].items() if 0 <= now - at < STANDBY_TTL}
        self.data["standbys"] = dict(sorted(recent.items(), key=lambda item: item[1], reverse=True)[:STANDBY_COUNT])
        return self.data["standbys"]

    def record(self, results: dict[str, ProbeResult], now: float) -> None:
        blacklist = self.store.data["blacklist"]
        for fp, result in results.items():
            # Запрос мог упасть на уже выбранном маршруте, пока мы проверяли резерв.
            if blacklist.get(fp, 0) > now:
                continue
            if result.ok and not result.gemini_blocked:
                blacklist.pop(fp, None)
                self.store.data["fragment"][fp] = result.fragment
                self.store.data["good"][fp] = round(result.latency_ms or 0)
            else:
                blacklist[fp] = now
                self.store.data["good"].pop(fp, None)
                self.store.data["standbys"].pop(fp, None)
        # Старые записи не копим.
        for fp in [fp for fp, at in blacklist.items() if now - at > 24 * 3600]:
            del blacklist[fp]

    async def save(self) -> None:
        await self.store.save()


# --- конфиги Xray -------------------------------------------------------------------


def _outbound(server: Server, tag: str, fragment: bool) -> dict:
    outbound = copy.deepcopy(server.outbound)
    outbound["tag"] = tag
    if fragment:
        stream = outbound.setdefault("streamSettings", {})
        stream.setdefault("sockopt", {})["dialerProxy"] = FRAGMENT_TAG
    return outbound


def database_target() -> tuple[str, int] | None:
    """Куда пробрасывать общую базу (хост и порт из DATABASE_URL), или None — туннель не нужен."""
    if not (config.DATABASE_URL and config.VPN_FOR_DATABASE):
        return None
    try:
        import psycopg
        parameters = psycopg.conninfo.conninfo_to_dict(config.DATABASE_URL)
    except Exception:
        return None
    host = str(parameters.get("host") or "")
    if not host or "," in host or host.startswith("/") or host in ("localhost", "127.0.0.1", "::1"):
        return None
    try:
        port = int(parameters.get("port") or 5432)
    except ValueError:
        return None
    return host, port


def _db_inbound(target: tuple[str, int], port: int) -> dict:
    """Локальный порт → сервер базы. TLS идёт насквозь: Xray передаёт байты, сертификат проверяет сам бот."""
    host, target_port = target
    return {
        "tag": DB_TAG, "listen": "127.0.0.1", "port": port, "protocol": "dokodemo-door",
        "settings": {"address": host, "port": target_port, "network": "tcp"},
    }


def main_config(server: Server, fragment: bool, port: int, db: tuple[str, int] | None = None,
                db_port: int | None = None) -> dict:
    """Основной Xray: 127.0.0.1:port → один выбранный сервер (при необходимости через фрагментацию).
    С db — ещё и туннель к общей базе через тот же сервер."""
    outbounds = [_outbound(server, PROXY_TAG, fragment), {"tag": "direct", "protocol": "freedom"}]
    if fragment:
        outbounds.append(copy.deepcopy(FRAGMENT_OUTBOUND))
    inbounds = [{"tag": "http-in", "listen": "127.0.0.1", "port": port, "protocol": "http", "settings": {}}]
    rules = [{"type": "field", "inboundTag": ["http-in"], "outboundTag": PROXY_TAG}]
    if db is not None:
        inbounds.append(_db_inbound(db, db_port or config.VPN_DB_PORT))
        rules.append({"type": "field", "inboundTag": [DB_TAG], "outboundTag": PROXY_TAG})
    return {
        "log": {"loglevel": "warning"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "routing": {"rules": rules},
    }


def direct_config(port: int, db: tuple[str, int] | None = None, db_port: int | None = None) -> dict:
    """Запасной режим: рабочих серверов нет — тот же порт, но трафик идёт напрямую (Discord не отваливается)."""
    inbounds = [{"tag": "http-in", "listen": "127.0.0.1", "port": port, "protocol": "http", "settings": {}}]
    if db is not None:
        inbounds.append(_db_inbound(db, db_port or config.VPN_DB_PORT))
    return {
        "log": {"loglevel": "warning"},
        "inbounds": inbounds,
        "outbounds": [{"tag": PROXY_TAG, "protocol": "freedom"}],
    }


def probe_config(entries: list[tuple[Server, bool]], base_port: int) -> dict:
    """Временный Xray для проверки: порт base_port+i ведёт строго в сервер i."""
    inbounds, outbounds, rules = [], [], []
    for index, (server, fragment) in enumerate(entries):
        inbounds.append({
            "tag": f"in-{index}", "listen": "127.0.0.1", "port": base_port + index, "protocol": "http", "settings": {},
        })
        outbounds.append(_outbound(server, f"out-{index}", fragment))
        rules.append({"type": "field", "inboundTag": [f"in-{index}"], "outboundTag": f"out-{index}"})
    outbounds.append({"tag": "direct", "protocol": "freedom"})
    if any(fragment for _server, fragment in entries):
        outbounds.append(copy.deepcopy(FRAGMENT_OUTBOUND))
    return {"log": {"loglevel": "none"}, "inbounds": inbounds, "outbounds": outbounds, "routing": {"rules": rules}}


# --- работа с процессом Xray --------------------------------------------------------


def _write_config(data: dict, suffix: str) -> Path:
    handle = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False, encoding="utf-8")
    with handle:
        json.dump(data, handle, ensure_ascii=False)
    return Path(handle.name)


async def xray_accepts(data: dict) -> bool:
    path = _write_config(data, ".test.json")
    try:
        process = await asyncio.create_subprocess_exec(
            config.XRAY_BIN, "run", "-test", "-c", str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=XRAY_ENV, preexec_fn=_lower_priority,
        )
        return await asyncio.wait_for(process.wait(), 30) == 0
    except (OSError, TimeoutError):
        return False
    finally:
        path.unlink(missing_ok=True)


def _lower_priority() -> None:
    """Проверки идут с низким приоритетом, чтобы не мешать боту и другим программам на машине."""
    try:
        os.nice(10)
    except OSError:
        pass


async def _ports_open(ports: list[int], timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for port in (ports[0], ports[-1]):
                _reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
            return True
        except OSError:
            await asyncio.sleep(0.2)
    return False


async def _stop(process: asyncio.subprocess.Process | None) -> None:
    if process is None or process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        process.kill()


# --- сам VPN ------------------------------------------------------------------------


class VPN:
    def __init__(self) -> None:
        self.state = VpnState(Path(config.DATA_DIR) / "vpn.json")
        self.servers: dict[str, Server] = {}
        self.fetched_at: float | None = None
        self.feed_servers: list[Server] = []
        self.feed_failed = False
        self.process: asyncio.subprocess.Process | None = None
        self.config_path: Path | None = None
        self.current: ProbeResult | None = None
        self.last_summary: dict | None = None
        self.invalid: set[str] = set()
        self.task: asyncio.Task | None = None
        self.wakeup = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_failure_report = 0.0
        self.need_full = False
        self.broken_until = 0.0
        self.suspect: str | None = None
        self.started = False
        self.db_tunnel_rejected = False
        # Сколько проверок подряд не нашли основной маршрут (для паузы перед повторной попыткой).
        self.direct_failures = 0
        # Найденные прокси VPN-клиента компьютера (отпечатки) — чтобы писать в лог только перемены.
        self.pc_found: tuple[str, ...] | None = None

    # --- настройки

    @property
    def enabled(self) -> bool:
        return bool(config.VPN_SUBSCRIPTION or config.VPN_URL or config.PC_PROXY_ENABLED)

    @property
    def subscription(self) -> bool:
        return bool(config.VPN_SUBSCRIPTION or config.VPN_URL)

    @property
    def required(self) -> bool:
        """VPN настроен явно (подписка, ключи или адрес прокси компьютера). Только автопоиск VPN компьютера —
        не настройка: не нашёлся — это обычный интернет, а не сбой, и тревогу о нём не поднимаем."""
        return self.subscription or (config.PC_PROXY_ENABLED and config.PC_PROXY.lower() != "auto")

    @property
    def excluded(self) -> set[str]:
        return set(config.VPN_EXCLUDE_COUNTRIES)

    # --- запуск и остановка

    async def start(self) -> None:
        if not self.enabled or self.started:
            return
        if shutil.which(config.XRAY_BIN) is None:
            if self.subscription:
                log.warning(
                    "VPN указан в .env, но Xray не найден — он есть только в Docker-образе бота. "
                    "Нейросети из LLM_PROXY_FOR будут недоступны из России."
                )
            else:
                log.info("Xray не найден (запуск не в Docker) — VPN компьютера не ищу, хожу обычным интернетом")
            return
        self.state.load()
        self.started = True
        await self.refresh_servers(force=True)
        saved = self.state.selected
        if saved and saved.get("fingerprint") in self.servers:
            # Сразу поднимаем прошлый выбор — полная проверка пойдёт в фоне.
            result = ProbeResult(
                saved["fingerprint"], saved.get("name") or "", True, saved.get("latency_ms"),
                saved.get("country"), bool(saved.get("fragment")),
            )
            if await self.activate(result):
                # Один запрос через него: мёртвый сервер не должен на минуты отрезать базу, Discord и нейросети.
                if await self._saved_alive():
                    log.info(
                        "VPN: поднят сохранённый сервер «%s» (%s, %s мс), проверяю остальные в фоне",
                        result.name, result.country or "??", result.latency_ms or "?",
                    )
                else:
                    log.warning("VPN: сохранённый сервер «%s» не отвечает — пока хожу напрямую, ищу другой в фоне",
                                result.name)
                    self.current = None
                    await self.activate_direct(quiet=True, force=True)
        if self.current is None:
            # Порт нужен сразу (через него ходят Discord и нейросети), сервер подберётся в фоне.
            await self.activate_direct(quiet=True)
        self.task = asyncio.create_task(self._loop(first_delay=90 if self.current else 0))

    async def _saved_alive(self) -> bool:
        try:
            return await self._current_alive()
        except Exception:  # проверка не должна мешать запуску бота
            log.debug("VPN: проверка сохранённого сервера не удалась", exc_info=True)
            return False

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
        process, self.process = self.process, None
        await _stop(process)

    # --- подписка

    @property
    def auto_pc_fallback(self) -> bool:
        return self.subscription and config.PC_PROXY_ENABLED and config.PC_PROXY.lower() == "auto"

    async def refresh_servers(self, force: bool = False) -> None:
        if not self.auto_pc_fallback:
            await self.refresh_pc_proxies()
        if not self.subscription:
            return
        interval = SUBSCRIPTION_RETRY if self.direct_failures or self.feed_failed else SUBSCRIPTION_REFRESH
        if not force and self.fetched_at is not None and time.time() - self.fetched_at < interval:
            return
        static, _ = parse_subscription(config.VPN_URL.replace(",", "\n"))
        if config.VPN_SUBSCRIPTION:
            found = await self._fetch_subscription()
            self.feed_failed = not found
            if found:
                self.feed_servers = found
            elif self.feed_servers:
                log.warning("VPN: сохраняю прежние серверы подписки до следующей попытки")
        kept, _ = usable(static + self.feed_servers, config.VPN_FILTER)
        pc = {fp: server for fp, server in self.servers.items() if fp.startswith(PC_PREFIX)}
        self.servers = {server.fingerprint: server for server in kept} | pc
        self.fetched_at = time.time()
        log.info("VPN: к проверке серверов из подписки и ключей: %d", len(kept))

    async def _fetch_subscription(self) -> list[Server]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
                async with session.get(
                    config.VPN_SUBSCRIPTION, headers={"User-Agent": SUBSCRIPTION_USER_AGENT}
                ) as response:
                    if response.status >= 400:
                        log.warning("VPN: подписка не скачалась — HTTP %s", response.status)
                        return []
                    servers, skipped = parse_subscription(await response.text())
        except (aiohttp.ClientError, TimeoutError, OSError, UnicodeError) as error:
            log.warning("VPN: подписка не скачалась (%s)", type(error).__name__)
            return []
        kept, dropped = usable(servers, config.VPN_FILTER)
        if skipped or dropped:
            log.info("VPN: пропущено записей подписки: %d", sum(skipped.values()) + sum(dropped.values()))
        return kept

    async def refresh_pc_proxies(self) -> bool:
        """Найти прокси VPN-клиента компьютера. True — набор найденных изменился."""
        if not config.PC_PROXY_ENABLED:
            return False
        found = await find_pc_proxies()
        fingerprints = tuple(server.fingerprint for server in found)
        self.servers = {fp: server for fp, server in self.servers.items() if not fp.startswith(PC_PREFIX)}
        self.servers.update({server.fingerprint: server for server in found})
        if fingerprints == self.pc_found:
            return False
        self.pc_found = fingerprints
        if found:
            log.info("VPN: найден VPN этого компьютера — %s; проверяю, выводит ли он за границу",
                     ", ".join(server.name for server in found))
        else:
            log.info("VPN: VPN-клиента на этом компьютере не видно (порты %s) — %s",
                     ", ".join(str(port) for _scheme, _host, port in pc_proxy_candidates()),
                     "хожу по подписке" if self.subscription else "хожу обычным интернетом компьютера")
        for server in found:
            # Только что включённый VPN компьютера не ждёт, пока истечёт чёрный список после прошлой неудачи.
            self.state.data.get("blacklist", {}).pop(server.fingerprint, None)
        return True

    # --- проверка серверов

    async def _probe_one(
        self, session: aiohttp.ClientSession, port: int, server: Server, fragment: bool,
        semaphore: asyncio.Semaphore | None = None,
    ) -> ProbeResult:
        proxy = f"http://127.0.0.1:{port}"
        result = ProbeResult(server.fingerprint, server.name, False, fragment=fragment)
        async with semaphore or contextlib.nullcontext():
            try:
                started = time.monotonic()
                async with session.get(PROBE_URL, proxy=proxy) as response:
                    await response.read()
                    if response.status not in (200, 204):
                        return result
                result.latency_ms = (time.monotonic() - started) * 1000
                async with session.get(TRACE_URL, proxy=proxy) as response:
                    result.country = parse_trace(await response.text())
                result.ok = True
            except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
                pass
        return result

    async def _accepted(self, entries: list[tuple[Server, bool]]) -> list[tuple[Server, bool]]:
        """Отбрасывает ключи, которые Xray не принимает (один кривой ключ ломает весь конфиг)."""
        if await xray_accepts(probe_config(entries, config.VPN_PORT + 1)):
            return entries
        if len(entries) == 1:
            server = entries[0][0]
            self.invalid.add(server.fingerprint)
            log.warning("VPN: Xray не принимает ключ «%s» (%s) — пропускаю", server.name, server.protocol)
            return []
        middle = len(entries) // 2
        return await self._accepted(entries[:middle]) + await self._accepted(entries[middle:])

    async def _probe_batch(self, entries: list[tuple[Server, bool]]) -> dict[str, ProbeResult]:
        entries = await self._accepted(entries)
        if not entries:
            return {}
        base_port = config.VPN_PORT + 1
        path = _write_config(probe_config(entries, base_port), ".probe.json")
        process = await asyncio.create_subprocess_exec(
            config.XRAY_BIN, "run", "-c", str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=XRAY_ENV, preexec_fn=_lower_priority,
        )
        try:
            ports = [base_port + index for index in range(len(entries))]
            if not await _ports_open(ports):
                log.warning("VPN: проверочный Xray не запустился")
                return {}
            semaphore = asyncio.Semaphore(max(1, config.VPN_PROBE_CONCURRENCY))
            timeout = aiohttp.ClientTimeout(total=config.VPN_PROBE_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(force_close=True)) as session:
                results = await asyncio.gather(*(
                    self._probe_one(session, port, server, fragment, semaphore)
                    for port, (server, fragment) in zip(ports, entries)
                ))
            return {result.fingerprint: result for result in results}
        finally:
            await _stop(process)
            path.unlink(missing_ok=True)

    async def _probe_pass(self, entries: list[tuple[Server, bool]]) -> dict[str, ProbeResult]:
        results: dict[str, ProbeResult] = {}
        for start in range(0, len(entries), PROBE_BATCH):
            results.update(await self._probe_batch(entries[start:start + PROBE_BATCH]))
        return results

    async def probe(self, servers: list[Server]) -> dict[str, ProbeResult]:
        """Проверка серверов; в режиме auto упавшие перепроверяются с фрагментацией (или без неё)."""
        mode = config.VPN_FRAGMENT
        known = self.state.data["fragment"]
        first = [(server, mode == "on" or (mode == "auto" and known.get(server.fingerprint) is True)) for server in servers]
        results = await self._probe_pass(first)
        found = sum(1 for result in results.values() if result.usable(self.excluded))
        if mode == "auto" and found < FRAGMENT_RETRY_BELOW:
            retry = [
                (server, not fragment) for server, fragment in first
                if server.fingerprint in results and not results[server.fingerprint].ok
            ]
            if retry:
                for fp, result in (await self._probe_pass(retry)).items():
                    if result.ok:
                        results[fp] = result
        return results

    # --- переключение

    async def activate(self, result: ProbeResult) -> bool:
        """Поднимает основной Xray на выбранном сервере (ключ сначала проверяется, кривой не роняет рабочий)."""
        server = self.servers.get(result.fingerprint)
        if server is None:
            return False
        if not await self._run_with_db(lambda db: main_config(server, result.fragment, config.VPN_PORT, db)):
            log.warning("VPN: Xray не запустился на сервере «%s»", server.name)
            return False
        self.current = result
        self.broken_until = 0.0
        if self.suspect != result.fingerprint:
            self.suspect = None
        self.state.select(result)
        await self.state.save()
        return True

    async def activate_direct(self, quiet: bool = False, force: bool = False) -> None:
        """Рабочих серверов нет: порт остаётся, но трафик идёт напрямую, пока не найдётся сервер.
        force — Xray уже запущен на сервере, который не отвечает: переключить его на прямой выход."""
        if self.current is None and self.ready and not force:
            return
        if not quiet:
            log.warning("VPN: рабочих серверов нет — пока хожу напрямую, ищу сервер дальше")
        await self._run_with_db(lambda db: direct_config(config.VPN_PORT, db))
        self.current = None
        self.state.data["selected"] = None
        await self.state.save()

    def database_port(self) -> int | None:
        """Локальный порт туннеля к общей базе, если Xray запущен и туннель нужен; иначе None — напрямую."""
        if self.ready and not self.db_tunnel_rejected and database_target() is not None:
            return config.VPN_DB_PORT
        return None

    @property
    def ready(self) -> bool:
        """Локальный прокси запущен (через сервер или напрямую)."""
        return self.process is not None and self.process.returncode is None

    async def _run_with_db(self, build) -> bool:
        """Основной Xray с туннелем к общей базе. Не принял туннель (другая версия Xray) — поднимаем без него:
        нейросети и Discord важнее, база тогда пойдёт напрямую."""
        target = database_target() if not self.db_tunnel_rejected else None
        if await self._run_main(build(target)):
            return True
        if target is None or not await self._run_main(build(None)):
            return False
        self.db_tunnel_rejected = True
        log.warning("VPN: Xray не принял туннель к общей базе — база пойдёт напрямую")
        return True

    async def _run_main(self, data: dict) -> bool:
        if not await xray_accepts(data):
            return False
        # Сначала отвязываем старый процесс, иначе его читатель логов примет остановку за падение.
        previous, self.process = self.process, None
        await _stop(previous)
        if self.config_path is not None:
            self.config_path.unlink(missing_ok=True)
        self.config_path = _write_config(data, ".main.json")
        process = await asyncio.create_subprocess_exec(
            config.XRAY_BIN, "run", "-c", str(self.config_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=XRAY_ENV,
        )
        asyncio.create_task(self._pipe_logs(process))
        try:
            if not await _ports_open([config.VPN_PORT]) or process.returncode is not None:
                log.warning("VPN: основной Xray не открыл порт")
                return False
            self.process = process
        finally:
            if self.process is not process:
                await _stop(process)
        return True

    async def _pipe_logs(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line or "deprecated" in line.lower() or "started" in line.lower():
                continue
            if "[Warning]" in line or "[Error]" in line or "failed" in line.lower():
                log.warning("xray: %s", sanitize(line))
            else:
                log.debug("xray: %s", sanitize(line))
        if process is self.process:
            log.warning("VPN: Xray остановился (код %s) — поднимаю заново", await process.wait())
            self.process = None
            self.wakeup.set()

    # --- перепроверка

    async def wait_healthy(self, timeout: float) -> bool:
        """Подождать, пока VPN сменит сбойный сервер, — чтобы ответила сильная модель, а не запасная."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.healthy:
                return True
            await asyncio.sleep(1.0)
        return self.healthy

    @property
    def broken(self) -> bool:
        """Xray запущен, но сервер только что уронил соединение — ждём, пока проверка найдёт рабочий."""
        return self.ready and not self.healthy

    @property
    def healthy(self) -> bool:
        """Через прокси можно ходить: Xray запущен и недавно не ронял соединения."""
        return self.ready and (self.current is None or self.current.ok) and time.time() >= self.broken_until

    @property
    def gemini_ready(self) -> bool:
        current = self.current
        return bool(self.healthy and current and current.usable(self.excluded)
                    and (not config.VPN_CHECK_GEMINI or current.gemini_confirmed))

    def report_failure(self, *, region: bool = False, connection: bool = False) -> None:
        """Нейросеть не достучалась через прокси: сразу перепроверить (не чаще раза в минуту).

        connection=True — прокси не установил соединение: пока проверка не найдёт рабочий сервер,
        запросы идут напрямую (Groq и другие работают и из России), а не ждут таймаутов.
        """
        if not self.started:
            return
        now = time.time()
        if connection and self.current is not None:
            if now >= self.broken_until:
                log.warning("VPN: сервер «%s» не довёз запрос — меняю сервер", self.current.name)
            self.broken_until = now + BROKEN_PAUSE
            # Короткая проверка (gstatic) у такого сервера часто проходит, а настоящие запросы рвутся —
            # поэтому ей не верим: сервер временно в чёрный список, ищем другой.
            self.suspect = self.current.fingerprint
            self.state.data["blacklist"][self.current.fingerprint] = now
            self.state.data["good"].pop(self.current.fingerprint, None)
        if region and self.current is not None:
            # Выход сервера в стране, куда нейросеть не пускает, — этот сервер больше не выбираем.
            self.state.data["blacklist"][self.current.fingerprint] = now
            self.current.gemini_confirmed = False
            self.current.gemini_blocked = True
            self.need_full = True
        if self.current is None and not region:
            # Уже напрямую: новый поиск сервера пойдёт по расписанию, не гоняем проверки на каждый запрос.
            return
        if now - self.last_failure_report < FAILURE_DEBOUNCE:
            return
        self.last_failure_report = now
        self.wakeup.set()

    async def _loop(self, first_delay: float) -> None:
        delay = first_delay
        while True:
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=delay)
            except TimeoutError:
                pass
            self.wakeup.clear()
            try:
                await self.recheck(full=self.need_full or self._full_check_due())
            except Exception:
                log.exception("VPN: ошибка при перепроверке серверов")
            delay = max(60, config.VPN_RECHECK_MINUTES * 60)
            delay = min(delay, self.full_check_hours() * 3600)

    def _full_check_due(self) -> bool:
        last = (self.state.data.get("last_check") or {}).get("at") or 0
        return time.time() - last >= self.full_check_hours() * 3600

    def full_check_hours(self) -> float:
        """Пауза между полными проверками. Без рабочего сервера — чаще, но с каждой неудачей всё реже."""
        if self.current and not (self.subscription and self.direct_failures):
            return config.VPN_FULL_CHECK_HOURS
        initial = SUBSCRIPTION_RETRY / 3600 if self.subscription else DIRECT_RETRY_HOURS
        backoff = initial * 2 ** min(16, max(0, self.direct_failures - 1))
        return min(config.VPN_FULL_CHECK_HOURS, backoff)

    async def _current_alive(self) -> bool:
        """Лёгкая проверка: один запрос через уже запущенный Xray, без перебора всех серверов."""
        current, process = self.current, self.process
        if current is None:
            return False
        server = self.servers.get(current.fingerprint)
        if server is None or process is None or process.returncode is not None:
            current.ok = current.gemini_confirmed = False
            return False
        timeout = aiohttp.ClientTimeout(total=config.VPN_PROBE_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(force_close=True)) as session:
            result = await self._probe_one(session, config.VPN_PORT, server, current.fragment)
        if self.current is not current or self.process is not process:
            return False
        if not result.usable(self.excluded):
            current.ok = current.gemini_confirmed = False
            log.info("VPN: текущий сервер «%s» перестал подходить — проверяю остальные", current.name)
            return False
        if current.country != result.country:
            current.ok = current.gemini_confirmed = False
        if config.VPN_CHECK_GEMINI:
            if current.gemini_confirmed:
                result.gemini_confirmed = True
            else:
                verdict = await self.gemini_answers(result)
                if self.current is not current or self.process is not process:
                    return False
                result.gemini_confirmed = verdict is True
                if verdict is False:
                    current.gemini_blocked = True
                    return False
        self.current = result
        self.broken_until = 0.0
        self.state.select(result)
        await self.state.save()
        log.debug("VPN: «%s» в порядке (%s, %.0f мс)", result.name, result.country, result.latency_ms or 0)
        return True

    async def gemini_answers(self, result: ProbeResult) -> bool | None:
        """Пускает ли Gemini через этот сервер: True — да, False — «страна не поддерживается», None — не понять."""
        server = self.servers.get(result.fingerprint)
        if server is None:
            return None
        port = config.VPN_PORT + 1
        data = probe_config([(server, result.fragment)], port)
        path = _write_config(data, ".gemini.json")
        process = await asyncio.create_subprocess_exec(
            config.XRAY_BIN, "run", "-c", str(path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=XRAY_ENV, preexec_fn=_lower_priority,
        )
        try:
            if not await _ports_open([port]):
                return None
            timeout = aiohttp.ClientTimeout(total=config.VPN_PROBE_TIMEOUT + 4)
            # Ключ — в заголовке, а не в адресе: адрес может попасть в текст ошибки и в лог.
            headers = {"x-goog-api-key": config.GEMINI_API_KEY}
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(GEMINI_CHECK_URL, headers=headers, proxy=f"http://127.0.0.1:{port}") as response:
                    text = await response.text()
            return gemini_verdict(response.status, text)
        except (aiohttp.ClientError, TimeoutError, OSError):
            return None
        finally:
            await _stop(process)
            path.unlink(missing_ok=True)

    async def _confirm_gemini(self, choice: ProbeResult, now: float, checked: set[str]) -> bool:
        checked.add(choice.fingerprint)
        verdict = await self.gemini_answers(choice)
        choice.gemini_confirmed = verdict is True
        if not choice.gemini_confirmed:
            self.state.data["standbys"].pop(choice.fingerprint, None)
        if verdict is False:
            log.info("VPN: через «%s» (%s) Gemini не пускает — пропускаю сервер", choice.name, choice.country)
            choice.gemini_blocked = True
            self.state.data["blacklist"][choice.fingerprint] = now
        return choice.gemini_confirmed

    async def _choose_with_gemini(
        self, current: str | None, results: dict[str, ProbeResult], now: float, checked: set[str] | None = None,
        standbys: tuple[str, ...] = (),
    ) -> ProbeResult | None:
        """Выбирает сервер с подтверждением Gemini, при неопределённом ответе — для общего трафика."""
        choose_args = (self.excluded, config.VPN_SWITCH_THRESHOLD, config.VPN_SWITCH_MIN_GAIN_MS)
        if not config.VPN_CHECK_GEMINI:
            return choose(current, results, *choose_args)
        if checked is None:
            checked = set()
        remaining = {fp: result for fp, result in results.items() if fp not in checked}
        while len(checked) < GEMINI_CHECK_TRIES:
            preferred = {fp: remaining[fp] for fp in standbys if fp in remaining}
            choice = choose(None, preferred, *choose_args) or choose(current, remaining, *choose_args)
            if choice is None:
                break
            if await self._confirm_gemini(choice, now, checked):
                return choice
            remaining.pop(choice.fingerprint)
        # Сеть или ключ подвели: общий трафик может идти через сервер без подтверждения Gemini.
        return choose(current, results, *choose_args)

    async def _check_standby(self, results: dict[str, ProbeResult], now: float, checked: set[str]) -> None:
        """Один оставшийся запрос полной проверки — на один из двух лучших запасных серверов."""
        if len(checked) >= GEMINI_CHECK_TRIES:
            return
        alternatives = sorted((r for fp, r in results.items() if fp not in checked
                               and not fp.startswith(PC_PREFIX) and r.usable(self.excluded)),
                              key=lambda r: r.latency_ms or float("inf"))[:STANDBY_COUNT]
        if alternatives:
            recent = self.state.data["standbys"]
            candidate = min(alternatives, key=lambda r: recent.get(r.fingerprint, 0))
            if await self._confirm_gemini(candidate, now, checked):
                recent[candidate.fingerprint] = now
                self.state.recent_standbys(now)

    def _running_route(self, result: ProbeResult) -> bool:
        return bool(self.ready and self.current and self.current.fingerprint == result.fingerprint
                    and self.current.fragment == result.fragment)

    async def _select_route(
        self, current: str | None, results: dict[str, ProbeResult], now: float, checked: set[str],
        standbys: tuple[str, ...] = (),
    ) -> ProbeResult | None:
        for _ in results:
            choice = await self._choose_with_gemini(current, results, now, checked, standbys)
            if choice is None:
                break
            if self._running_route(choice):
                self.current = choice
                self.state.select(choice)
                return choice
            if await self.activate(choice):
                return choice
            choice.ok = False
        return None

    async def recheck(self, full: bool = True) -> dict | None:
        """full=False — сначала лёгкая проверка текущего сервера; полная — только если он не отвечает."""
        async with self.lock:
            if self.started and not self.ready:
                # Xray упал: сразу поднимаем его заново, чтобы Discord и нейросети не ждали полной проверки.
                if not (self.current and await self.activate(self.current)):
                    await self.activate_direct()
            if not full and self.current is None and self.ready:
                # Напрямую: все серверы перебираем только по расписанию (_full_check_due). Но если на компьютере
                # включили VPN — проверяем его сразу (это пара прокси, а не сотни серверов).
                if not (await self.refresh_pc_proxies() and self.pc_found):
                    return self.status()
            # Сначала — один запрос через текущий сервер: жив — полную проверку (если пора) делаем спокойно,
            # мёртв — быстро ищем замену среди выборки, а не ждём проверки всех сотен серверов.
            suspect = self.current is not None and self.current.fingerprint == self.suspect
            alive = self.current is not None and not suspect and await self._current_alive()
            if not full and alive:
                return self.status()
            quick = self.current is not None and not alive and not self.need_full
            self.need_full = False
            await self.refresh_servers()
            now = time.time()
            blocked = self.state.blacklisted(now)
            recent = self.state.recent_standbys(now)
            standbys = tuple(recent) if config.VPN_CHECK_GEMINI and self.current and not alive else ()
            current = self.current.fingerprint if self.current else None
            pool = [server for fp, server in self.servers.items() if fp not in self.invalid
                    and not (self.auto_pc_fallback and fp.startswith(PC_PREFIX))]
            candidates = [s for s in pool if s.fingerprint not in blocked]
            batches = []
            if quick:
                sample = quick_sample(candidates, self.state.data["good"], standbys=standbys)
                sampled = {s.fingerprint for s in sample}
                batches.append(sample)
                candidates = [s for s in candidates if s.fingerprint not in sampled]
            batches.extend((candidates, [s for s in pool if s.fingerprint in blocked]))
            previous = self.current.name if self.current else None
            results, choice = {}, None
            checked: set[str] = set()
            for index, batch in enumerate(batches):
                if not batch:
                    continue
                if index:
                    quick = False
                found = await self.probe(batch)
                results.update(found)
                choice = await self._select_route(current, found, now, checked, standbys)
                if choice is not None:
                    break
            if choice is None:
                quick = False
                self.direct_failures += 1
                if self.auto_pc_fallback:
                    await self.refresh_pc_proxies()
                    local = await self.probe([s for fp, s in self.servers.items() if fp.startswith(PC_PREFIX)])
                    choice = await self._select_route(current, local, now, checked)
                    results.update(local)
            else:
                self.direct_failures = 0
                if full and not quick and choice.gemini_confirmed and config.VPN_CHECK_GEMINI:
                    await self._check_standby(results, now, checked)
            self.state.record(results, now)
            working = sum(1 for result in results.values() if result.usable(self.excluded))
            wrong_country = sum(
                1 for result in results.values() if result.ok and result.country in self.excluded
            )
            if choice is None:
                if current in results and results[current].ok and self._running_route(results[current]):
                    self.current = results[current]  # выход неудачный, но связь есть — лучше, чем ничего
                else:
                    await self.activate_direct(quiet=True)
                log.warning(
                    "VPN: проверено %d, рабочих 0%s — %s",
                    len(results), f" (выход в исключённых странах: {wrong_country})" if wrong_country else "",
                    f"остаюсь на «{self.current.name}»" if self.current else
                    f"работаю напрямую, следующая попытка через {self.full_check_hours() * 60:.0f} мин",
                )
            else:
                log.info(
                    "VPN: проверено %d, рабочих %d, выбран «%s» (%s, %.0f мс)%s%s",
                    len(results), working, choice.name, choice.country, choice.latency_ms or 0,
                    ", с фрагментацией" if choice.fragment else "",
                    f", вместо «{previous}»" if previous and previous != choice.name else "",
                )
            self.last_summary = {"at": now, "checked": len(results), "working": working}
            if not quick:
                # Время полной проверки — от него считается следующая по расписанию; быструю не учитываем.
                self.state.data["last_check"] = self.last_summary
            await self.state.save()
            return self.status()

    # --- статус для /oleg-vpn

    def status(self) -> dict:
        selected = self.state.selected if self.started else None
        return {
            "enabled": self.enabled,
            "running": self.started and self.ready,
            "direct": self.started and self.ready and self.current is None,
            "required": self.required,
            "server": (self.current.name if self.current else (selected or {}).get("name")),
            "country": (self.current.country if self.current else (selected or {}).get("country")),
            "latency_ms": (self.current.latency_ms if self.current else (selected or {}).get("latency_ms")),
            "fragment": bool(self.current.fragment) if self.current else False,
            "servers": len(self.servers),
            "last_check": self.last_summary or (self.state.data.get("last_check") if self.started else None),
        }


VPN_CLIENT = VPN()
