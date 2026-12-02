import asyncio

import pytest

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


def test_default_chain_starts_with_gemini_then_groq_and_cloudflare():
    import config

    assert config.LLM_ORDER[:3] == ["gemini", "groq", "tokenharbor"]
    assert config.LLM_ORDER.index("cloudflare") > config.LLM_ORDER.index("openrouter")
    assert "vercel" not in config.LLM_ORDER
    assert config.GEMINI_MODELS[:2] == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert config.GROQ_MODELS[0] == "openai/gpt-oss-120b"
    assert not hasattr(config, "MISTRAL_API_KEY")


def test_verified_update_migrates_only_old_compose_defaults(monkeypatch):
    import config

    old = "groq,openrouter,tokenharbor,gemini,zai,huggingface,agentrouter,puter"
    for previous in (old, old.replace("groq,", "groq,cloudflare,")):
        monkeypatch.setenv("LLM_ORDER", previous)
        assert config.provider_order()[:3] == ["gemini", "groq", "tokenharbor"]
        monkeypatch.setenv("LLM_ORDER_OVERRIDE", previous)
        assert config.provider_order() == previous.split(",")
        monkeypatch.delenv("LLM_ORDER_OVERRIDE")
    monkeypatch.setenv("LLM_ORDER", " cloudflare, Groq ")
    assert config.provider_order() == ["cloudflare", "groq"]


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
        if isinstance(self._payload, (TimeoutError, ValueError)):
            raise self._payload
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


def test_groq_cloudflare_vercel_failover_uses_each_services_credentials(monkeypatch):
    import asyncio

    import config
    import llm

    account = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq")
    monkeypatch.setattr(config, "GROQ_MODELS", ["groq-test-model"])
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", account, raising=False)
    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "test-cloudflare", raising=False)
    monkeypatch.setattr(config, "AI_GATEWAY_API_KEY", "test-vercel", raising=False)
    monkeypatch.setattr(config, "LLM_PROXY", "")
    assert "vercel" not in [p.name for p in llm.build_providers()]
    monkeypatch.setattr(config, "LLM_ORDER", ["groq", "cloudflare", "vercel"])
    urls = [
        "https://api.groq.com/openai/v1/chat/completions",
        f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions",
        "https://ai-gateway.vercel.sh/v1/chat/completions",
    ]

    class Session(_FakeSession):
        def post(self, url, **kwargs):
            i = len(self.calls)
            assert url == urls[i]
            assert kwargs["headers"]["Authorization"] == "Bearer " + ["test-groq", "test-cloudflare", "test-vercel"][i]
            assert kwargs["allow_redirects"] is False
            assert kwargs["json"]["messages"][-1] == {"role": "user", "content": "Привет"}
            if i == 1:
                assert kwargs["json"]["options"]["rejectIfBusy"] is True
                assert kwargs["json"]["chat_template_kwargs"] == {"enable_thinking": False}
            return super().post(url, **kwargs)

    chain = [p for p in llm.build_providers() if p.name in {"groq", "cloudflare", "vercel"}]
    for index, name in enumerate(("groq", "cloudflare", "vercel")):
        client = llm.LLMClient(chain)
        client._session = Session([(429, {"error": {"message": "rate limit"}})] * index + [_ok("ответ")])
        reply = asyncio.run(client.complete("система", "Привет"))
        assert reply.model.split(":")[0] == name and reply.text == "ответ"
        assert len(client._session.calls) == index + 1


def test_backup_configuration_and_discord_message_content(monkeypatch):
    import config
    import llm
    from bot import ScrimBot

    monkeypatch.setattr(config, "LLM_ORDER", ["groq", "cloudflare", "vercel"])
    for key in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "HF_TOKEN", "TOKENHARBOR_API_KEY",
                "ZAI_API_KEY", "PUTER_AUTH_TOKEN", "AGENTROUTER_API_KEY"):
        monkeypatch.setattr(config, key, "")
    for account, token, vercel, expected in [
        ("", "", "", []), ("", "cf", "", []), ("ab" * 16, "", "", []),
        ("../wrong", "cf", "", []), ("ab" * 16, "cf", "", ["cloudflare"]), ("", "", "vg", ["vercel"]),
        ("ab" * 16, "cf", "cfut_test", ["cloudflare"]), ("ab" * 16, "same", "same", []),
        ("", "", "cfat_test", []), ("", "", "cfk_test", []),
    ]:
        monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", account, raising=False)
        monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", token, raising=False)
        monkeypatch.setattr(config, "AI_GATEWAY_API_KEY", vercel, raising=False)
        assert [p.name for p in llm.build_providers()] == expected
        assert ScrimBot().intents.message_content == bool(expected)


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
        current=SimpleNamespace(fingerprint="first", api_reachable=True), healthy=True, started=False,
        report_failure=lambda **reason: None))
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


