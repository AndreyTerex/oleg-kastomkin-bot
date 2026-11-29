from llm import Provider, order_providers


def provider(name, model):
    return Provider(name=name, url="u", api_key="k", model=model)


def test_order_providers_follows_llm_order_and_keeps_model_order():
    chain = [
        provider("tokenharbor", "deepseek"),
        provider("groq", "gpt-oss-120b"),
        provider("openrouter", "nemotron"),
        provider("groq", "qwen"),
        provider("other", "x"),
    ]
    ordered = order_providers(chain, ["groq", "tokenharbor", "openrouter"])
    assert [p.model for p in ordered] == ["gpt-oss-120b", "qwen", "deepseek", "nemotron", "x"]


def test_default_chain_starts_with_gemini_then_groq():
    import config

    assert config.LLM_ORDER[:4] == ["agentrouter", "gemini", "puter", "openrouter"]
    assert config.LLM_ORDER[-2:] == ["groq", "huggingface"]
    assert config.GEMINI_MODELS[0].startswith("gemini-") and "flash" in config.GEMINI_MODELS[0]
    assert config.GROQ_MODELS[0] == "openai/gpt-oss-120b"
    assert not hasattr(config, "MISTRAL_API_KEY")


def test_region_block_detection():
    from llm import is_region_block

    google = "[{'error': {'code': 400, 'message': 'User location is not supported for the API use.', 'status': 'FAILED_PRECONDITION'}}]"
    assert is_region_block(400, google)
    assert not is_region_block(400, "Invalid argument")
    assert not is_region_block(429, google)


def test_rate_limit_wait_reads_google_retry_delay():
    from llm import _rate_limit_wait

    details = "[{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '48s'}]"
    assert _rate_limit_wait("You exceeded your current quota " + details, {}, daily=True) == 48.0


def test_all_providers_go_through_vpn_by_default(monkeypatch):
    import config
    import llm

    assert config.LLM_PROXY_FOR == ["all"]
    monkeypatch.setattr(config, "LLM_PROXY", "http://127.0.0.1:10809")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(config, "GROQ_API_KEY", "q")
    chain = llm.build_providers()
    assert {p.name for p in chain} >= {"gemini", "groq"}
    assert all(p.proxy == "http://127.0.0.1:10809" for p in chain)


