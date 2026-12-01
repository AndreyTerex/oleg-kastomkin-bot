"""Сетевая живучесть Олега: запасной DNS, маршруты и быстрое восстановление после включения/выключения VPN на ПК.

Что ломалось. Бот крутится в Docker Desktop на Windows. Владелец включает или выключает VPN-клиент компьютера —
у контейнера на десятки секунд пропадает DNS («Temporary failure in name resolution»), рвутся открытые
соединения, а discord.py ждёт переподключения минутами. Здесь всё, что делает бота к этому безразличным.

1. Запасной DNS (FallbackResolver для aiohttp, libpq_hostaddr для базы). Системный резолвер не ответил за
   пару секунд — берём адрес из кеша последних рабочих адресов (data/dns-cache.json, переживает перезапуск),
   спрашиваем публичные DNS 1.1.1.1 / 8.8.8.8 напрямую по UDP или через DNS-over-HTTPS (напрямую, через VPN бота
   или через VPN компьютера). В кеш не попадают «фальшивые» адреса VPN-клиентов в режиме TUN (198.18.0.0/15)
   и внутренние адреса: они работают, только пока VPN включён.
2. Маршруты. У каждой сетевой операции до трёх путей: напрямую, VPN бота (Xray, VPN_PROXY_URL) и VPN
   компьютера (HTTP-прокси VPN-клиента, найденный на host.docker.internal). RouteMemory помнит рабочий путь,
   а сбойный откладывает на минуту. PcProxyWatch раз в 20 с смотрит, не включили ли VPN на компьютере.
3. Discord. Запросы REST, не дошедшие до Discord (ошибка подключения — запрос точно не отправлен), повторяются по
   другому маршруту; переподключение шлюза — не дольше 15 с (CappedBackoff вместо паузы до 17 минут у
   discord.py). Смена сети (VPN компьютера включили/выключили, DNS пропал и вернулся) — сразу проверяем шлюз
   пульсом: Discord не ответил за 6 с — переподключаемся с RESUME, не дожидаясь минутного таймаута.
4. Страховка нажатий кнопок (install_auto_defer): обработчик не ответил Discord за ~2 с (база через VPN думает) —
   бот сам подтверждает нажатие, а ответ обработчика уходит правкой сообщения или followup.
5. Сила экземпляра (gemini_strength): для выбора главного экземпляра общей базы — у кого работает Gemini.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import random
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request
import ssl
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from aiohttp.abc import AbstractResolver

import config

log = logging.getLogger("scrimbot.net")

# --- DNS ------------------------------------------------------------------------------

# Столько ждём системный резолвер (Docker DNS): после смены сети он не отвечает десятки секунд.
SYSTEM_DNS_TIMEOUT = 2.5
# Системный DNS только что подвёл — столько секунд сразу идём запасным путём, не тратя 2,5 с на каждый адрес.
SYSTEM_DNS_PAUSE = 20.0
# Адрес из кеша «свежий» столько секунд: при сбое системного DNS берём его сразу. Старше — сначала
# спрашиваем публичные DNS, а старый адрес — последняя надежда (до DNS_CACHE_MAX_AGE).
DNS_CACHE_FRESH = 6 * 3600
DNS_CACHE_MAX_AGE = 14 * 24 * 3600
DNS_CACHE_FILE = "dns-cache.json"
DNS_CACHE_LIMIT = 200
PUBLIC_DNS = ("1.1.1.1", "8.8.8.8")
# DNS-over-HTTPS по IP-адресу: сертификаты 1.1.1.1 и 8.8.8.8 выписаны и на сами IP — имя резолвить не нужно.
DOH_ENDPOINTS = ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve")
UDP_DNS_TIMEOUT = 1.2
DOH_TIMEOUT = 3.0
# Адреса VPN-клиентов в режиме TUN (fake-ip у Clash, sing-box, Hiddify): живут, только пока VPN включён.
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")


def _cacheable(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and ip.is_global and ip not in _FAKE_IP


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _encode_name(host: str) -> bytes:
    labels = host.rstrip(".").encode("idna").split(b".")
    if any(not label or len(label) > 63 for label in labels):
        raise ValueError("bad hostname")
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\0"


def build_query(host: str, query_id: int) -> bytes:
    """DNS-запрос записи A (RFC 1035) — без сторонних библиотек."""
    return struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0) + _encode_name(host) + struct.pack(">HH", 1, 1)


def _skip_name(data: bytes, offset: int) -> int:
    while True:
        length = data[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length


def parse_answer(data: bytes, query_id: int) -> list[str]:
    """IPv4-адреса из ответа DNS (записи A, в том числе после CNAME)."""
    if len(data) < 12:
        return []
    ident, flags, questions, answers = struct.unpack(">HHHH", data[:8])
    if ident != query_id or not flags & 0x8000 or flags & 0x000F:
        return []
    offset = 12
    for _ in range(questions):
        offset = _skip_name(data, offset) + 4
    found = []
    for _ in range(answers):
        offset = _skip_name(data, offset)
        kind, _klass, _ttl, length = struct.unpack(">HHIH", data[offset:offset + 10])
        offset += 10
        if kind == 1 and length == 4:
            found.append(socket.inet_ntoa(data[offset:offset + 4]))
        offset += length
    return found


def udp_lookup(host: str, server: str, timeout: float = UDP_DNS_TIMEOUT) -> list[str]:
    query_id = random.randrange(1, 65536)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(build_query(host, query_id), (server, 53))
        data, _ = sock.recvfrom(4096)
    return parse_answer(data, query_id)


def doh_lookup(host: str, endpoint: str, proxy: str | None = None, timeout: float = DOH_TIMEOUT) -> list[str]:
    """DNS-over-HTTPS (JSON-формат Cloudflare и Google): ответ проверяется сертификатом, подделать его в пути нельзя."""
    url = f"{endpoint}?{urllib.parse.urlencode({'name': host, 'type': 'A'})}"
    request = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    handlers = [urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    handlers.append(urllib.request.ProxyHandler({"https": proxy} if proxy else {}))
    with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
        payload = json.loads(response.read(65536))
    if payload.get("Status") != 0:
        return []
    return [answer["data"] for answer in payload.get("Answer") or []
            if answer.get("type") == 1 and _is_ip(str(answer.get("data", "")))]


class DnsCache:
    """Последние рабочие адреса: память + data/dns-cache.json. Потокобезопасный: им пользуются и потоки базы."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[list[str], float]] = {}
        self.lock = threading.Lock()
        self.loaded_from: str | None = None
        self.dirty = False
        self.saved_at = 0.0
        # Сбой системного DNS: до какого момента (monotonic) не ждём его, и когда последний раз выручил запасной.
        self.system_down_until = 0.0
        self.system_failed_at: float | None = None
        self.fallback_used_at: float | None = None
        self.fallback_source: str | None = None

    def path(self) -> Path:
        return Path(config.DATA_DIR) / DNS_CACHE_FILE

    def _load(self) -> None:
        path = str(self.path())
        if self.loaded_from == path:
            return
        self.loaded_from = path
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for host, item in raw.items():
            try:
                addresses = [a for a in item["addresses"] if _cacheable(a)]
                at = float(item["at"])
            except (KeyError, TypeError, ValueError):
                continue
            if addresses and host not in self.entries:
                self.entries[host] = (addresses, at)

    def remember(self, host: str, addresses: list[str]) -> None:
        good = [a for a in dict.fromkeys(addresses) if _cacheable(a)]
        if not good or _is_ip(host):
            return
        with self.lock:
            self._load()
            previous = self.entries.get(host)
            now = time.time()
            self.entries[host] = (good[:8], now)
            if previous is None or previous[0] != good[:8] or now - previous[1] > 3600:
                self.dirty = True
        self.save()

    def get(self, host: str, max_age: float) -> list[str]:
        with self.lock:
            self._load()
            item = self.entries.get(host)
        if item and time.time() - item[1] <= max_age:
            return list(item[0])
        return []

    def save(self, force: bool = False) -> None:
        with self.lock:
            if not self.dirty or (not force and time.monotonic() - self.saved_at < 30):
                return
            if len(self.entries) > DNS_CACHE_LIMIT:
                keep = sorted(self.entries.items(), key=lambda item: item[1][1], reverse=True)[:DNS_CACHE_LIMIT]
                self.entries = dict(keep)
            data = {host: {"addresses": addresses, "at": at} for host, (addresses, at) in self.entries.items()}
            self.dirty = False
            self.saved_at = time.monotonic()
        path = self.path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            log.debug("DNS: кеш адресов не сохранился", exc_info=True)

    # --- сбой системного DNS

    def system_failed(self) -> None:
        first = self.system_failed_at is None
        self.system_failed_at = time.time()
        self.system_down_until = time.monotonic() + SYSTEM_DNS_PAUSE
        if first:
            log.warning("DNS: системный резолвер не отвечает (обычно после включения/выключения VPN на компьютере) "
                        "— беру адреса из кеша и у публичных DNS")
            network_changed("пропал DNS")

    def system_ok(self) -> None:
        if self.system_failed_at is not None:
            log.info("DNS: системный резолвер снова отвечает")
            self.system_failed_at = None
            self.system_down_until = 0.0
            network_changed("DNS вернулся")

    @property
    def system_paused(self) -> bool:
        return time.monotonic() < self.system_down_until

    # --- запасной путь

    def fallback(self, host: str) -> list[str]:
        """Адреса без системного резолвера: свежий кеш → публичные DNS (UDP) → DoH (напрямую, через VPN) →
        старый кеш. Синхронно: вызывается из потока (aiohttp — через to_thread, база — из своего потока)."""
        fresh = self.get(host, DNS_CACHE_FRESH)
        if fresh:
            return self._used(fresh, "кеш")
        for name, lookup in self._live_lookups(host):
            try:
                found = [a for a in lookup() if _is_ip(a)]
            except (OSError, ValueError, struct.error, IndexError, KeyError, TypeError):
                continue
            if found:
                self.remember(host, found)
                return self._used(found, name)
        stale = self.get(host, DNS_CACHE_MAX_AGE)
        if stale:
            return self._used(stale, "старый кеш")
        return []

    def _live_lookups(self, host: str):
        for server in PUBLIC_DNS:
            yield f"DNS {server}", lambda server=server: udp_lookup(host, server)
        for proxy_name, proxy in [("напрямую", None)] + proxy_routes():
            for endpoint in DOH_ENDPOINTS:
                yield (f"DoH {urllib.parse.urlsplit(endpoint).hostname} {proxy_name}",
                       lambda endpoint=endpoint, proxy=proxy: doh_lookup(host, endpoint, proxy))

    def _used(self, addresses: list[str], source: str) -> list[str]:
        self.fallback_used_at = time.time()
        self.fallback_source = source
        return addresses

    def status(self) -> str:
        if self.system_failed_at is not None:
            return f"⚠️ системный не отвечает с <t:{int(self.system_failed_at)}:T> — запасной ({self.fallback_source or 'кеш'})"
        if self.fallback_used_at and time.time() - self.fallback_used_at < 3600:
            return f"системный (запасной выручал <t:{int(self.fallback_used_at)}:R>)"
        return "системный"


