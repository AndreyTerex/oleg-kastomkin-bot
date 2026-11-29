import asyncio
import base64

import pytest

import vpn
import vpn_links as links


LINK = "naive+https://u%40one:p%3A%25+two@proxy.example:8443"


def test_naive_subscription_builds_authenticated_tls_connect_without_publishing_remarks():
    body = LINK + "#🇩🇪%20Berlin%20private-remark"
    servers, skipped = links.parse_subscription(base64.b64encode(body.encode()).decode())
    assert len(servers) == 1 and not skipped
    server = servers[0]
    assert server.protocol == "naive+https"
    assert server.outbound["protocol"] == "http"
    assert server.outbound["settings"] == {"address": "proxy.example", "port": 8443, "user": "u@one", "pass": "p:%+two"}
    stream = server.outbound["streamSettings"]
    assert stream["security"] == "tls"
    assert stream["tlsSettings"]["serverName"] == "proxy.example"
    assert "h2" in stream["tlsSettings"]["alpn"]
    assert not stream["tlsSettings"].get("allowInsecure")
    assert "🇩🇪" in server.name
    for value in ("private-remark", "proxy.example", "u@one", "p:%+two"):
        assert value not in repr(server)
    renamed = links.parse_link(LINK + "#different")
    assert renamed.fingerprint == server.fingerprint
    assert links.usable([server, renamed])[0] == servers


def test_naive_rejects_ambiguous_authorities_and_transport_overrides():
    bad_links = [
        LINK + "?sni=elsewhere.example", LINK + "?insecure=1", LINK + "/private",
        LINK.replace("@proxy.example", "@proxy.example@elsewhere.example"),
        LINK.replace("@proxy.example", "@proxy.example\\@elsewhere.example"),
        LINK.replace("u%40one", "u%3Aone"), LINK.replace("p%3A%25+two", ""),
        LINK.replace("p%3A%25+two", "p%0Ax"), LINK.replace("8443", "invalid-port"),
        LINK.replace("naive+https", "naive+http"),
    ]
    servers, skipped = links.parse_subscription("\n".join(bad_links))
    assert not servers and sum(skipped.values()) == len(bad_links)
    assert "private" not in repr(skipped) and "elsewhere.example" not in repr(skipped)


def test_naive_default_port_and_whitespace_separated_links():
    first = "naive+https://one:two@proxy.example#DE"
    second = "naive+https://one:two@another.example#traffic"
    servers, skipped = links.parse_subscription(first + " " + second)
    assert len(servers) == 2 and not skipped
    assert servers[0].port == 443
    assert links.usable(servers) == ([servers[0]], {"служебная запись": 1})


def test_naive_uses_its_own_tls_on_probe_and_main_configs():
    server = links.parse_link(LINK)
    for config in (vpn.probe_config([(server, True)], 22000), vpn.main_config(server, True, 22000)):
        assert "sockopt" not in config["outbounds"][0]["streamSettings"]
        assert all(outbound["tag"] != "fragment" for outbound in config["outbounds"])


@pytest.mark.parametrize("mode", ["on", "auto"])
def test_naive_does_not_retry_with_an_incompatible_fragment_route(monkeypatch, tmp_path, mode):
    server = links.parse_link(LINK)
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.state.data["fragment"][server.fingerprint] = True
    monkeypatch.setattr(vpn.config, "VPN_FRAGMENT", mode)
    attempts = []

    async def probe(entries):
        attempts.extend(entries)
        return {server.fingerprint: vpn.ProbeResult(server.fingerprint, server.name, False)}

    monkeypatch.setattr(client, "_probe_pass", probe)
    asyncio.run(client.probe([server]))
    assert attempts == [(server, False)]


def test_naive_clears_stale_fragment_and_name_on_activation(monkeypatch, tmp_path):
    server = links.parse_link(LINK)
    client = vpn.VPN()
    client.servers = {server.fingerprint: server}
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.state.data["fragment"][server.fingerprint] = True

    async def start(build_config):
        return bool(build_config(None)["inbounds"])

    monkeypatch.setattr(client, "_run_with_db", start)
    result = vpn.ProbeResult(server.fingerprint, "old provider label", True, 95, "DE", fragment=True)
    assert asyncio.run(client.activate(result))
    assert client.current.fragment is False and client.current.name == server.name
    client.state.load()
    assert client.state.selected["fragment"] is False and client.state.selected["name"] == server.name
    assert client.state.data["fragment"][server.fingerprint] is False
