"""Живучесть сети: пропал DNS, умер прокси, сменился маршрут — бот продолжает работать сам."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import threading
import time
import uuid
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import aiohttp
import pytest

import config
import netroute


@pytest.fixture
def dns(tmp_path, monkeypatch):
    """Свежий кеш DNS в tmp_path и никаких настоящих запросов в сеть."""
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    cache = netroute.DnsCache()
    monkeypatch.setattr(netroute, "DNS", cache)
    monkeypatch.setattr(netroute, "_listeners", [])
    monkeypatch.setattr(netroute, "_last_change", 0.0)
    asked = []

    def no_network(host, server, timeout=0):
        asked.append(("udp", host, server))
        raise OSError("сети нет")

    def no_doh(host, endpoint, proxy=None, timeout=0):
        asked.append(("doh", host, proxy))
        raise OSError("сети нет")

    monkeypatch.setattr(netroute, "udp_lookup", no_network)
    monkeypatch.setattr(netroute, "doh_lookup", no_doh)
    cache.asked = asked
    return cache


def _gaierror(code=socket.EAI_AGAIN):
    return socket.gaierror(code, "Temporary failure in name resolution")


class FakeSystem:
    """Системный резолвер Docker: работает или «Temporary failure in name resolution»."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = 0
        self.down = False
        self.error = _gaierror()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        self.calls += 1
        if self.down:
            raise self.error
        return [{"hostname": host, "host": address, "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": 0} for address in self.answers[host]]

    async def close(self):
        pass


def _resolver(system):
    resolver = netroute.FallbackResolver()
    resolver._system = system
    return resolver


# --- DNS ---------------------------------------------------------------------------------


def _dns_response(query_id, host, addresses, cname=None):
    """Ответ DNS: при cname — запись CNAME и сжатые имена (как отвечают настоящие серверы)."""
    question = netroute._encode_name(host) + struct.pack(">HH", 1, 1)
    answers = b""
    count = 0
    if cname:
        target = netroute._encode_name(cname)
        answers += b"\xc0\x0c" + struct.pack(">HHIH", 5, 1, 60, len(target)) + target
        count += 1
    for address in addresses:
        answers += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(address)
        count += 1
    return struct.pack(">HHHHHH", query_id, 0x8180, 1, count, 0, 0) + question + answers


def test_dns_packet_round_trip_without_libraries():
    query = netroute.build_query("gateway.discord.gg", 4242)
    assert query[:2] == struct.pack(">H", 4242) and b"\x07discord\x02gg\x00" in query
    reply = _dns_response(4242, "gateway.discord.gg", ["162.159.135.234", "162.159.136.234"], cname="x.cf.net")
    assert netroute.parse_answer(reply, 4242) == ["162.159.135.234", "162.159.136.234"]
    assert netroute.parse_answer(reply, 1) == []  # чужой ответ (подмена id) не принимаем
    failed = bytearray(reply)
    failed[3] |= 0x02  # SERVFAIL
    assert netroute.parse_answer(bytes(failed), 4242) == []


def test_fake_ip_and_private_addresses_are_never_cached(dns):
    dns.remember("discord.com", ["198.18.0.7", "10.0.0.5", "162.159.128.233"])
    assert dns.get("discord.com", 60) == ["162.159.128.233"]
    dns.remember("only-fake.example", ["198.18.1.1"])  # VPN в режиме TUN: адрес умрёт вместе с VPN
    assert dns.get("only-fake.example", 60) == []