DNS = DnsCache()


def resolve_system(host: str, timeout: float = SYSTEM_DNS_TIMEOUT) -> list[str] | None:
    """getaddrinfo с ограничением времени (из синхронного кода). None — системный резолвер не справился."""
    result: list[list[str] | None] = [None]
    done = threading.Event()

    def work():
        try:
            infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
            result[0] = [info[4][0] for info in infos]
        except OSError:
            result[0] = None
        finally:
            done.set()

    threading.Thread(target=work, name="oleg-dns", daemon=True).start()
    if not done.wait(timeout):
        return None
    return result[0] or None


def libpq_hostaddr(host: str) -> str | None:
    """Для базы (libpq сам резолвит имя и таймаут на это не распространяется): системный DNS работает — None
    (пусть libpq резолвит как обычно); не работает — IP из запасного резолвера для параметра hostaddr.
    Имя хоста при этом остаётся в host: по нему проверяется сертификат (verify-full)."""
    if not host or _is_ip(host) or host.startswith("/") or host in ("localhost",):
        return None
    if not DNS.system_paused:
        found = resolve_system(host)
        if found:
            DNS.remember(host, found)
            DNS.system_ok()
            return None
        DNS.system_failed()
    addresses = DNS.fallback(host)
    return addresses[0] if addresses else None


