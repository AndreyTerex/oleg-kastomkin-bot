import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

import vpn


def link(number):
    return f"vless://00000000-0000-0000-0000-00000000000{number}@test{number}.example:443?security=tls#DE"


def test_sources_merge_retain_and_recover_independently(monkeypatch, caplog):
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "https://first.invalid/private")
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION_NATIVE", "https://second.invalid/private")
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", False)
    monkeypatch.setattr(vpn.config, "VPN_URL", link(3))
    client = vpn.VPN()
    contents = {"VPN_SUBSCRIPTION": link(1), "VPN_SUBSCRIPTION_NATIVE": link(2)}
    calls = []

    async def fetch(name, url):
        calls.append(name)
        return contents[name]

    monkeypatch.setattr(vpn, "_fetch_subscription", fetch)
    caplog.set_level(logging.INFO, logger="scrimbot.vpn")
    asyncio.run(client.refresh_servers())
    assert len(client.servers) == 3
    contents.update(VPN_SUBSCRIPTION=None, VPN_SUBSCRIPTION_NATIVE=link(4))
    asyncio.run(client.refresh_servers(force=True))
    assert {s.address for s in client.servers.values()} == {"test1.example", "test3.example", "test4.example"}
    calls.clear()
    contents["VPN_SUBSCRIPTION"] = link(4)
    client.source_due["VPN_SUBSCRIPTION"] = 0
    asyncio.run(client.refresh_servers())
    assert calls == ["VPN_SUBSCRIPTION"]
    assert {s.address for s in client.servers.values()} == {"test3.example", "test4.example"}
    assert "VPN_SUBSCRIPTION_NATIVE" in caplog.text and "private" not in caplog.text


def test_native_only_ignores_legacy_filter_and_omits_untrusted_data_from_log(monkeypatch, caplog):
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "")
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION_NATIVE", "https://test.invalid/private")
    monkeypatch.setattr(vpn.config, "VPN_URL", "")
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", False)
    monkeypatch.setenv("VPN_FILTER", "Frankfurt")
    client = vpn.VPN()
    assert client.enabled and client.required

    async def fetch(name, url):
        return link(1) + "\nSECRET-DO-NOT-LOG://invalid"

    monkeypatch.setattr(vpn, "_fetch_subscription", fetch)
    caplog.set_level(logging.INFO, logger="scrimbot.vpn")
    asyncio.run(client.refresh_servers())
    assert len(client.servers) == 1
    assert "SECRET-DO-NOT-LOG".lower() not in caplog.text.lower()


@pytest.mark.parametrize("first_has_api", [True, False])
def test_large_pool_expands_after_api_check_rejects_quick_sample(monkeypatch, tmp_path, first_has_api):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    servers = [vpn.parse_subscription(link(i))[0][0] for i in (1, 2)]
    client.servers = {s.fingerprint: s for s in servers}
    monkeypatch.setattr(vpn, "QUICK_CHECK_SIZE", 1)
    monkeypatch.setattr(vpn, "quick_sample", lambda candidates, _, **kwargs: candidates[:1])
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", True)
    monkeypatch.setattr(client, "gemini_answers", AsyncMock(side_effect=[False, True] if first_has_api else [True]))
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    first, second = [vpn.ProbeResult(s.fingerprint, s.name, True, 20, "DE") for s in servers]
    first.api_reachable = first_has_api
    monkeypatch.setattr(client, "probe", AsyncMock(side_effect=[{first.fingerprint: first}, {second.fingerprint: second}]))
    monkeypatch.setattr(client, "activate", AsyncMock(return_value=True))
    asyncio.run(client.recheck())
    client.activate.assert_awaited_once_with(second)


def test_transport_remains_usable_for_database_when_model_api_unavailable(monkeypatch):
    import llm
    from types import SimpleNamespace
    client = vpn.VPN()
    transport = vpn.ProbeResult("db", "server", True, 12, "DE", api_reachable=False)
    client.current = vpn.choose(None, {"db": transport}, {"RU"}, 0.3)
    assert client.current is transport
    monkeypatch.setattr(llm, "VPN_CLIENT", client)
    monkeypatch.setattr(vpn.config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    monkeypatch.setattr(vpn, "database_target", lambda: ("db.example", 5432))
    assert client.database_port() == vpn.config.VPN_DB_PORT
    assert llm.proxy_for(SimpleNamespace(proxy=vpn.config.VPN_PROXY_URL)) is None


def test_new_candidates_trigger_probe_after_recent_empty_check(monkeypatch, tmp_path):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.state.data["last_check"] = {"at": vpn.time.time(), "checked": 0, "working": 0}
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "")
    server = vpn.parse_subscription(link(1))[0][0]
    async def refresh(force=False):
        client.servers = {server.fingerprint: server}
    monkeypatch.setattr(client, "refresh_servers", refresh)
    monkeypatch.setattr(client, "activate_direct", AsyncMock())
    monkeypatch.setattr(client, "_loop", AsyncMock())
    asyncio.run(client._start_routes())
    assert client.need_full