def test_dns_outage_uses_cached_address_and_survives_restart(dns, tmp_path):
    system = FakeSystem({"discord.com": ["162.159.128.233"]})

    async def scenario():
        resolver = _resolver(system)
        first = await resolver.resolve("discord.com", 443, 0)
        assert first[0]["host"] == "162.159.128.233"
        system.down = True  # владелец включил VPN на компьютере: Docker DNS молчит
        second = await resolver.resolve("discord.com", 443, 0)
        assert [item["host"] for item in second] == ["162.159.128.233"] and second[0]["port"] == 443
        calls = system.calls
        await resolver.resolve("discord.com", 443, 0)
        assert system.calls == calls  # сбойный системный DNS не ждём на каждом запросе
        system.down = False

    asyncio.run(scenario())
    assert dns.system_failed_at is not None and dns.fallback_source == "кеш"
    dns.save(force=True)
    saved = json.loads((tmp_path / netroute.DNS_CACHE_FILE).read_text(encoding="utf-8"))
    assert saved["discord.com"]["addresses"] == ["162.159.128.233"]
    restarted = netroute.DnsCache()  # перезапуск процесса во время сбоя DNS: адрес всё равно есть
    assert restarted.get("discord.com", netroute.DNS_CACHE_FRESH) == ["162.159.128.233"]


def test_dns_outage_without_cache_asks_public_dns_then_doh_through_vpn(dns, monkeypatch):
    system = FakeSystem()
    system.down = True
    monkeypatch.setattr(netroute, "proxy_routes", lambda: [(netroute.VPN, "http://127.0.0.1:10809")])

    def doh(host, endpoint, proxy=None, timeout=0):
        dns.asked.append(("doh", host, proxy))
        if proxy is None:
            raise OSError("напрямую DoH тоже режут")
        return ["104.18.32.7"]

    monkeypatch.setattr(netroute, "doh_lookup", doh)

    async def scenario():
        return await _resolver(system).resolve("generativelanguage.googleapis.com", 443, 0)

    result = asyncio.run(scenario())
    assert [item["host"] for item in result] == ["104.18.32.7"]
    kinds = [kind for kind, *_ in dns.asked]
    assert kinds[:2] == ["udp", "udp"]  # сначала 1.1.1.1 и 8.8.8.8
    assert ("doh", "generativelanguage.googleapis.com", "http://127.0.0.1:10809") in dns.asked
    assert dns.get("generativelanguage.googleapis.com", 60) == ["104.18.32.7"]  # запомнили на следующий сбой


def test_nonexistent_name_is_an_answer_not_an_outage(dns):
    system = FakeSystem()
    system.down = True
    system.error = _gaierror(socket.EAI_NONAME)

    async def scenario():
        with pytest.raises(socket.gaierror):
            await _resolver(system).resolve("nope.example", 443, 0)

    asyncio.run(scenario())
    assert dns.system_failed_at is None and not dns.asked  # публичные DNS зря не дёргаем


def test_unresolvable_everywhere_raises_os_error_for_aiohttp(dns):
    system = FakeSystem()
    system.down = True

    async def scenario():
        with pytest.raises(OSError):
            await _resolver(system).resolve("ddragon.leagueoflegends.com", 443, 0)

    asyncio.run(scenario())


def test_database_gets_hostaddr_only_when_system_dns_is_down(dns, monkeypatch):
    host = "ep-cool-1234.eu-central-1.aws.neon.tech"
    monkeypatch.setattr(netroute, "resolve_system", lambda name, timeout=0: ["3.120.1.2"])
    assert netroute.libpq_hostaddr(host) is None  # DNS работает — libpq резолвит сам
    assert dns.get(host, 60) == ["3.120.1.2"]
    monkeypatch.setattr(netroute, "resolve_system", lambda name, timeout=0: None)
    assert netroute.libpq_hostaddr(host) == "3.120.1.2"
    assert netroute.libpq_hostaddr("127.0.0.1") is None and netroute.libpq_hostaddr("localhost") is None


# --- база: запасной DNS и запоминание маршрута -----------------------------------------------------


def _bare_state(dsn="postgresql://u:p@db.example.com/x?sslmode=require", tunnel=15432):
    import shared_state
    state = shared_state.SharedState.__new__(shared_state.SharedState)
    state._dsn = dsn
    state._tunnel_port = tunnel
    state.via_tunnel = False
    state.hostaddr_used = False
    state._stop = threading.Event()
    state.instance_id = "abc"
    state.app_suffix = ""
    return state