_NOT_FOUND = {getattr(socket, name) for name in ("EAI_NONAME", "EAI_NODATA") if hasattr(socket, name)}


def dns_outage(error: BaseException) -> bool:
    """Резолвер не ответил (таймаут, «временный сбой»), а не сказал «такого имени нет»."""
    if isinstance(error, socket.gaierror):
        return error.errno not in _NOT_FOUND
    return True


class FallbackResolver(AbstractResolver):
    """Резолвер aiohttp: системный, а при его сбое — запасной (см. DnsCache.fallback)."""

    def __init__(self) -> None:
        self._system = aiohttp.ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET):
        if _is_ip(host) or host == "localhost" or host.endswith(".internal") or "." not in host:
            return await self._system.resolve(host, port, family)
        if not DNS.system_paused:
            try:
                result = await asyncio.wait_for(self._system.resolve(host, port, family), SYSTEM_DNS_TIMEOUT)
            except (OSError, TimeoutError) as error:
                if not dns_outage(error):
                    # «Такого имени нет» — это ответ, а не сбой. Но если имя работало раньше, выручит кеш.
                    known = DNS.get(host, DNS_CACHE_MAX_AGE)
                    if not known:
                        raise
                    return self._results(host, port, DNS._used(known, "кеш"))
                DNS.system_failed()
            else:
                DNS.remember(host, [item["host"] for item in result])
                DNS.system_ok()
                return result
        addresses = await asyncio.to_thread(DNS.fallback, host)
        if not addresses:
            raise OSError(socket.EAI_AGAIN, f"DNS: адрес {host} не найден ни системным, ни запасным резолвером")
        return self._results(host, port, addresses)

    @staticmethod
    def _results(host: str, port: int, addresses: list[str]) -> list[dict]:
        return [{"hostname": host, "host": address, "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": socket.AI_NUMERICHOST} for address in addresses]

    async def close(self) -> None:
        await self._system.close()