def test_builtin_vpn_proxy_is_skipped_when_xray_is_not_running(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    item = Provider(name="groq", url="u", api_key="k", model="m", proxy="http://127.0.0.1:10809")
    assert llm.proxy_for(item) is None  # Xray не запущен — напрямую, а не в закрытый порт
    own = Provider(name="groq", url="u", api_key="k", model="m", proxy="http://user:pw@proxy.example:3128")
    assert llm.proxy_for(own) == own.proxy


class _FakeResponse:
    def __init__(self, status, payload):
        self.status, self._payload, self.headers = status, payload, {}

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    closed = False

    def __init__(self, script):
        self.script, self.calls = list(script), []

    def post(self, url, **kwargs):
        self.calls.append(kwargs["json"]["model"])
        status, payload = self.script.pop(0)
        return _FakeResponse(status, payload)


def _ok(text):
    return 200, {"choices": [{"message": {"content": text}}]}


class _RouteSession:
    closed = False

    def __init__(self):
        self.calls = []
        self.fail = set()
        self.responses = {}

    def post(self, url, *, proxy, **kwargs):
        self.calls.append((url, proxy))
        if (url, proxy) in self.fail:
            raise TimeoutError()
        return _FakeResponse(*self.responses.get((url, proxy), _ok("ответ")))


def test_reuses_confirmed_route_only_for_that_provider_and_recovers_direct(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import config
    import llm

    proxy = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", proxy)
    monkeypatch.setattr(llm, "VPN_CLIENT", SimpleNamespace(
        current=SimpleNamespace(fingerprint="first", api_reachable=True), healthy=True, started=False))
    client = llm.LLMClient([Provider(name, name, "fake", "model", proxy=proxy) for name in ("a", "b")])
    session = client._session = _RouteSession()

    async def ask(name):
        assert (await client.complete("s", "u", only={name})).text == "ответ"

    async def run():
        session.fail.add(("a", None))
        await ask("a")
        await ask("b")
        await ask("a")
        session.fail = {("a", proxy)}
        await ask("a")
        await ask("a")

    asyncio.run(run())
    assert session.calls == [
        ("a", None), ("a", proxy), ("b", None), ("a", proxy), ("a", proxy), ("a", None), ("a", None),
    ]


def test_confirmed_route_expires_and_is_scoped_to_the_live_vpn_server(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock

    import config
    import llm

    proxy = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", proxy)
    clock = Mock(wraps=llm.time)
    monkeypatch.setattr(llm, "time", clock)

    async def run(change):
        vpn = SimpleNamespace(current=SimpleNamespace(fingerprint="first", api_reachable=True),
                              healthy=True, started=False)
        monkeypatch.setattr(llm, "VPN_CLIENT", vpn)
        client = llm.LLMClient([Provider("a", "a", "fake", "model", proxy=proxy)])
        session = client._session = _RouteSession()
        session.fail.add(("a", None))
        clock.monotonic.return_value = 1000
        await client.complete("s", "u")
        session.fail.clear()
        await client.complete("s", "u")
        assert session.calls == [("a", None), ("a", proxy), ("a", proxy)]
        if change == "expiry":
            clock.monotonic.return_value += 300
        elif change == "server":
            vpn.current = SimpleNamespace(fingerprint="replacement", api_reachable=True)
        else:
            vpn.current, vpn.healthy = None, False
        await client.complete("s", "u")
        assert session.calls[-1] == ("a", None)

    for change in ("expiry", "server", "offline"):
        asyncio.run(run(change))


def test_preferred_proxy_overload_retries_direct_once_within_reply_budget(monkeypatch):
    import asyncio
    import pytest
    import config
    import llm

    proxy = "http://proxy.invalid:8123"
    monkeypatch.setattr(config, "LLM_REPLY_TIMEOUT", 0.2)
    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 3)

    async def run(status):
        client = llm.LLMClient([Provider("a", "a", "fake", "model", proxy=proxy)])
        session = client._session = _RouteSession()
        session.fail.add(("a", None))
        await client.complete("s", "u")
        session.calls.clear()
        session.fail.clear()
        session.responses["a", proxy] = (status, {"error": {"message": "busy"}})
        if status in (500, 503):
            assert (await client.complete("s", "u")).text == "ответ"
            assert session.calls == [("a", proxy), ("a", None)]
            assert (await client.complete("s", "u")).text == "ответ"
            assert session.calls[-1] == ("a", None)
        else:
            with pytest.raises(llm.LLMUnavailable):
                await client.complete("s", "u")
            assert session.calls == [("a", proxy)]
            assert client.all_blocked()

    for status in (503, 500, 401, 402, 429):
        asyncio.run(run(status))


def test_overloaded_gemini_is_asked_again_before_falling_back(monkeypatch):
    import asyncio

    import config
    import llm

    async def no_sleep(delay):
        return None

    monkeypatch.setattr(llm.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 3)
    client = llm.LLMClient([provider("gemini", "flash"), provider("groq", "oss")])
    busy = (503, {"error": {"message": "high demand"}})
    client._session = _FakeSession([busy, busy, _ok("ответ gemini")])
    reply = asyncio.run(client.complete("s", "u"))
    assert reply.text == "ответ gemini" and client._session.calls == ["flash", "flash", "flash"]

    client = llm.LLMClient([provider("gemini", "flash"), provider("groq", "oss")])
    client._session = _FakeSession([busy, busy, busy, busy, _ok("ответ groq")])
    reply = asyncio.run(client.complete("s", "u"))
    assert client._session.calls == ["flash"] * 4 + ["oss"] and reply.text == "ответ groq"


def test_scarce_gemini_models_are_not_retried_and_hand_over_to_the_next(monkeypatch):
    import asyncio

    import config
    import llm

    async def no_sleep(delay):
        return None

    monkeypatch.setattr(llm.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 3)
    busy = (503, {"error": {"message": "high demand"}})
    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.6-flash", scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.5-flash-lite"),
    ]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([busy, busy, busy, _ok("ответ lite")])
    reply = asyncio.run(client.complete("s", "u"))
    # 20 запросов в день — не тратим их на повторы; у Lite лимит большой — его переспрашиваем.
    assert client._session.calls == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]
    assert reply.text == "ответ lite"


def test_economy_replies_skip_scarce_models():
    import asyncio

    import llm

    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.5-flash-lite"),
    ]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([_ok("экономно")])
    reply = asyncio.run(client.complete("s", "u", economy=True))
    assert client._session.calls == ["gemini-3.5-flash-lite"] and reply.text == "экономно"


def test_scarce_detection_and_default_gemini_chain():
    import config
    import llm

    assert llm.is_scarce_gemini("gemini-3.8-flash") and llm.is_scarce_gemini("gemini-3.5-flash")
    assert not llm.is_scarce_gemini("gemini-3.5-flash-lite")
    assert config.GEMINI_MODELS[-1] == "gemini-3.5-flash-lite" and len(config.GEMINI_MODELS) == 5