def test_database_falls_back_to_direct_with_fallback_dns_and_remembers_it(monkeypatch, caplog):
    import psycopg
    import shared_state
    monkeypatch.setattr(shared_state, "CONNECT_RETRY_DELAY", 0)
    monkeypatch.setattr(netroute, "DATABASE", netroute.RouteMemory("Общая база", prefer=(netroute.VPN, netroute.DIRECT)))
    monkeypatch.setattr(netroute, "libpq_hostaddr", lambda host: "3.120.1.2")
    attempts = []

    def connect_once(self, params):
        attempts.append(dict(params))
        if params.get("hostaddr") == "127.0.0.1":
            raise psycopg.OperationalError("туннель VPN бота не отвечает")
        return "connection"

    monkeypatch.setattr(shared_state.SharedState, "_connect_once", connect_once)
    state = _bare_state()
    assert state._connect() == "connection"
    assert attempts[0]["hostaddr"] == "127.0.0.1"
    assert attempts[1]["hostaddr"] == "3.120.1.2"  # DNS молчит — адрес от запасного резолвера
    assert not state.via_tunnel and state.hostaddr_used
    assert "подключился напрямую" in caplog.text
    # Следующее подключение начинается с рабочего пути, а не с мёртвого туннеля.
    assert "hostaddr" not in state._routes()[0] and netroute.DATABASE.current == netroute.DIRECT


def test_owner_label_keeps_reclaiming_its_own_session_with_strength_mark():
    state = _bare_state()
    assert state._label_suffix() == ""
    state.app_suffix = netroute.STRONG_MARK
    assert state._label_suffix() == " gemini"


# --- Discord: смена маршрута, переподключение, проверка шлюза ---------------------------------------


class FakeHTTP:
    def __init__(self, broken):
        self.broken = broken  # маршруты (по адресу прокси), где соединение не устанавливается
        self.proxy = None
        self.calls = []
        self.connector = None

    async def request(self, route, **kwargs):
        self.calls.append(self.proxy)
        if self.proxy in self.broken:
            key = aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None)
            raise aiohttp.ClientConnectorDNSError(key, OSError(socket.EAI_AGAIN, "Temporary failure in name resolution"))
        return {"ok": self.proxy}


def _discord(monkeypatch, routes, broken):
    monkeypatch.setattr(netroute, "available_routes", lambda: dict(routes))
    monkeypatch.setattr(netroute, "_listeners", [])
    discord_routes = netroute.DiscordRoutes()
    http = FakeHTTP(broken)
    bot = NS(http=http)
    return discord_routes, bot, http


def test_discord_request_switches_route_when_connection_fails(monkeypatch, caplog):
    vpn = "http://127.0.0.1:10809"
    routes, bot, http = _discord(monkeypatch, {netroute.DIRECT: None, netroute.VPN: vpn}, broken={None})

    async def scenario():
        routes.attach(bot)
        assert await bot.http.request(NS(method="POST", path="/channels/1/messages")) == {"ok": vpn}
        assert await bot.http.request(NS(method="GET", path="/users/@me")) == {"ok": vpn}

    asyncio.run(scenario())
    assert http.calls == [None, vpn, vpn]  # повтор по VPN, дальше — сразу по рабочему маршруту
    assert routes.memory.current == netroute.VPN and http.proxy == vpn
    assert "переключаюсь на «VPN бота»" in caplog.text


def test_discord_raises_when_every_route_is_dead(monkeypatch):
    pc = "http://host.docker.internal:10809"
    routes, bot, http = _discord(monkeypatch, {netroute.DIRECT: None, netroute.PC: pc}, broken={None, pc})

    async def scenario():
        routes.attach(bot)
        with pytest.raises(aiohttp.ClientConnectorError):
            await bot.http.request(NS(method="GET", path="/gateway"))

    asyncio.run(scenario())
    assert http.calls == [None, pc]  # каждый маршрут — по разу, без бесконечного круга