def connector(**options) -> aiohttp.TCPConnector:
    """TCPConnector с запасным DNS — для всех сессий aiohttp бота (вызывать внутри работающего event loop)."""
    return aiohttp.TCPConnector(resolver=FallbackResolver(), **options)


def session(**options) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=connector(), **options)


# --- маршруты ---------------------------------------------------------------------------

DIRECT, VPN, PC = "direct", "vpn", "pc"
ROUTE_NAMES = {DIRECT: "напрямую", VPN: "VPN бота", PC: "VPN компьютера"}
# Сбойный маршрут не пробуем столько секунд (если есть другие).
ROUTE_COOLDOWN = 60.0


def vpn_proxy() -> str | None:
    from vpn import VPN_CLIENT
    return config.VPN_PROXY_URL if config.VPN_PROXY_URL and VPN_CLIENT.ready else None


def proxy_routes() -> list[tuple[str, str]]:
    """Обходные пути (имя, адрес прокси), которые сейчас есть."""
    routes = []
    if proxy := vpn_proxy():
        routes.append((VPN, proxy))
    if proxy := PC_WATCH.http_proxy:
        routes.append((PC, proxy))
    return routes


def available_routes() -> dict[str, str | None]:
    return {DIRECT: None, **dict(proxy_routes())}


class RouteMemory:
    """Какой маршрут работает у операции: рабочий — первым, сбойный — на минуту в конец очереди."""

    def __init__(self, name: str, prefer: tuple[str, ...] = (DIRECT, VPN, PC)) -> None:
        self.name = name
        self.prefer = prefer
        self.current: str | None = None
        self.failed_until: dict[str, float] = {}
        self.changed_at: float | None = None

    def order(self) -> list[tuple[str, str | None]]:
        routes = available_routes()
        now = time.monotonic()
        names = sorted(routes, key=lambda name: (
            self.failed_until.get(name, 0) > now,  # сбойные — в конец
            name != self.current,
            self.prefer.index(name) if name in self.prefer else len(self.prefer),
        ))
        return [(name, routes[name]) for name in names]

    def first(self) -> tuple[str, str | None]:
        return self.order()[0]

    def ok(self, name: str) -> None:
        self.failed_until.pop(name, None)
        if self.current != name:
            if self.current is not None:
                log.info("%s: работает маршрут «%s»", self.name, ROUTE_NAMES.get(name, name))
            self.current = name
            self.changed_at = time.time()

    def failed(self, name: str) -> None:
        self.failed_until[name] = time.monotonic() + ROUTE_COOLDOWN
        if self.current == name:
            self.current = None

    def describe(self) -> str:
        if self.current is None:
            return "ещё не выбран"
        return ROUTE_NAMES.get(self.current, self.current)


NETWORK_ERRORS = (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError, OSError)

DDRAGON = RouteMemory("Data Dragon")
DATABASE = RouteMemory("Общая база", prefer=(VPN, DIRECT))


async def fetch(session_: aiohttp.ClientSession, url: str, memory: RouteMemory, *, kind: str = "json", **kwargs):
    """GET по рабочему маршруту: не вышло — следующий. kind: json | bytes."""
    last: BaseException | None = None
    for name, proxy in memory.order():
        try:
            async with session_.get(url, proxy=proxy, **kwargs) as response:
                response.raise_for_status()
                data = await (response.json() if kind == "json" else response.read())
        except aiohttp.ClientResponseError:
            raise
        except NETWORK_ERRORS as error:
            memory.failed(name)
            last = error
            continue
        memory.ok(name)
        return data
    raise last or aiohttp.ClientConnectionError("нет маршрутов")


# --- VPN компьютера, найденный после запуска ------------------------------------------------

PC_WATCH_INTERVAL = 20.0