def test_gemini_daily_quota_waits_until_pacific_midnight(monkeypatch):
    import asyncio

    import llm

    monkeypatch.setattr(llm, "seconds_until_google_reset", lambda now=None: 5 * 3600)
    quota = (429, [{"error": {"code": 429, "message": "Quota exceeded for metric: "
                               "generativelanguage.googleapis.com/generate_content_free_tier_requests, "
                               "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                    "details": [{"retryDelay": "31s"}]}}])
    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", scarce=True),
        Provider(name="groq", url="u", api_key="k", model="oss"),
    ]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([quota, _ok("groq")])
    assert asyncio.run(client.complete("s", "u")).text == "groq"
    left = client._blocked_until["gemini:gemini-3.8-flash"] - llm.time.time()
    assert 4.9 * 3600 < left <= 5 * 3600 and client._blocked_daily["gemini:gemini-3.8-flash"]


def test_seconds_until_google_reset_is_within_a_day():
    import llm

    assert 60 <= llm.seconds_until_google_reset() <= 25 * 3600


def test_broken_vpn_sends_next_models_direct(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import aiohttp

    import config
    import llm

    vpn_url = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", vpn_url)

    class FakeVpn:
        healthy = True
        broken = False
        current = SimpleNamespace(fingerprint="initial", api_reachable=True)
        reports = []

        def report_failure(self, **kwargs):
            self.reports.append(kwargs)
            if kwargs.get("connection"):
                self.healthy = False
                self.broken = True

        async def wait_healthy(self, timeout):
            return False  # VPN так и не починился

    fake = FakeVpn()
    monkeypatch.setattr(llm, "VPN_CLIENT", fake)

    class Session:
        closed = False
        proxies = []

        def post(self, url, **kwargs):
            self.proxies.append(kwargs["proxy"])
            proxy = kwargs["proxy"]
            model = kwargs["json"]["model"]

            class Pending:
                async def __aenter__(self_inner):
                    if proxy:
                        raise aiohttp.ClientConnectionError("SSL handshake is taking longer than 8 seconds")
                    if model.startswith("gemini"):
                        return _FakeResponse(400, {"error": {"message": "User location is not supported"}})
                    return _FakeResponse(*_ok("ответ напрямую"))

                async def __aexit__(self_inner, *exc):
                    return False

            return Pending()

    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", proxy=vpn_url, scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.5-flash-lite", proxy=vpn_url),
        Provider(name="groq", url="u", api_key="k", model="oss", proxy=vpn_url),
    ]
    client = llm.LLMClient(chain)
    client._session = Session()
    reply = asyncio.run(client.complete("s", "u"))
    assert reply.text == "ответ напрямую" and reply.model == "groq:oss"
    # Вторую Gemini напрямую не спрашиваем (из России не пустят), Groq — уже без прокси, без таймаутов.
    assert client._session.proxies == [None, vpn_url, None]
    assert "gemini:gemini-3.5-flash-lite" not in client._blocked_until  # и не отключаем её надолго
    assert fake.reports == [{"connection": True}]


def test_slow_generation_does_not_mark_the_vpn_broken(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import config
    import llm

    vpn_url = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", vpn_url)

    class FakeVpn:
        healthy, broken, reports = True, False, []
        current = SimpleNamespace(fingerprint="initial", api_reachable=True)

        def report_failure(self, **kwargs):
            self.reports.append(kwargs)
            self.healthy, self.broken = False, True

        async def wait_healthy(self, timeout):
            return False

    fake = FakeVpn()
    monkeypatch.setattr(llm, "VPN_CLIENT", fake)

    class Session:
        closed = False
        proxies = []

        def post(self, url, **kwargs):
            self.proxies.append(kwargs["proxy"])
            proxy = kwargs["proxy"]
            model = kwargs["json"]["model"]

            class Pending:
                async def __aenter__(self_inner):
                    if proxy:
                        raise TimeoutError()
                    if model.startswith("gemini"):
                        return _FakeResponse(400, {"error": {"message": "User location is not supported"}})
                    return _FakeResponse(*_ok("zai напрямую"))

                async def __aexit__(self_inner, *exc):
                    return False

            return Pending()

    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", proxy=vpn_url, scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.7-flash", proxy=vpn_url, scarce=True),
        Provider(name="zai", url="u", api_key="k", model="glm-4.7-flash", proxy=vpn_url),
    ]
    client = llm.LLMClient(chain)
    client._session = Session()
    reply = asyncio.run(client.complete("s", "u"))
    # Одна Gemini протупила через VPN — вторую не ждём, Z.ai отвечает напрямую.
    assert reply.model == "zai:glm-4.7-flash" and client._session.proxies == [None, vpn_url, None]
    assert not fake.reports


def test_puter_joins_the_chain_only_with_a_token(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "PUTER_AUTH_TOKEN", "")
    assert not [p for p in llm.build_providers() if p.name == "puter"]
    monkeypatch.setattr(config, "PUTER_AUTH_TOKEN", "t")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(config, "GROQ_API_KEY", "q")
    names = [p.label for p in llm.build_providers()]
    puter = [n for n in names if n.startswith("puter:")]
    assert puter[0] == "puter:x-ai/grok-4.1-fast"
    assert names.index(puter[0]) > max(i for i, n in enumerate(names) if n.startswith("gemini:"))
    assert names.index(puter[-1]) < min(i for i, n in enumerate(names) if n.startswith("groq:"))


def test_out_of_credits_pauses_the_whole_provider(monkeypatch):
    import asyncio

    import llm

    assert llm.is_out_of_credits('{"error": "Insufficient funds: please upgrade to continue"}')
    assert not llm.is_out_of_credits('{"error": "model overloaded"}')
    chain = [
        Provider(name="puter", url="u", api_key="t", model="x-ai/grok-4.1-fast"),
        Provider(name="puter", url="u", api_key="t", model="x-ai/grok-4.6"),
        Provider(name="groq", url="u", api_key="k", model="oss"),
    ]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(402, {"error": {"message": "Insufficient funds"}}), _ok("groq")])
    assert asyncio.run(client.complete("s", "u")).text == "groq"
    assert client._session.calls == ["x-ai/grok-4.1-fast", "oss"]  # второй Grok уже не дёргаем