def test_gateway_backoff_is_capped_and_rotates_route(monkeypatch):
    import discord.client
    netroute.install_capped_backoff()
    vpn = "http://127.0.0.1:10809"
    routes, bot, http = _discord(monkeypatch, {netroute.DIRECT: None, netroute.VPN: vpn}, broken=set())
    monkeypatch.setattr(netroute, "DISCORD", routes)

    async def scenario():
        routes.attach(bot)
        backoff = discord.client.ExponentialBackoff()
        first = [backoff.delay() for _ in range(2)]
        assert http.proxy == vpn  # два неудачных переподключения подряд — шлюз пробует другой маршрут
        return first + [backoff.delay() for _ in range(10)]

    delays = asyncio.run(scenario())
    assert max(delays) <= netroute.GATEWAY_MAX_DELAY  # у discord.py было бы до 1024 с


class FakeWS:
    def __init__(self, answers):
        self.answers = answers
        self._keep_alive = NS(_last_ack=0.0, get_payload=lambda: {"op": 1, "d": 5})
        self.closed_with = None

    async def send_heartbeat(self, payload):
        if self.answers:
            self._keep_alive._last_ack = time.perf_counter()

    async def close(self, code=4000):
        self.closed_with = code


@pytest.mark.parametrize("alive", [True, False])
def test_network_change_probes_gateway_and_resumes_dead_connection(monkeypatch, alive):
    monkeypatch.setattr(netroute, "GATEWAY_PROBE_WAIT", 0.3)
    routes = netroute.DiscordRoutes()
    ws = FakeWS(answers=alive)
    routes.bot = NS(ws=ws, is_closed=lambda: False)
    result = asyncio.run(routes.probe_gateway("VPN компьютера включён"))
    assert result is alive
    # Мёртвое соединение закрываем кодом 4000: discord.py переподключится с RESUME, события не потеряются.
    assert ws.closed_with == (None if alive else 4000)


def test_network_change_listeners_run_once_per_burst(monkeypatch):
    monkeypatch.setattr(netroute, "_listeners", [])
    monkeypatch.setattr(netroute, "_last_change", 0.0)
    seen = []

    async def listener(reason):
        seen.append(reason)

    async def scenario():
        netroute.bind_loop(asyncio.get_running_loop())
        netroute.on_network_change(listener)
        netroute.network_changed("пропал DNS")
        netroute.network_changed("VPN компьютера включён")  # та же смена сети — второй раз не дёргаем
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert seen == ["пропал DNS"]


# --- VPN компьютера, включённый после запуска ---------------------------------------------------