@dataclass
class PcProxyWatch:
    """Раз в 20 с: открыты ли порты VPN-клиента компьютера. Включили или выключили VPN — сразу смена сети."""

    found: tuple[tuple[str, str, int], ...] | None = None
    task: asyncio.Task | None = None
    changed_at: float | None = None
    listeners: list = field(default_factory=list)

    @property
    def http_proxy(self) -> str | None:
        for scheme, host, port in self.found or ():
            if scheme == "http":
                return f"http://{host}:{port}"
        return None

    def describe(self) -> str:
        if not config.PC_PROXY_ENABLED:
            return "поиск выключен (PC_PROXY=off)"
        if self.found is None:
            return "ещё не проверял"
        if not self.found:
            return "не найден"
        return ", ".join(f"{scheme} :{port}" for scheme, _host, port in self.found)

    async def scan(self) -> bool:
        """True — набор найденных портов изменился."""
        from vpn import _port_open, pc_proxy_candidates
        candidates = pc_proxy_candidates()
        opened = await asyncio.gather(*(_port_open(host, port) for _scheme, host, port in candidates))
        found = tuple(candidate for candidate, ok in zip(candidates, opened) if ok)
        if found == self.found:
            return False
        first = self.found is None
        self.found = found
        self.changed_at = time.time()
        if not first:
            log.warning("Сеть: VPN этого компьютера %s", f"включён ({self.describe()})" if found else "выключен")
            network_changed("VPN компьютера " + ("включён" if found else "выключен"))
        return True

    def start(self) -> None:
        if self.task is None and config.PC_PROXY_ENABLED:
            self.task = asyncio.create_task(self._loop())
        global _strength_task
        if _strength_task is None and config.GEMINI_API_KEY:
            _strength_task = asyncio.create_task(_strength_loop())

    async def _loop(self) -> None:
        while True:
            try:
                await self.scan()
            except Exception:
                log.debug("Поиск VPN компьютера не удался", exc_info=True)
            await asyncio.sleep(PC_WATCH_INTERVAL)

    async def stop(self) -> None:
        global _strength_task
        for task in (self.task, _strength_task):
            if task is not None:
                task.cancel()
        self.task = _strength_task = None


PC_WATCH = PcProxyWatch()

# Кого позвать при смене сети: Discord проверит шлюз, база — соединение, VPN бота — серверы.
_listeners: list = []
_last_change = 0.0
CHANGE_DEBOUNCE = 10.0


def on_network_change(callback) -> None:
    if callback not in _listeners:
        _listeners.append(callback)


def network_changed(reason: str) -> None:
    """Сеть поменялась. Может вызываться из любого потока; слушатели — корутины в event loop бота."""
    global _last_change
    now = time.monotonic()
    if now - _last_change < CHANGE_DEBOUNCE:
        return
    _last_change = now
    loop = _LOOP
    if loop is None or loop.is_closed():
        return

    def run():
        for callback in list(_listeners):
            asyncio.ensure_future(_guarded(callback, reason))
    try:
        if _in_loop(loop):
            run()
        else:
            loop.call_soon_threadsafe(run)
    except RuntimeError:
        pass


def _in_loop(loop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


async def _guarded(callback, reason: str) -> None:
    try:
        await callback(reason)
    except Exception:
        log.exception("Сеть: обработчик смены сети упал")


_LOOP: asyncio.AbstractEventLoop | None = None


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _LOOP
    _LOOP = loop


# --- Discord ----------------------------------------------------------------------------------

# Пауза между попытками переподключить шлюз: discord.py сам растит её до 2^10 с, у нас — не больше 15 с.
GATEWAY_MAX_DELAY = 15.0
# Подключение REST к Discord — не дольше этого (по умолчанию в aiohttp 30 с: мёртвый маршрут держал команду).
DISCORD_CONNECT_TIMEOUT = 6.0
# Проверка шлюза пульсом после смены сети: ответа нет столько секунд — переподключаемся с RESUME.
GATEWAY_PROBE_WAIT = 6.0
# Шлюз не подключился столько раз подряд на одном маршруте — пробуем другой.
GATEWAY_FAILS_PER_ROUTE = 2
CONNECT_FAILURES = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)