def test_zai_comes_before_groq(monkeypatch):
    import config
    import llm

    for key in ("GEMINI_API_KEY", "ZAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setattr(config, key, "k")
    names = [p.label for p in llm.build_providers()]
    assert names.index("zai:glm-4.7-flash") < min(i for i, n in enumerate(names) if n.startswith("groq:"))



def test_important_reply_waits_for_vpn_and_still_gets_a_strong_model(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import aiohttp

    import config
    import llm

    vpn_url = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", vpn_url)

    class FakeVpn:
        healthy, broken, waits = True, False, []
        current = SimpleNamespace(fingerprint="initial", api_reachable=True)
        started = True

        def report_failure(self, **kwargs):
            self.healthy, self.broken = False, True

        async def wait_healthy(self, timeout):
            self.waits.append(timeout)
            self.healthy, self.broken = True, False  # VPN сменил сервер
            self.current = SimpleNamespace(fingerprint="replacement", api_reachable=True)
            return True

    fake = FakeVpn()
    monkeypatch.setattr(llm, "VPN_CLIENT", fake)
    calls = []

    class Session:
        closed = False

        def post(self, url, **kwargs):
            model = kwargs["json"]["model"]
            calls.append(model)

            class Pending:
                async def __aenter__(self_inner):
                    if kwargs["proxy"] is None:
                        return _FakeResponse(400, {"error": {"message": "User location is not supported"}})
                    if fake.current.fingerprint == "initial":
                        raise aiohttp.ClientConnectionError("server disconnected")
                    return _FakeResponse(*_ok(f"ответ {model}"))

                async def __aexit__(self_inner, *exc):
                    return False

            return Pending()

    chain = [
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", proxy=vpn_url, scarce=True),
        Provider(name="gemini", url="u", api_key="k", model="gemini-3.7-flash", proxy=vpn_url, scarce=True),
    ]
    client = llm.LLMClient(chain)
    client._session = Session()
    reply = asyncio.run(client.complete("s", "u"))
    assert reply.model == "gemini:gemini-3.8-flash"
    assert fake.waits == [min(config.LLM_VPN_WAIT, 3)]


def test_total_deadline_cancels_stalled_provider(monkeypatch):
    import asyncio
    import pytest
    import config
    from llm import LLMClient, LLMUnavailable

    monkeypatch.setattr(config, "LLM_REPLY_TIMEOUT", 0.02)
    client = LLMClient([])
    cancelled = []
    async def stalled(*args, **kwargs):
        try:
            await asyncio.sleep(1)
        finally:
            cancelled.append(True)
    monkeypatch.setattr(client, "_complete", stalled)
    async def run():
        with pytest.raises(LLMUnavailable, match="время ожидания"):
            await client.complete("s", "u")
    asyncio.run(run())
    assert cancelled == [True]


def test_slow_provider_leaves_time_for_fallback(monkeypatch):
    import asyncio
    import config
    from llm import LLMClient, Reply

    monkeypatch.setattr(config, "LLM_PROVIDER_TIMEOUT", 0.01)
    monkeypatch.setattr(config, "LLM_REPLY_TIMEOUT", 1)
    client = LLMClient([provider("slow", "a"), provider("fast", "b")])
    async def ask(p, *args):
        if p.name == "slow":
            await asyncio.sleep(1)
        return Reply("готово", p.model, 1)
    monkeypatch.setattr(client, "_ask_with_retries", ask)
    async def run():
        try:
            reply = await client.complete("s", "u")
            assert reply.model == "b"
            assert "slow:a" not in client._blocked_until  # следующий запрос может застать сеть живой
        finally:
            await client.close()
    asyncio.run(run())


def test_agentrouter_joins_the_chain_first_only_with_a_key(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(config, "AGENTROUTER_API_KEY", "")
    assert not [p for p in llm.build_providers() if p.name == "agentrouter"]
    monkeypatch.setattr(config, "AGENTROUTER_API_KEY", "a")
    chain = llm.build_providers()
    assert chain[0].name == "agentrouter" and chain[0].url == llm.AGENTROUTER_URL
    assert [p.model for p in chain if p.name == "agentrouter"] == config.AGENTROUTER_MODELS


def test_rejected_key_pauses_the_whole_provider_for_hours(monkeypatch):
    import asyncio
    import time

    import llm

    chain = [
        Provider(name="agentrouter", url="u", api_key="a", model="claude"),
        Provider(name="agentrouter", url="u", api_key="a", model="glm"),
        Provider(name="groq", url="u", api_key="k", model="oss"),
    ]
    client = llm.LLMClient(chain)
    denied = (401, {"error": {"message": "unauthorized client detected"}, "type": "unauthorized_client_error"})
    client._session = _FakeSession([denied, _ok("groq")])
    assert asyncio.run(client.complete("s", "u")).text == "groq"
    assert client._session.calls == ["claude", "oss"]  # второй моделью AgentRouter не дёргаем
    assert client._blocked_until["agentrouter:glm"] > time.time() + 3600

    # Следующая реплика сразу идёт к рабочему провайдеру.
    client._session = _FakeSession([_ok("снова groq")])
    assert asyncio.run(client.complete("s", "u")).text == "снова groq"
    assert client._session.calls == ["oss"]


def test_budget_pool_waits_for_next_batch_but_other_models_still_answer(monkeypatch):
    import asyncio
    import time

    import llm

    chain = [
        Provider(name="agentrouter", url="u", api_key="a", model="claude"),
        Provider(name="agentrouter", url="u", api_key="a", model="glm"),
    ]
    client = llm.LLMClient(chain)
    pool = (402, {"error": {"message": "Budget pool quota has been exhausted, please try again later"}})
    client._session = _FakeSession([pool, _ok("glm")])
    assert asyncio.run(client.complete("s", "u")).text == "glm"
    wait = client._blocked_until["agentrouter:claude"] - time.time()
    assert 0 < wait <= 12 * 3600 + 300
    assert "agentrouter:glm" not in client._blocked_until


def test_seconds_until_agentrouter_batch():
    from datetime import datetime, timezone

    from llm import seconds_until_agentrouter_batch

    noon = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc).timestamp()
    assert seconds_until_agentrouter_batch(noon) == 11 * 3600 + 120  # до 23:02 UTC
    late = datetime(2026, 11, 18, 23, 30, tzinfo=timezone.utc).timestamp()
    assert seconds_until_agentrouter_batch(late) == 11.5 * 3600 + 120  # до 11:02 UTC следующего дня


def test_unknown_model_is_skipped_for_hours():
    import asyncio
    import time

    import llm

    chain = [
        Provider(name="agentrouter", url="u", api_key="a", model="claude-old"),
        Provider(name="agentrouter", url="u", api_key="a", model="glm"),
    ]
    client = llm.LLMClient(chain)
    missing = (400, {"error": {"message": "model claude-old not found"}})
    client._session = _FakeSession([missing, _ok("glm")])
    assert asyncio.run(client.complete("s", "u")).text == "glm"
    assert client._blocked_until["agentrouter:claude-old"] > time.time() + 3600
    assert not llm.is_unknown_model(400, "Invalid image format")
    assert not llm.is_auth_error(403, "User location is not supported")