def test_pc_vpn_found_after_start_becomes_a_route_for_llm(monkeypatch):
    import llm
    import vpn
    watch = netroute.PcProxyWatch()
    monkeypatch.setattr(netroute, "PC_WATCH", watch)
    monkeypatch.setattr(netroute, "_listeners", [])
    monkeypatch.setattr(netroute, "_last_change", 0.0)
    monkeypatch.setattr(config, "PC_PROXY", "auto")
    opened = set()

    async def port_open(host, port, timeout=1.5):
        return port in opened

    monkeypatch.setattr(vpn, "_port_open", port_open)
    changes = []

    async def listener(reason):
        changes.append(reason)

    async def scenario():
        netroute.bind_loop(asyncio.get_running_loop())
        netroute.on_network_change(listener)
        assert await watch.scan()  # первый осмотр: VPN на компьютере выключен
        assert watch.http_proxy is None
        opened.update({10808, 10809})  # владелец включил v2rayN
        assert await watch.scan()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert watch.http_proxy == "http://host.docker.internal:10809"
    assert changes == ["VPN компьютера включён"]
    # VPN бота не работает (Xray упал) — нейросети идут через VPN компьютера, а не напрямую из России.
    monkeypatch.setattr(config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    monkeypatch.setattr(type(vpn.VPN_CLIENT), "healthy", property(lambda self: False))
    provider = llm.Provider("gemini", "https://provider.invalid", "key", "flash", proxy=config.VPN_PROXY_URL)
    assert llm.proxy_for(provider) == "http://host.docker.internal:10809"


def test_ddragon_fetch_skips_dead_proxy_and_remembers_working_route(monkeypatch):
    pc = "http://host.docker.internal:10809"
    monkeypatch.setattr(netroute, "available_routes", lambda: {netroute.DIRECT: None, netroute.PC: pc})
    memory = netroute.RouteMemory("Data Dragon")
    used = []

    class Session:
        def get(self, url, proxy=None, **kwargs):
            used.append(proxy)

            class Response:
                async def __aenter__(self):
                    if proxy is None:
                        raise aiohttp.ServerDisconnectedError()
                    return self

                async def __aexit__(self, *exc):
                    pass

                def raise_for_status(self):
                    pass

                async def json(self):
                    return ["15.24.1"]

            return Response()

    assert asyncio.run(netroute.fetch(Session(), "https://ddragon/versions.json", memory)) == ["15.24.1"]
    assert asyncio.run(netroute.fetch(Session(), "https://ddragon/versions.json", memory)) == ["15.24.1"]
    assert used == [None, pc, pc] and memory.describe() == "VPN компьютера"


# --- страховка нажатий кнопок -------------------------------------------------------------------


def _interaction(monkeypatch):
    import discord
    from discord.interactions import InteractionResponse
    netroute.install_auto_defer()
    acks = []

    async def fake_defer(response, *args, **kwargs):
        acks.append("defer")
        await asyncio.sleep(0.05)
        response._response_type = discord.InteractionResponseType.deferred_message_update

    async def fake_edit(response, **kwargs):
        acks.append(("edit", kwargs.get("content")))
        response._response_type = discord.InteractionResponseType.message_update

    monkeypatch.setitem(netroute._ORIGINAL, "defer", fake_defer)
    monkeypatch.setitem(netroute._ORIGINAL, "edit", fake_edit)
    interaction = NS(id=discord.utils.time_snowflake(discord.utils.utcnow()),
                     edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))
    response = InteractionResponse.__new__(InteractionResponse)
    response._parent = interaction
    response._response_type = None
    interaction.response = response
    return interaction, acks


def test_slow_button_is_acknowledged_before_discord_gives_up(monkeypatch):
    from discord.ui.view import BaseView
    monkeypatch.setattr(netroute, "AUTO_DEFER_AT", 0.1)
    monkeypatch.setattr(netroute, "AUTO_DEFER_MIN", 0.05)
    interaction, acks = _interaction(monkeypatch)

    async def slow_handler(view, item, interaction):
        await asyncio.sleep(0.4)  # сохранение в общую базу через VPN после смены сети
        await interaction.response.edit_message(content="Состав обновлён", delete_after=5)
        await interaction.response.send_message("Ты в очереди", ephemeral=True)

    monkeypatch.setitem(netroute._ORIGINAL, "task", slow_handler)
    asyncio.run(BaseView._scheduled_task(None, None, interaction))
    assert acks == ["defer"]
    interaction.edit_original_response.assert_awaited_once_with(content="Состав обновлён")
    interaction.followup.send.assert_awaited_once_with(content="Ты в очереди", ephemeral=True)