class DiscordRoutes:
    """Маршрут Discord (REST, шлюз и ответы на нажатия ходят через http.proxy discord.py)."""

    def __init__(self) -> None:
        self.memory = RouteMemory("Discord", prefer=(VPN, DIRECT, PC) if config.VPN_FOR_DISCORD else (DIRECT, VPN, PC))
        self.bot = None
        self.active = DIRECT
        self.gateway_failures = 0
        self.probing = False
        self.last_reconnect: float | None = None

    def attach(self, bot) -> None:
        """До входа в Discord: запасной DNS для сессии discord.py и обёртка запросов со сменой маршрута."""
        self.bot = bot
        self.memory.prefer = (VPN, DIRECT, PC) if config.VPN_FOR_DISCORD else (DIRECT, VPN, PC)
        http = bot.http
        if not isinstance(getattr(http, "connector", None), aiohttp.BaseConnector):
            http.connector = connector(limit=0)
        self.apply(*self.memory.first())
        original = http.request

        async def request(route, **kwargs):
            kwargs.setdefault("timeout", aiohttp.ClientTimeout(total=120, sock_connect=DISCORD_CONNECT_TIMEOUT))
            tried: set[str] = set()
            while True:
                used = self.active
                tried.add(used)
                try:
                    result = await original(route, **kwargs)
                except CONNECT_FAILURES as error:
                    # Соединение не установилось — запрос до Discord не дошёл, повтор безопасен.
                    if self.active == used:
                        self.switch(used, error, exclude=tried)
                    else:
                        self.memory.failed(used)  # параллельный запрос уже переключил маршрут
                    if self.active in tried:
                        raise
                    continue
                self.memory.ok(used)
                return result

        http.request = request
        on_network_change(self.network_changed)

    def apply(self, name: str, proxy: str | None) -> None:
        self.active = name
        if self.bot is not None:
            self.bot.http.proxy = proxy

    def switch(self, failed: str, error: BaseException | None = None, exclude=()) -> bool:
        """Маршрут не работает — на следующий. False — переключаться некуда."""
        self.memory.failed(failed)
        for name, proxy in self.memory.order():
            if name != failed and name not in exclude:
                log.warning("Discord: маршрут «%s» не отвечает (%s) — переключаюсь на «%s»",
                            ROUTE_NAMES.get(failed, failed), type(error).__name__ if error else "шлюз",
                            ROUTE_NAMES.get(name, name))
                self.apply(name, proxy)
                self.gateway_failures = 0
                return True
        return False

    # --- шлюз

    def gateway_failed(self) -> None:
        """Шлюз не подключился (вызывает CappedBackoff перед каждой паузой discord.py)."""
        self.gateway_failures += 1
        if self.gateway_failures >= GATEWAY_FAILS_PER_ROUTE:
            if not self.switch(self.active):
                self.gateway_failures = 0

    def gateway_connected(self) -> None:
        self.gateway_failures = 0
        self.memory.ok(self.active)

    async def network_changed(self, reason: str) -> None:
        await asyncio.sleep(3)  # сеть устаканивается: маршрут TUN, DNS
        await self.probe_gateway(reason)

    async def probe_gateway(self, reason: str) -> bool:
        """Жив ли шлюз: внеочередной пульс. Нет ответа за GATEWAY_PROBE_WAIT — RESUME через новое соединение.
        True — шлюз ответил (или проверять нечего)."""
        bot = self.bot
        ws = getattr(bot, "ws", None) if bot is not None else None
        keep_alive = getattr(ws, "_keep_alive", None)
        if ws is None or keep_alive is None or self.probing or bot.is_closed():
            return True
        self.probing = True
        try:
            sent = time.perf_counter()
            try:
                await asyncio.wait_for(ws.send_heartbeat(keep_alive.get_payload()), 3)
            except Exception:
                pass
            deadline = sent + GATEWAY_PROBE_WAIT
            while time.perf_counter() < deadline:
                if getattr(keep_alive, "_last_ack", 0) >= sent:
                    return True
                if getattr(bot, "ws", None) is not ws:
                    return True  # discord.py уже переподключается сам
                await asyncio.sleep(0.25)
            log.warning("Discord: шлюз не ответил на пульс после смены сети (%s) — переподключаюсь с RESUME", reason)
            self.last_reconnect = time.time()
            try:
                await asyncio.wait_for(ws.close(code=4000), 5)
            except Exception:
                log.debug("Discord: закрыть зависшее соединение не вышло", exc_info=True)
            return False
        finally:
            self.probing = False

    def describe(self) -> str:
        name = ROUTE_NAMES.get(self.active, self.active)
        return name if self.memory.current == self.active else f"{name} (проверяется)"


DISCORD = DiscordRoutes()


def install_capped_backoff() -> None:
    """discord.client.ExponentialBackoff → пауза переподключения не больше GATEWAY_MAX_DELAY и смена маршрута."""
    import discord.client
    from discord.backoff import ExponentialBackoff

    if getattr(discord.client.ExponentialBackoff, "_oleg_capped", False):
        return

    class CappedBackoff(ExponentialBackoff):
        _oleg_capped = True

        def delay(self):
            super().delay()  # счёт попыток и сброс после затишья — как у discord.py
            DISCORD.gateway_failed()
            return random.uniform(0.5, min(GATEWAY_MAX_DELAY, 2 ** self._exp))

    discord.client.ExponentialBackoff = CappedBackoff