def test_refill_limit_counts_failover_attempts_and_leaves_chat_available():
    import llm

    client = llm.LLMClient([provider("first", "a"), provider("second", "b")])
    client._session = _FakeSession([(503, {}), _ok("ответ в чат")])
    reservations = []

    async def reserve():
        reservations.append(True)
        return len(reservations) == 1

    async def run():
        with pytest.raises(llm.RequestLimitReached):
            await client.complete("s", "u", economy=True, reserve_attempt=reserve)
        assert client._session.calls == ["a"]
        assert len(reservations) == 2
        assert (await client.complete("s", "u", only={"second"})).text == "ответ в чат"

    asyncio.run(run())


def test_refill_reserves_again_if_midnight_passes_before_dispatch(monkeypatch):
    import llm
    from datetime import datetime, timezone

    before = datetime(2026, 1, 1, 23, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 1, 2, tzinfo=timezone.utc)
    current = [before]
    monkeypatch.setattr(llm, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: current[0])}))
    client = llm.LLMClient([provider("first", "a")])
    client._session = _FakeSession([_ok("ok"), _ok("extra")])
    used = set()

    async def once_per_day():
        day = current[0].date()
        if day in used:
            return False
        used.add(day)
        return True

    async def cross_midnight(label):
        current[0] = after

    monkeypatch.setattr(client, "count_request", cross_midnight)
    async def run():
        assert (await client.complete("s", "u", reserve_attempt=once_per_day)).text == "ok"
        with pytest.raises(llm.RequestLimitReached):
            await client.complete("s", "u", reserve_attempt=once_per_day)
        assert client._session.calls == ["a"]

    asyncio.run(run())


def test_slow_budget_storage_does_not_mark_a_healthy_model_as_stalled(monkeypatch):
    import llm

    monkeypatch.setattr(llm.config, "LLM_PROVIDER_TIMEOUT", 0.02)
    client = llm.LLMClient([provider("first", "a")])
    client._session = _FakeSession([_ok("ok")] * 3)

    async def slow_reserve():
        await asyncio.sleep(0.06)
        return True

    async def run():
        for _ in range(2):
            assert (await client.complete("s", "u", reserve_attempt=slow_reserve)).text == "ok"
        assert (await client.complete("s", "u")).text == "ok"
        assert client._session.calls == ["a"] * 3

    asyncio.run(run())


def test_overload_tries_an_independent_provider_before_siblings_or_backoff(monkeypatch):
    import llm

    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(llm.asyncio, "sleep", record_sleep)
    chain = [provider("gemini", "flash"), provider("gemini", "lite"), provider("groq", "oss")]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(503, {}), _ok("готово")])
    reply = asyncio.run(client.complete("s", "u"))
    assert reply.model == "groq:oss"
    assert client._session.calls == ["flash", "oss"]
    assert sleeps == []


def test_overloaded_model_can_recover_after_independent_fallback_fails(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 1)
    monkeypatch.setattr(llm, "OVERLOAD_RETRY_DELAYS", (0,))
    client = llm.LLMClient([provider("gemini", "flash"), provider("groq", "oss")])
    client._session = _FakeSession([(503, {}), (401, {}), _ok("готово")])
    reply = asyncio.run(client.complete("s", "u"))
    assert reply.model == "gemini:flash"
    assert client._session.calls == ["flash", "oss", "flash"]


def test_single_allowed_model_keeps_bounded_overload_retries(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 1)
    monkeypatch.setattr(llm, "OVERLOAD_RETRY_DELAYS", (0,))
    client = llm.LLMClient([provider("gemini", "flash"), provider("groq", "oss")])
    client._session = _FakeSession([(503, {}), (503, {})])
    with pytest.raises(llm.LLMUnavailable):
        asyncio.run(client.complete("s", "u", only={"gemini"}))
    assert client._session.calls == ["flash", "flash"]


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
    assert "gemini-3.5-flash-lite" in config.GEMINI_MODELS and len(set(config.GEMINI_MODELS)) == 5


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
        required = True
        gemini_ready = property(lambda self: self.healthy)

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