def test_fast_button_answers_normally_without_extra_defer(monkeypatch):
    from discord.ui.view import BaseView
    monkeypatch.setattr(netroute, "AUTO_DEFER_AT", 0.2)
    interaction, acks = _interaction(monkeypatch)

    async def fast_handler(view, item, interaction):
        await interaction.response.edit_message(content="Готово")
        await asyncio.sleep(0.4)  # дальше долгая работа уже после ответа

    monkeypatch.setitem(netroute._ORIGINAL, "task", fast_handler)
    asyncio.run(BaseView._scheduled_task(None, None, interaction))
    assert acks == [("edit", "Готово")]
    interaction.edit_original_response.assert_not_awaited()


# --- сильный экземпляр главнее ----------------------------------------------------------------------


class FakeBackend:
    """Подключение к общей базе: сценарий ответов по попыткам."""

    script: list = []
    calls: list = []

    def __init__(self, *args, **kwargs):
        self.answers = FakeBackend.script.pop(0)
        self.via_tunnel = False
        FakeBackend.calls.append(("connect", kwargs.get("app_suffix")))

    async def arun(self, method, *args):
        FakeBackend.calls.append((method, args))
        return self.answers[method]

    async def aclose(self):
        FakeBackend.calls.append(("close", ()))


class FakeError(Exception):
    pass


async def _direct_call(action, **kwargs):
    return action()


def _bot(monkeypatch, tmp_path, strong):
    import bot as bot_module
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "PREFER_STRONG_INSTANCE", True)
    monkeypatch.setattr(bot_module, "SHARED_RETRY_SECONDS", 0)
    monkeypatch.setattr(bot_module, "WEAK_GRACE_SECONDS", 0)
    why = "Gemini через VPN бота" if strong else "Gemini недоступен"
    monkeypatch.setattr(netroute, "gemini_strength", AsyncMock(return_value=(strong, why)))
    FakeBackend.calls = []
    return bot_module.ScrimBot()