# --- страховка нажатий кнопок --------------------------------------------------------------

# Через столько секунд от создания нажатия бот сам подтверждает его, если обработчик ещё не ответил:
# у Discord на это 3 с, а сеть, база через VPN и подтверждение владения уже съели часть.
AUTO_DEFER_AT = 2.0
AUTO_DEFER_MIN = 0.3


def _interaction_age(interaction) -> float:
    try:
        import discord
        created = discord.utils.snowflake_time(interaction.id).timestamp()
    except Exception:
        return 0.0
    return max(0.0, time.time() - created)


# У InteractionResponse есть __slots__ — своё состояние держим здесь, по id объекта. Объект хранится в словаре
# (id не переиспользуется, пока запись жива), запись живёт 15 минут — столько Discord принимает ответы на нажатие.
_ACKING: dict[int, object] = {}
_AUTO_DEFERRED: dict[int, object] = {}
AUTO_DEFER_KEEP = 15 * 60


def _acking(response) -> bool:
    return id(response) in _ACKING


def _auto_deferred(response) -> bool:
    return id(response) in _AUTO_DEFERRED


async def _auto_defer(interaction) -> None:
    response = interaction.response
    if response.is_done() or _acking(response):
        return
    _ACKING[id(response)] = response
    try:
        await _ORIGINAL["defer"](response)
        _AUTO_DEFERRED[id(response)] = response
        asyncio.get_running_loop().call_later(AUTO_DEFER_KEEP, _AUTO_DEFERRED.pop, id(response), None)
        log.info("Нажатие подтверждено заранее: обработчик не уложился в %.1f с", AUTO_DEFER_AT)
    except Exception as error:
        log.debug("Заранее подтвердить нажатие не вышло: %s", error)
    finally:
        _ACKING.pop(id(response), None)


_ORIGINAL: dict = {}
_EDIT_KEYS = ("content", "embed", "embeds", "attachments", "view", "allowed_mentions")
_SEND_KEYS = ("content", "embed", "embeds", "file", "files", "view", "tts", "ephemeral", "allowed_mentions",
              "suppress_embeds", "silent", "poll")


def install_auto_defer() -> None:
    """Кнопки и меню: не ответил обработчик за ~2 с — подтверждаем нажатие сами (тип «обновлю сообщение», его
    не видно), а его ответ превращаем: edit_message → правка исходного сообщения, send_message → followup."""
    from discord.interactions import InteractionResponse
    from discord.ui.view import BaseView

    if _ORIGINAL:
        return
    _ORIGINAL.update(defer=InteractionResponse.defer, edit=InteractionResponse.edit_message,
                     send=InteractionResponse.send_message, modal=InteractionResponse.send_modal,
                     task=BaseView._scheduled_task)

    async def wait_ack(response) -> None:
        while _acking(response):
            await asyncio.sleep(0.05)

    def marked(name):
        async def call(self, *args, **kwargs):
            original = _ORIGINAL[name]
            await wait_ack(self)
            if _auto_deferred(self):
                return await fallback(name, self, *args, **kwargs)
            _ACKING[id(self)] = self
            try:
                return await original(self, *args, **kwargs)
            finally:
                _ACKING.pop(id(self), None)
        return call

    async def fallback(name, response, *args, **kwargs):
        interaction = response._parent
        if name == "defer":
            return None
        if name == "edit":
            await interaction.edit_original_response(**{k: v for k, v in kwargs.items() if k in _EDIT_KEYS})
            return None
        if name == "send":
            if args:
                kwargs["content"] = args[0]
            await interaction.followup.send(**{k: v for k, v in kwargs.items() if k in _SEND_KEYS})
            return None
        return await _ORIGINAL[name](response, *args, **kwargs)  # окно после подтверждения не открыть — пусть упадёт

    InteractionResponse.defer = marked("defer")
    InteractionResponse.edit_message = marked("edit")
    InteractionResponse.send_message = marked("send")
    InteractionResponse.send_modal = marked("modal")

    async def scheduled(self, item, interaction):
        delay = max(AUTO_DEFER_MIN, AUTO_DEFER_AT - _interaction_age(interaction))
        timer = asyncio.get_running_loop().call_later(
            delay, lambda: asyncio.ensure_future(_auto_defer(interaction)))
        try:
            return await _ORIGINAL["task"](self, item, interaction)
        finally:
            timer.cancel()

    BaseView._scheduled_task = scheduled


# --- сила экземпляра: работает ли у него Gemini -------------------------------------------------

GEMINI_PROBE_TTL = 600.0
_strength: tuple[float, bool, str] | None = None