def test_confirmed_connection_timeout_marks_vpn_broken(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import aiohttp
    import config
    import llm

    if not hasattr(aiohttp, "ConnectionTimeoutError"):
        pytest.skip("aiohttp version does not distinguish connect timeouts")
    vpn_url = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", vpn_url)

    class FakeVpn:
        required = True
        gemini_ready = property(lambda self: self.healthy)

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
                        raise aiohttp.ConnectionTimeoutError()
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
    assert fake.reports == [{"connection": True}]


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
    assert names[0].startswith("gemini:")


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



def test_groq_precedes_zai(monkeypatch):
    import config
    import llm

    for key in ("GEMINI_API_KEY", "ZAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setattr(config, key, "k")
    names = [p.label for p in llm.build_providers()]
    assert names.index("zai:glm-4.7-flash") > max(i for i, n in enumerate(names) if n.startswith("groq:"))



def test_important_reply_waits_for_vpn_and_still_gets_a_strong_model(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import aiohttp

    import config
    import llm

    vpn_url = "http://127.0.0.1:10809"
    monkeypatch.setattr(config, "VPN_PROXY_URL", vpn_url)

    class FakeVpn:
        required = True
        gemini_ready = property(lambda self: self.healthy)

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
    monkeypatch.setattr(client, "_ask", ask)
    async def run():
        try:
            reply = await client.complete("s", "u")
            assert reply.model == "b"
            assert "slow:a" not in client._blocked_until  # следующий запрос может застать сеть живой
        finally:
            await client.close()
    asyncio.run(run())


def test_agentrouter_joins_the_chain_only_with_a_key(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(config, "AGENTROUTER_API_KEY", "")
    assert not [p for p in llm.build_providers() if p.name == "agentrouter"]
    monkeypatch.setattr(config, "AGENTROUTER_API_KEY", "a")
    chain = llm.build_providers()
    assert chain[0].name == "gemini"
    assert all(p.url == llm.AGENTROUTER_URL for p in chain if p.name == "agentrouter")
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


@pytest.mark.parametrize("status", [402, 429])
def test_budget_pool_pauses_claude_and_gpt_until_next_batch(status, monkeypatch):
    import time

    import llm

    monkeypatch.setattr(llm, "seconds_until_agentrouter_batch", lambda: 7200)
    chain = [provider("agentrouter", model) for model in ("gpt-6", "claude-sonnet", "glm")]
    client = llm.LLMClient(chain)
    pool = (status, {"error": {"message": "Budget pool quota has been exhausted, please try again later"}})
    client._session = _FakeSession([pool, _ok("готово"), _ok("готово")])
    assert asyncio.run(client.complete("s", "u")).model == "agentrouter:glm"
    assert asyncio.run(client.complete("s", "u")).model == "agentrouter:glm"
    assert client._session.calls == ["gpt-6", "glm", "glm"]
    for label in ("agentrouter:gpt-6", "agentrouter:claude-sonnet"):
        assert 7195 < client._blocked_until[label] - time.time() <= 7200
        assert client._blocked_daily[label]


def test_another_providers_budget_pool_uses_normal_rate_limit(monkeypatch):
    import time

    import llm

    monkeypatch.setattr(llm, "seconds_until_agentrouter_batch", lambda: 7200)
    chain = [provider("groq", "gpt-first"), provider("groq", "gpt-next")]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(429, {"message": "Budget pool quota exhausted; try again in 15s"}), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "groq:gpt-next"
    assert 10 < client._blocked_until["groq:gpt-first"] - time.time() <= 15


@pytest.mark.parametrize("payload", [
    {"choices": [None]}, {"choices": {"message": "bad"}}, {"choices": [{"message": ["bad"]}]},
    {"choices": [{"message": {"content": {"text": "bad"}}}]},
    {"choices": [{"message": {"content": [{"type": "text", "text": None}]}}]},
])
def test_malformed_reply_falls_back(payload):
    import llm

    client = llm.LLMClient([provider("first", "a"), provider("second", "b")])
    client._session = _FakeSession([(200, payload), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "second:b"


def test_valid_reply_with_malformed_usage_is_still_returned():
    import llm

    client = llm.LLMClient([provider("first", "a")])
    status, payload = _ok("ok")
    payload["usage"] = "unknown"
    client._session = _FakeSession([(status, payload)])
    assert asyncio.run(client.complete("s", "u")) == llm.Reply("ok", "first:a", 0)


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


@pytest.mark.parametrize(("direct_works", "active", "ready", "proxy", "expected_calls"), [
    (True, False, False, "builtin", [("gemini", None)]),
    (True, True, False, "builtin", [("gemini", None)]),
    (False, False, False, "builtin", [("gemini", None), ("other", None)]),
    (False, True, False, "builtin", [("gemini", None), ("other", None)]),
    (False, True, True, "builtin", [("gemini", None), ("gemini", "builtin")]),
    (False, False, False, "external", [("gemini", None), ("gemini", "external")]),
    (True, False, False, None, [("gemini", None)]),
])
def test_economy_gemini_uses_direct_or_confirmed_route(monkeypatch, direct_works, active, ready, proxy, expected_calls):
    from types import SimpleNamespace

    import config
    import llm

    current = SimpleNamespace(fingerprint="node", api_reachable=True) if active else None
    vpn = SimpleNamespace(healthy=active, broken=False, required=True, current=current, gemini_ready=ready)
    monkeypatch.setattr(config, "VPN_PROXY_URL", "builtin")
    monkeypatch.setattr(llm, "VPN_CLIENT", vpn)
    chain = [Provider("gemini", "gemini", "k", "a", proxy=proxy), Provider("other", "other", "k", "b")]
    client = llm.LLMClient(chain)
    session = client._session = _RouteSession()
    if not direct_works:
        session.fail.add(("gemini", None))
    reply = asyncio.run(client.complete("s", "u", economy=True))
    assert reply.model == ("gemini:a" if expected_calls[-1][0] == "gemini" else "other:b")
    assert session.calls == expected_calls

def test_non_json_gateway_overload_fails_over_before_siblings():
    import llm

    chain = [provider("first", "a"), provider("first", "b"), provider("other", "c")]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(502, ValueError("HTML gateway error")), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "other:c"


def test_rate_limit_with_string_metadata_still_falls_back():
    import llm

    client = llm.LLMClient([provider("first", "a"), provider("other", "c")])
    client._session = _FakeSession([(429, {"error": {"message": "busy", "metadata": "unknown"}}), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "other:c"


def test_agentrouter_regular_budget_pool_rate_limit_does_not_pause_siblings():
    import llm

    client = llm.LLMClient([provider("agentrouter", "gpt-a"), provider("agentrouter", "gpt-b")])
    client._session = _FakeSession([(429, {"message": "Budget pool rate limit, try again in 15s"}), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "agentrouter:gpt-b"


def test_external_proxy_region_refusal_leaves_builtin_vpn_usable(monkeypatch):
    from types import SimpleNamespace

    import config
    import llm

    failures = []
    vpn = SimpleNamespace(report_failure=lambda **reason: failures.append(reason))
    monkeypatch.setattr(config, "VPN_PROXY_URL", "builtin")
    monkeypatch.setattr(llm, "VPN_CLIENT", vpn)
    chain = [Provider("gemini", "u", "k", "a", proxy="external"), provider("other", "b")]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(403, {"message": "not available in your country"})] * 2 + [_ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "other:b"
    assert failures == []


def test_overload_then_timeout_reaches_third_provider_before_any_sibling(monkeypatch):
    import config
    import llm

    monkeypatch.setattr(config, "LLM_PROVIDER_TIMEOUT", 0.01)
    chain = [
        provider("agentrouter", "gpt"), provider("agentrouter", "claude"),
        provider("gemini", "flash1"), provider("gemini", "flash2"), provider("groq", "oss"),
    ]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([])
    calls = []

    async def ask(item, *args):
        calls.append(item.model)
        if item.name == "agentrouter":
            return llm._OVERLOADED
        if item.name == "gemini":
            await asyncio.sleep(1)
        return llm.Reply("ok", item.label, 0)

    monkeypatch.setattr(client, "_ask", ask)
    assert asyncio.run(client.complete("s", "u")).model == "groq:oss"
    assert calls == ["gpt", "flash1", "oss"]

def test_upstream_read_timeout_skips_siblings_before_independent_provider():
    import llm

    chain = [provider("first", "a"), provider("first", "b"), provider("other", "c")]
    client = llm.LLMClient(chain)
    client._session = _FakeSession([(200, TimeoutError()), _ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "other:c"

@pytest.mark.parametrize("deadline", ["provider", "aiohttp"])
def test_slow_generation_triggers_vpn_recheck_without_blacklisting(monkeypatch, deadline):
    from types import SimpleNamespace

    import config
    import llm

    reports = []
    vpn = SimpleNamespace(healthy=True, current=SimpleNamespace(fingerprint="current", api_reachable=True), report_failure=lambda **reason: reports.append(reason))
    monkeypatch.setattr(llm, "VPN_CLIENT", vpn)
    monkeypatch.setattr(config, "VPN_PROXY_URL", "builtin")
    monkeypatch.setattr(config, "LLM_PROVIDER_TIMEOUT", 0.01)
    chain = [Provider("first", "u", "k", "a", proxy="builtin"), provider("other", "b")]
    client = llm.LLMClient(chain)

    class SlowResponse(_FakeResponse):
        async def json(self, **kwargs):
            if deadline == "provider":
                await asyncio.sleep(1)
            raise TimeoutError()

    class SlowSession(_FakeSession):
        def post(self, url, **kwargs):
            if kwargs["json"]["model"] == "a":
                return SlowResponse(200, {})
            return super().post(url, **kwargs)

    client._session = SlowSession([_ok("ok")])
    assert asyncio.run(client.complete("s", "u")).model == "other:b"
    assert reports == [{}]


_REGION = (400, {"error": {"message": "User location is not supported"}})


def _route_client(monkeypatch, proxy):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import config
    import llm

    monkeypatch.setattr(config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    monkeypatch.setattr(llm, "VPN_CLIENT", SimpleNamespace(current=None, healthy=False, started=False))
    clock = Mock(wraps=llm.time)
    clock.monotonic.return_value = 1000.0
    clock.time.return_value = 1_000_000.0
    monkeypatch.setattr(llm, "time", clock)
    client = llm.LLMClient([Provider("a", "a", "fake", "model", proxy=proxy)])
    client._session = _RouteSession()
    return client, client._session, clock


def test_region_block_without_bypass_is_not_asked_on_every_reply(monkeypatch):
    import asyncio

    import pytest

    import llm

    client, session, clock = _route_client(monkeypatch, None)
    session.responses["a", None] = _REGION

    async def run():
        for _ in range(2):
            with pytest.raises(llm.LLMUnavailable):
                await client.complete("s", "u")
        assert session.calls == [("a", None)]  # второй раз — без запроса: из этой страны не пустят
        clock.monotonic.return_value += llm.REGION_RECHECK_SECONDS + 1
        session.responses.clear()
        assert (await client.complete("s", "u")).text == "ответ"
        assert session.calls == [("a", None), ("a", None)]

    asyncio.run(run())


def test_region_block_with_proxy_goes_straight_to_proxy(monkeypatch):
    import asyncio

    import llm

    proxy = "http://proxy.invalid:8123"
    client, session, clock = _route_client(monkeypatch, proxy)
    session.responses["a", None] = _REGION

    async def run():
        assert (await client.complete("s", "u")).text == "ответ"
        assert session.calls == [("a", None), ("a", proxy)]
        # Через несколько минут (запомненный обход уже истёк) прямой путь всё равно не пробуем.
        clock.monotonic.return_value += 5 * 60
        assert (await client.complete("s", "u")).text == "ответ"
        assert session.calls[2:] == [("a", proxy)]

    asyncio.run(run())


def test_direct_recheck_backs_off_while_direct_keeps_failing(monkeypatch):
    import asyncio

    import llm

    proxy = "http://proxy.invalid:8123"
    client, session, clock = _route_client(monkeypatch, proxy)
    session.fail.add(("a", None))

    async def run():
        await client.complete("s", "u")  # прямой не ответил, выручил прокси: перепроверка через минуту
        clock.monotonic.return_value += llm.DIRECT_RECHECK_SECONDS + 1
        await client.complete("s", "u")  # снова не ответил — теперь перепроверка через две минуты
        assert session.calls == [("a", None), ("a", proxy), ("a", None), ("a", proxy)]
        clock.monotonic.return_value += llm.DIRECT_RECHECK_SECONDS + 1
        await client.complete("s", "u")
        assert session.calls[-1] == ("a", proxy)  # прямой не дёргаем
        clock.monotonic.return_value += llm.DIRECT_RECHECK_SECONDS
        session.fail.clear()
        await client.complete("s", "u")
        assert session.calls[-1] == ("a", None)  # прямой ожил — дальше снова напрямую
        assert not client._direct_strikes

    asyncio.run(run())


def test_model_stalling_twice_in_a_row_is_paused_briefly(monkeypatch):
    import asyncio

    import pytest

    import llm

    client, session, clock = _route_client(monkeypatch, None)
    session.fail.add(("a", None))

    async def run():
        for _ in range(2):
            with pytest.raises(llm.LLMUnavailable):
                await client.complete("s", "u")
        assert len(session.calls) == 2
        assert client._blocked_until["a:model"] == clock.time.return_value + llm.STALL_PAUSE
        with pytest.raises(llm.LLMUnavailable):
            await client.complete("s", "u")
        assert len(session.calls) == 2  # на паузе — не ждём её таймаута
        clock.time.return_value += llm.STALL_PAUSE + 1
        session.fail.clear()
        assert (await client.complete("s", "u")).text == "ответ"
        assert not client._stalls

    asyncio.run(run())