def test_weak_standby_lets_strong_instance_take_freed_database(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    FakeBackend.script = [
        {"acquire": False, "lock_holder": "oleg:aaa gemini, подключён 5 с назад", "take_over_idle": False},
        {"holder": None},  # база освободилась: слабый не хватает её сразу
        {"acquire": True},
    ]
    bot = _bot(monkeypatch, tmp_path, strong=False)
    backend = asyncio.run(bot.acquire_shared(FakeBackend, FakeError, _direct_call))
    methods = [name for name, _ in FakeBackend.calls]
    assert backend is not None and "take_over_idle" not in methods  # слабый ни у кого базу не отбирает
    assert methods.index("holder") < len(methods) - 1 and methods[-1] == "acquire"
    assert "жду ещё" in caplog.text and "(с Gemini)" in caplog.text


def test_weak_standby_takes_database_at_once_after_weak_owner(monkeypatch, tmp_path):
    FakeBackend.script = [
        {"acquire": False, "lock_holder": "oleg:aaa, подключён 5 с назад"},  # владелец тоже без Gemini
        {"acquire": True},
    ]
    bot = _bot(monkeypatch, tmp_path, strong=False)
    assert asyncio.run(bot.acquire_shared(FakeBackend, FakeError, _direct_call)) is not None
    assert "holder" not in [name for name, _ in FakeBackend.calls]  # уступать некому — без лишнего ожидания


def test_strong_standby_takes_database_from_idle_weak_owner(monkeypatch, tmp_path, caplog):
    FakeBackend.script = [{"acquire": False, "take_over_idle": True}]
    bot = _bot(monkeypatch, tmp_path, strong=True)
    backend = asyncio.run(bot.acquire_shared(FakeBackend, FakeError, _direct_call))
    assert backend is not None
    assert ("take_over_idle", ("oleg:%", netroute.STRONG_MARK, 90)) in FakeBackend.calls
    assert ("connect", None) in FakeBackend.calls  # метка силы в имени подключения — по текущему состоянию
    assert "забрал право записи у экземпляра без Gemini" in caplog.text
    assert bot.shared_role.startswith("владеет записью")


@pytest.mark.parametrize("seen_other, strong, pings", [(True, True, True), (False, True, False), (True, False, False)])
def test_strong_owner_keeps_session_only_when_second_instance_exists(monkeypatch, tmp_path, seen_other, strong, pings):
    import bot as bot_module
    bot = _bot(monkeypatch, tmp_path, strong=strong)
    monkeypatch.setattr(bot_module, "KEEPALIVE_SECONDS", 0.01)
    monkeypatch.setattr(netroute, "strength_cached", lambda: (strong, "x"))
    bot.saw_other_instance = time.monotonic() if seen_other else None
    backend = NS(failed=False, arun=AsyncMock())

    async def scenario():
        task = asyncio.create_task(bot.keep_strong_ownership(backend))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(scenario())
    assert backend.arun.await_count > 0 if pings else backend.arun.await_count == 0


def test_holder_strength_is_read_from_connection_label():
    import bot as bot_module
    assert bot_module.holder_is_strong("oleg:abc gemini, подключён 10 с назад, состояние idle")
    assert not bot_module.holder_is_strong("oleg:abc, подключён 10 с назад, состояние idle")
    assert not bot_module.holder_is_strong("никто (замок только что освободился)")


def test_status_lists_routes_for_every_operation(monkeypatch):
    monkeypatch.setattr(netroute, "DNS", netroute.DnsCache())
    client = NS(providers=[NS(name="gemini"), NS(name="groq")],
                _working_proxy={"gemini": ("http://127.0.0.1:10809", "fp", time.monotonic() + 60)},
                _direct_region_until={})
    monkeypatch.setattr(config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    bot = NS(shared_state=NS(via_tunnel=True, hostaddr_used=False))
    text = "\n".join(netroute.status_lines(bot, client))
    for part in ("Discord —", "База — VPN бота", "gemini: VPN бота", "Data Dragon —", "DNS — системный",
                 "VPN компьютера —"):
        assert part in text


# --- общая база: передача сильному (нужен TEST_POSTGRES_DSN) --------------------------------------------


@pytest.fixture
def pg(tmp_path):
    dsn = os.environ.get("TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set TEST_POSTGRES_DSN to a disposable PostgreSQL database")
    import datasync
    import psycopg
    import shared_state
    namespace = "strong-" + uuid.uuid4().hex
    nodes = []

    def connect(name, **kwargs):
        backend = shared_state.SharedState(dsn, namespace, tmp_path / name, datasync.SYNC_FILES, **kwargs)
        nodes.append(backend)
        return backend

    setup = connect("setup")
    setup.ensure_schema()
    assert setup.acquire()
    setup.initialize({"stats.json": {}})
    setup.close()
    yield connect
    for node in nodes:
        node.close()
    with psycopg.connect(dsn, autocommit=True) as cleanup:
        cleanup.execute("DELETE FROM oleg_state WHERE namespace=%s", (namespace,))


def test_strong_instance_takes_over_only_idle_weak_owner(pg):
    import shared_state
    weak = pg("weak", instance_id="weak00000000", app_suffix="")
    assert weak.acquire()
    weak.require_initialized()
    strong = pg("strong", instance_id="strong000000", app_suffix=netroute.STRONG_MARK)
    assert not strong.acquire()
    assert strong.holder()["name"] == "oleg:weak00000000"
    assert not strong.take_over_idle("oleg:%", netroute.STRONG_MARK, 3600)  # слабый только что работал
    time.sleep(1.2)
    assert strong.take_over_idle("oleg:%", netroute.STRONG_MARK, 1)
    assert strong.owned
    # Слабый узнаёт об этом на первой же записи и ничего не пишет: владелец по-прежнему один.
    with pytest.raises(shared_state.SharedStateError):
        weak.save({"stats.json": {"late": {}}})
    other = pg("other", instance_id="other0000000", app_suffix="")
    assert not other.acquire()
    time.sleep(1.2)
    assert not other.take_over_idle("oleg:%", netroute.STRONG_MARK, 1)  # у сильного владельца не забирают