async def gemini_strength(force: bool = False) -> tuple[bool, str]:
    """(сильный, почему). Сильный — у экземпляра работает Gemini (сильные модели): через VPN бота, напрямую или
    через VPN компьютера. Проверка — список моделей (лимит генераций не тратит), результат живёт 10 минут."""
    global _strength
    from vpn import VPN_CLIENT, GEMINI_CHECK_URL, gemini_verdict

    if not config.GEMINI_API_KEY:
        return False, "нет ключа Gemini"
    if VPN_CLIENT.gemini_ready:
        _strength = (time.monotonic(), True, "Gemini через VPN бота")
        return True, _strength[2]
    if not force and _strength and time.monotonic() - _strength[0] < GEMINI_PROBE_TTL:
        return _strength[1], _strength[2]
    verdict, reason = False, "Gemini недоступен"
    routes = [(DIRECT, None)] + ([(PC, PC_WATCH.http_proxy)] if PC_WATCH.http_proxy else [])
    try:
        async with session(timeout=aiohttp.ClientTimeout(total=8)) as client:
            for name, proxy in routes:
                try:
                    async with client.get(GEMINI_CHECK_URL, headers={"x-goog-api-key": config.GEMINI_API_KEY},
                                          proxy=proxy, allow_redirects=False) as response:
                        if gemini_verdict(response.status, await response.text()):
                            verdict, reason = True, f"Gemini {ROUTE_NAMES[name]}"
                            break
                except NETWORK_ERRORS:
                    continue
    except Exception:
        log.debug("Проверка Gemini не удалась", exc_info=True)
    _strength = (time.monotonic(), verdict, reason)
    return verdict, reason


_strength_task: asyncio.Task | None = None


async def _strength_loop() -> None:
    """Раз в 10 минут: работает ли Gemini (для метки силы в подключении к базе и для /oleg-status)."""
    while True:
        await asyncio.sleep(GEMINI_PROBE_TTL)
        try:
            await gemini_strength(force=True)
        except Exception:
            log.debug("Проверка Gemini не удалась", exc_info=True)


def strength_cached() -> tuple[bool, str]:
    from vpn import VPN_CLIENT
    if not config.GEMINI_API_KEY:
        return False, "нет ключа Gemini"
    if VPN_CLIENT.gemini_ready:
        return True, "Gemini через VPN бота"
    if _strength and time.monotonic() - _strength[0] < GEMINI_PROBE_TTL * 3:
        return _strength[1], _strength[2]
    return False, "Gemini не проверен"


# Метка силы в application_name подключения к базе: по ней резервный экземпляр видит, кто владеет базой.
STRONG_MARK = " gemini"


def application_suffix() -> str:
    return STRONG_MARK if strength_cached()[0] else ""


# --- статус ---------------------------------------------------------------------------------------


def status_lines(bot=None, llm_client=None) -> list[str]:
    """Для /oleg-status: какой маршрут сейчас у Discord, базы, нейросетей, Data Dragon и DNS."""
    lines = [f"Discord — {DISCORD.describe()}"]
    backend = getattr(bot, "shared_state", None) if bot is not None else None
    if backend is not None:
        route = "VPN бота (туннель)" if getattr(backend, "via_tunnel", False) else "напрямую"
        if getattr(backend, "hostaddr_used", False):
            route += ", адрес от запасного DNS"
        lines.append(f"База — {route}")
    if llm_client is not None:
        lines.append(f"Нейросети — {llm_routes(llm_client)}")
    lines.append(f"Data Dragon — {DDRAGON.describe()}")
    lines.append(f"DNS — {DNS.status()}")
    lines.append(f"VPN компьютера — {PC_WATCH.describe()}")
    return lines


def llm_routes(client) -> str:
    """Маршрут нейросетей по памяти llm.LLMClient (только чтение)."""
    saved = getattr(client, "_working_proxy", {}) or {}
    region = getattr(client, "_direct_region_until", {}) or {}
    now = time.monotonic()
    parts = []
    for provider in dict.fromkeys(p.name for p in getattr(client, "providers", [])):
        if provider in saved and saved[provider][2] > now:
            proxy = saved[provider][0]
            parts.append(f"{provider}: {route_of(proxy)}")
        elif region.get(provider, 0) > now:
            parts.append(f"{provider}: в обход (напрямую не пускает)")
    return ", ".join(parts) if parts else "напрямую, VPN — запасной путь"


def route_of(proxy: str | None) -> str:
    if not proxy:
        return ROUTE_NAMES[DIRECT]
    if proxy == config.VPN_PROXY_URL:
        return ROUTE_NAMES[VPN]
    if proxy == PC_WATCH.http_proxy:
        return ROUTE_NAMES[PC]
    return "прокси"
