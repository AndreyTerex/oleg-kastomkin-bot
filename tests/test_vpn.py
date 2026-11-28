import asyncio
import base64
import json

import pytest

import vpn
import vpn_links as links

UUID = "2b4e3a3c-1111-4222-8333-444455556666"
REALITY = (
    f"vless://{UUID}@de.example.com:443?type=tcp&security=reality&flow=xtls-rprx-vision&encryption=none"
    "&sni=www.microsoft.com&pbk=PUBKEY&sid=6ba8&spx=%2Fx&pqv=VERIFY&fp=chrome#%F0%9F%87%A9%F0%9F%87%AA%20Germany"
)
XHTTP = (
    f"vless://{UUID}@fi.example.com:443?type=xhttp&security=tls&sni=fi.example.com&alpn=h2,http%2F1.1"
    "&path=%2Fxh&mode=stream-one&encryption=mlkem768x25519plus.native.0rtt.KEY"
    "&extra=%7B%22xPaddingBytes%22%3A%22100-1000%22%7D#Finland%20XHTTP"
)
GRPC = f"vless://{UUID}@se.example.com:443?type=grpc&security=tls&serviceName=svc&authority=cdn.example.com&mode=multi#Sweden"
TROJAN = "trojan://secret@pl.example.com:443?sni=pl.example.com&type=ws&path=%2Ftr&host=pl.example.com#Poland"
SS = "ss://" + base64.urlsafe_b64encode(b"2022-blake3-aes-128-gcm:c2VjcmV0").decode().rstrip("=") + "@nl.example.com:8388#Netherlands%20SS"
SS_LEGACY = "ss://" + base64.b64encode(b"aes-256-gcm:pass@lv.example.com:8388").decode() + "#Latvia"
HY2 = "hysteria2://authpass@us.example.com:443?sni=us.example.com&obfs=salamander&obfs-password=obfspw#USA%20HY2"


def vmess_link(name="VMess NL", **extra):
    data = {"v": "2", "ps": name, "add": "nl.example.com", "port": "443", "id": UUID, "aid": "0", "net": "ws",
            "path": "/ws", "host": "nl.example.com", "tls": "tls", "sni": "nl.example.com", **extra}
    return "vmess://" + base64.b64encode(json.dumps(data).encode()).decode()


# --- разбор ключей -------------------------------------------------------------------


def test_vless_reality_all_params():
    server = links.parse_link(REALITY)
    assert server.name == "🇩🇪 Germany" and server.protocol == "vless"
    user = server.outbound["settings"]["vnext"][0]["users"][0]
    assert user == {"id": UUID, "encryption": "none", "flow": "xtls-rprx-vision"}
    reality = server.outbound["streamSettings"]["realitySettings"]
    assert reality == {"serverName": "www.microsoft.com", "fingerprint": "chrome", "publicKey": "PUBKEY",
                       "shortId": "6ba8", "spiderX": "/x", "mldsa65Verify": "VERIFY"}


def test_vless_xhttp_extra_encryption_alpn_and_grpc_authority():
    xhttp = links.parse_link(XHTTP).outbound
    assert xhttp["settings"]["vnext"][0]["users"][0]["encryption"].startswith("mlkem768x25519plus")
    stream = xhttp["streamSettings"]
    assert stream["xhttpSettings"] == {"path": "/xh", "host": "", "mode": "stream-one",
                                       "extra": {"xPaddingBytes": "100-1000"}}
    assert stream["tlsSettings"]["alpn"] == ["h2", "http/1.1"]
    grpc = links.parse_link(GRPC).outbound["streamSettings"]["grpcSettings"]
    assert grpc == {"serviceName": "svc", "multiMode": True, "authority": "cdn.example.com"}


def test_trojan_vmess_shadowsocks_hysteria2():
    trojan = links.parse_link(TROJAN).outbound
    assert trojan["protocol"] == "trojan" and trojan["streamSettings"]["security"] == "tls"
    assert trojan["streamSettings"]["wsSettings"] == {"path": "/tr", "host": "pl.example.com"}
    vmess = links.parse_link(vmess_link())
    assert vmess.name == "VMess NL" and vmess.outbound["streamSettings"]["tlsSettings"]["serverName"] == "nl.example.com"
    ss = links.parse_link(SS).outbound["settings"]["servers"][0]
    assert ss["method"] == "2022-blake3-aes-128-gcm" and ss["port"] == 8388
    legacy = links.parse_link(SS_LEGACY)
    assert legacy.outbound["settings"]["servers"][0]["method"] == "aes-256-gcm" and legacy.name == "Latvia"
    hy2 = links.parse_link(HY2).outbound
    assert hy2["protocol"] == "hysteria" and hy2["settings"]["version"] == 2
    assert hy2["streamSettings"]["hysteriaSettings"] == {"version": 2, "auth": "authpass"}
    assert hy2["streamSettings"]["finalmask"]["udp"][0]["type"] == "salamander"


def test_no_allow_insecure_it_breaks_xray_26():
    server = links.parse_link(f"vless://{UUID}@a.example.com:443?security=tls&allowInsecure=1#A")
    assert "allowInsecure" not in json.dumps(server.outbound)


def test_fingerprint_ignores_name_and_hides_secrets():
    renamed = REALITY.split("#")[0] + "#Другое название"
    assert links.parse_link(REALITY).fingerprint == links.parse_link(renamed).fingerprint
    server = links.parse_link(REALITY)
    assert UUID not in repr(server) and "de.example.com" not in repr(server)


def test_broken_and_unsupported():
    for bad in ("vmess://not-base64!!", "vless://@:443", "trojan://@host"):
        try:
            links.parse_link(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(bad)
    try:
        links.parse_link("ss://YWVzOnBhc3M@1.2.3.4:8388?plugin=obfs-local#x")
    except links.Unsupported:
        pass
    else:
        raise AssertionError("plugin")


# --- подписки ------------------------------------------------------------------------


def test_subscription_base64_plain_and_counts_unsupported():
    body = "\n".join([REALITY, TROJAN, "tuic://x@y:1#t", "garbage"])
    plain, skipped = links.parse_subscription(body)
    encoded, _ = links.parse_subscription(base64.b64encode(body.encode()).decode())
    assert [s.name for s in plain] == [s.name for s in encoded] == ["🇩🇪 Germany", "Poland"]
    assert skipped["tuic://"] == 1


def test_subscription_xray_json_array():
    configs = [
        {"remarks": "🇩🇪 Germany JSON", "outbounds": [
            {"tag": "proxy", "protocol": "vless", "settings": {"vnext": [{"address": "de.example.com", "port": 443,
             "users": [{"id": UUID, "encryption": "none"}]}]}, "streamSettings": {"network": "tcp"}},
            {"tag": "direct", "protocol": "freedom"},
        ]},
        {"remarks": "Wireguard", "outbounds": [{"tag": "proxy", "protocol": "wireguard", "settings": {}}]},
    ]
    servers, skipped = links.parse_subscription(json.dumps(configs))
    assert [s.name for s in servers] == ["🇩🇪 Germany JSON"] and servers[0].address == "de.example.com"
    assert skipped["протокол wireguard"] == 1


def test_subscription_singbox_json():
    config = {"outbounds": [
        {"type": "vless", "tag": "SB Reality", "server": "sb.example.com", "server_port": 443, "uuid": UUID,
         "flow": "xtls-rprx-vision", "tls": {"enabled": True, "server_name": "www.apple.com",
                                             "utls": {"fingerprint": "firefox"},
                                             "reality": {"enabled": True, "public_key": "PK", "short_id": "ab"}}},
        {"type": "hysteria2", "tag": "SB HY2", "server": "hy.example.com", "server_port": 8443, "password": "pw",
         "tls": {"enabled": True, "server_name": "hy.example.com"}},
        {"type": "direct", "tag": "direct"},
    ]}
    servers, _ = links.parse_subscription(json.dumps(config))
    assert [s.name for s in servers] == ["SB Reality", "SB HY2"]
    reality = servers[0].outbound["streamSettings"]["realitySettings"]
    assert reality["publicKey"] == "PK" and reality["fingerprint"] == "firefox"


def test_clash_yaml_is_reported():
    servers, skipped = links.parse_subscription("proxies:\n  - name: x\n")
    assert servers == [] and any("Clash" in reason for reason in skipped)


def test_service_entries_and_bad_addresses_are_dropped_before_probing():
    service = [
        f"vless://{UUID}@0.0.0.0:1?security=tls#Осталось 12 дней",
        f"vless://{UUID}@127.0.0.1:443?security=tls#Трафик: 50 GB",
        f"vless://{UUID}@example.com:443?security=tls#Сайт: vpn.example / поддержка",
        f"vless://{UUID}@192.168.1.10:443?security=tls#LAN",
        f"vless://{UUID}@good.example.com:0?security=tls#Порт ноль",
    ]
    servers, _ = links.parse_subscription("\n".join(service + [REALITY, REALITY, TROJAN]))
    kept, dropped = links.usable(servers)
    assert [s.name for s in kept] == ["🇩🇪 Germany", "Poland"]
    assert dropped["дубль"] == 1 and dropped["служебная запись"] >= 1 and dropped["служебный адрес"] >= 3
    only, _ = links.usable(servers, "poland")
    _, skipped = links.parse_subscription(f"vless://{UUID}@example.com:443?security=none#open")
    assert skipped == {"VLESS без шифрования": 1}
    assert [s.name for s in only] == ["Poland"]


# --- выбор сервера -------------------------------------------------------------------


EXCLUDED = {"RU", "BY", "CN"}


def result(fp, latency, country="DE", ok=True):
    return vpn.ProbeResult(fp, fp, ok, latency, country)


def test_parse_trace():
    assert vpn.parse_trace("fl=1\nip=1.2.3.4\nloc=de\ntls=TLSv1.3\n") == "DE"
    assert vpn.parse_trace("nothing") is None


def test_exit_country_decides_not_name():
    results = {
        "ru-exit": result("ru-exit", 20, "RU"),       # быстрый, но выход в России
        "via-ru": result("via-ru", 80, "DE"),         # «Россия → Германия»: выход в DE — годится
        "dead": result("dead", None, None, ok=False),
        "unknown": result("unknown", 10, None),       # страну не узнали — не рискуем
    }
    assert vpn.choose(None, results, EXCLUDED, 0.3).fingerprint == "via-ru"


def test_switch_only_when_notably_faster():
    base = {"cur": result("cur", 100), "new": result("new", 80)}
    assert vpn.choose("cur", base, EXCLUDED, 0.3).fingerprint == "cur"      # быстрее всего на 20% — держимся
    faster = {"cur": result("cur", 100), "new": result("new", 65)}
    assert vpn.choose("cur", faster, EXCLUDED, 0.3).fingerprint == "new"    # на 35% — переключаемся
    broken = {"cur": result("cur", None, None, ok=False), "new": result("new", 300)}
    assert vpn.choose("cur", broken, EXCLUDED, 0.3).fingerprint == "new"    # текущий упал — уходим
    gone = {"new": result("new", 300)}
    assert vpn.choose("cur", gone, EXCLUDED, 0.3).fingerprint == "new"      # текущего нет в подписке
    assert vpn.choose("cur", {"x": result("x", 10, "RU")}, EXCLUDED, 0.3) is None
    # 35% быстрее, но всего на 35 мс — ради этого Discord не переподключаем.
    assert vpn.choose("cur", faster, EXCLUDED, 0.3, min_gain_ms=150).fingerprint == "cur"
    far = {"cur": result("cur", 400), "new": result("new", 120)}
    assert vpn.choose("cur", far, EXCLUDED, 0.3, min_gain_ms=150).fingerprint == "new"
    assert vpn.choose("cur", broken, EXCLUDED, 0.3, min_gain_ms=150).fingerprint == "new"


# --- data/vpn.json -------------------------------------------------------------------


def test_state_roundtrip_has_no_secrets(tmp_path):
    server = links.parse_link(REALITY)
    state = vpn.VpnState(tmp_path / "vpn.json")
    state.load()
    chosen = vpn.ProbeResult(server.fingerprint, server.name, True, 84.6, "DE", fragment=True)
    state.select(chosen)
    state.record({server.fingerprint: chosen, "deadbeef": result("deadbeef", None, None, ok=False)}, now=1000.0)
    asyncio.run(state.save())

    text = (tmp_path / "vpn.json").read_text(encoding="utf-8")
    for secret in (UUID, "de.example.com", "PUBKEY", "vless://"):
        assert secret not in text

    loaded = vpn.VpnState(tmp_path / "vpn.json")
    loaded.load()
    assert loaded.selected["fingerprint"] == server.fingerprint and loaded.selected["country"] == "DE"
    assert loaded.selected["latency_ms"] == 85 and loaded.selected["fragment"] is True
    assert loaded.blacklisted(now=1000.0 + 60) == {"deadbeef"}
    assert loaded.blacklisted(now=1000.0 + vpn.BLACKLIST_TTL + 1) == set()
    assert loaded.data["fragment"][server.fingerprint] is True


# --- конфиги Xray --------------------------------------------------------------------


def test_main_config_single_server_with_fragment():
    server = links.parse_link(REALITY)
    config = vpn.main_config(server, fragment=True, port=10809)
    tags = [o["tag"] for o in config["outbounds"]]
    assert tags == ["proxy", "direct", "fragment"]
    proxy = config["outbounds"][0]
    assert proxy["streamSettings"]["sockopt"]["dialerProxy"] == "fragment"
    fragment = config["outbounds"][2]
    assert fragment["protocol"] == "freedom" and fragment["settings"]["fragment"]["packets"] == "tlshello"
    assert config["inbounds"][0]["listen"] == "127.0.0.1" and config["inbounds"][0]["port"] == 10809
    assert config["routing"]["rules"] == [{"type": "field", "inboundTag": ["http-in"], "outboundTag": "proxy"}]
    # Исходный outbound сервера не портится.
    assert "sockopt" not in server.outbound["streamSettings"]
    plain = vpn.main_config(server, fragment=False, port=10809)
    assert [o["tag"] for o in plain["outbounds"]] == ["proxy", "direct"]


def test_probe_config_port_per_server():
    servers = [links.parse_link(REALITY), links.parse_link(TROJAN)]
    config = vpn.probe_config([(servers[0], False), (servers[1], True)], base_port=20000)
    assert [i["port"] for i in config["inbounds"]] == [20000, 20001]
    rules = config["routing"]["rules"]
    assert rules[1] == {"type": "field", "inboundTag": ["in-1"], "outboundTag": "out-1"}
    outbounds = {o["tag"]: o for o in config["outbounds"]}
    assert "fragment" in outbounds and outbounds["out-1"]["streamSettings"]["sockopt"]["dialerProxy"] == "fragment"
    assert "sockopt" not in outbounds["out-0"]["streamSettings"]


def test_direct_config_keeps_the_same_port_without_servers():
    config = vpn.direct_config(10809)
    assert config["inbounds"][0]["port"] == 10809
    assert config["outbounds"] == [{"tag": "proxy", "protocol": "freedom"}]


def test_failures_in_direct_mode_do_not_trigger_full_scans():
    client = vpn.VPN()
    client.started = True
    client.report_failure()
    assert not client.wakeup.is_set()


def test_sanitize_hides_the_whole_ip_with_port():
    clean = vpn.sanitize("proxy/http: failed to read response from 198.51.100.7:21810 > io: closed pipe")
    assert "198" not in clean and "100.7" not in clean and "closed pipe" in clean


def test_sanitize_drops_xray_timestamp():
    assert vpn.sanitize("2026/09/28 13:33:49.326003 [Warning] core: oops") == "[Warning] core: oops"


def test_light_recheck_does_not_probe_all_servers(monkeypatch, tmp_path):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.started = True
    client.current = vpn.ProbeResult("fp", "Germany", True, 80.0, "DE")
    probed = []

    async def alive():
        return True

    async def probe(servers):
        probed.append(servers)
        return {}

    monkeypatch.setattr(client, "_current_alive", alive)
    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    asyncio.run(client.recheck(full=False))
    assert probed == []


def test_full_check_is_due_by_last_full_check(monkeypatch, tmp_path):
    monkeypatch.setattr(vpn.config, "VPN_FULL_CHECK_HOURS", 3.0)
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    assert client._full_check_due()
    client.state.data["last_check"] = {"at": vpn.time.time() - 3600, "checked": 5, "working": 2}
    assert client._full_check_due()  # сервера нет, ходим напрямую — ищем раз в полчаса
    client.current = vpn.ProbeResult("fp", "Germany", True, 80.0, "DE")
    assert not client._full_check_due()  # сервер есть — все перебираем раз в 3 часа
    client.state.data["last_check"]["at"] = vpn.time.time() - 4 * 3600
    assert client._full_check_due()


def test_sanitize_hides_addresses_and_ids():
    line = f"[Warning] failed to dial tcp:203.0.113.5:443 via de.example.com user {UUID} [2001:db8::1]:8443"
    clean = vpn.sanitize(line)
    for secret in ("203.0.113", "113.5", "de.example.com", UUID, "2001:db8", "db8::1"):
        assert secret not in clean


def test_discord_goes_through_vpn_only_when_xray_is_up(monkeypatch):
    import bot as bot_module
    from discord.ext import commands

    async def fake_login(self, token):
        return None

    async def fake_start():
        return None

    monkeypatch.setattr(commands.Bot, "login", fake_login)
    monkeypatch.setattr(bot_module.VPN_CLIENT, "start", fake_start)
    monkeypatch.setattr(bot_module.config, "VPN_FOR_DISCORD", True)
    monkeypatch.setattr(bot_module.config, "VPN_PROXY_URL", "http://127.0.0.1:10809")

    async def run(ready):
        monkeypatch.setattr(type(bot_module.VPN_CLIENT), "ready", property(lambda self: ready))
        client = bot_module.ScrimBot()
        await client.login("token")
        proxy = client.http.proxy
        await client.http.close()
        return proxy

    assert asyncio.run(run(True)) == "http://127.0.0.1:10809"
    assert asyncio.run(run(False)) is None  # Xray нет (запуск без Docker) — Discord напрямую


def test_discord_goes_direct_by_default():
    import config

    assert config.VPN_FOR_DISCORD is False


def test_connection_failure_marks_vpn_broken_until_a_good_check(monkeypatch, tmp_path):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.started = True
    client.current = vpn.ProbeResult("fp", "Germany", True, 80.0, "DE")
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    assert client.healthy
    client.report_failure(connection=True)
    assert not client.healthy and client.wakeup.is_set()
    client.broken_until = 0.0  # так делает удачная проверка или смена сервера
    assert client.healthy


def test_gemini_verdict():
    assert vpn.gemini_verdict(200, "{}") is True
    blocked = '{"error": {"code": 400, "message": "User location is not supported for the API use."}}'
    assert vpn.gemini_verdict(400, blocked) is False
    assert vpn.gemini_verdict(403, "API key not valid") is None


def _gemini_client(monkeypatch, tmp_path, verdicts):
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", True)
    monkeypatch.setattr(vpn.config, "VPN_EXCLUDE_COUNTRIES", ["RU"])
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    asked = []

    async def answers(result):
        asked.append(result.fingerprint)
        return verdicts[result.fingerprint]

    monkeypatch.setattr(client, "gemini_answers", answers)
    return client, asked


def test_server_where_gemini_refuses_is_skipped(monkeypatch, tmp_path):
    client, asked = _gemini_client(monkeypatch, tmp_path, {"fast": False, "mid": True, "slow": True})
    results = {"fast": result("fast", 50, "FI"), "mid": result("mid", 80), "slow": result("slow", 200)}
    choice = asyncio.run(client._choose_with_gemini(None, results, 1000.0))
    assert choice.fingerprint == "mid" and asked == ["fast", "mid"]
    assert results["fast"].gemini_blocked and "fast" in client.state.data["blacklist"]


def test_gemini_check_failing_everywhere_does_not_leave_bot_without_vpn(monkeypatch, tmp_path):
    client, asked = _gemini_client(monkeypatch, tmp_path, {"a": None, "b": None})
    results = {"a": result("a", 50), "b": result("b", 80)}
    choice = asyncio.run(client._choose_with_gemini(None, results, 1000.0))
    assert choice.fingerprint == "a" and asked == ["a", "b"]  # сеть/ключ подвели — берём лучший по скорости


def test_quick_sample_prefers_servers_that_worked_before():
    servers = [links.parse_link(f"trojan://p{i}@s{i}.example.com:443?sni=s{i}.example.com#S{i}") for i in range(100)]
    good = {servers[5].fingerprint: 300, servers[7].fingerprint: 80}
    sample = vpn.quick_sample(servers, good, size=10)
    assert [s.name for s in sample[:2]] == ["S7", "S5"] and len(sample) == 10
    assert len({s.fingerprint for s in sample}) == 10


def test_dead_server_is_replaced_from_a_quick_sample(monkeypatch, tmp_path):
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", False)
    monkeypatch.setattr(vpn.config, "VPN_EXCLUDE_COUNTRIES", ["RU"])
    servers = [links.parse_link(f"trojan://p{i}@s{i}.example.com:443?sni=s{i}.example.com#S{i}") for i in range(200)]
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.started = True
    client.servers = {s.fingerprint: s for s in servers}
    client.current = vpn.ProbeResult(servers[0].fingerprint, "S0", True, 600.0, "FI")
    client.state.data["good"] = {servers[9].fingerprint: 90}
    probed, activated = [], []

    async def alive():
        return False

    async def refresh(force=False):
        return None

    async def probe(batch):
        probed.append(len(batch))
        return {s.fingerprint: vpn.ProbeResult(s.fingerprint, s.name, True, 90.0, "DE") for s in batch if s.name == "S9"}

    async def activate(result):
        activated.append(result.name)
        client.current = result
        return True

    monkeypatch.setattr(client, "_current_alive", alive)
    monkeypatch.setattr(client, "refresh_servers", refresh)
    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "activate", activate)
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    asyncio.run(client.recheck(full=True))  # даже если полная проверка «по расписанию» — сначала быстрая замена
    assert probed == [vpn.QUICK_CHECK_SIZE] and activated == ["S9"]
    assert client.state.data["last_check"] is None  # полная проверка ещё впереди


def test_server_that_dropped_a_real_request_is_not_trusted_by_a_light_check(tmp_path, monkeypatch):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.started = True
    client.current = vpn.ProbeResult("fp", "Finland", True, 600.0, "FI")
    client.state.data["good"]["fp"] = 600
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    client.report_failure(connection=True)
    assert client.suspect == "fp" and "fp" in client.state.data["blacklist"] and "fp" not in client.state.data["good"]


def test_database_tunnel_goes_through_the_same_vpn_server(monkeypatch):
    import config as cfg
    monkeypatch.setattr(cfg, "DATABASE_URL",
                        "postgresql://u:secret@ep-test-123.eu-central-1.aws.neon.tech/neondb?sslmode=require")
    monkeypatch.setattr(cfg, "VPN_FOR_DATABASE", True)
    target = vpn.database_target()
    assert target == ("ep-test-123.eu-central-1.aws.neon.tech", 5432)
    server = links.parse_link(REALITY)
    config = vpn.main_config(server, fragment=False, port=10809, db=target, db_port=10808)
    tunnel = config["inbounds"][1]
    assert tunnel["protocol"] == "dokodemo-door" and tunnel["listen"] == "127.0.0.1" and tunnel["port"] == 10808
    assert tunnel["settings"] == {"address": target[0], "port": 5432, "network": "tcp"}
    assert {"type": "field", "inboundTag": ["db-in"], "outboundTag": "proxy"} in config["routing"]["rules"]
    # Без рабочих серверов туннель остаётся (напрямую), порт тот же.
    direct = vpn.direct_config(10809, target, 10808)
    assert direct["inbounds"][1]["port"] == 10808
    # Пароль в конфиг Xray не попадает.
    assert "secret" not in json.dumps(config) and "secret" not in json.dumps(direct)


def test_database_tunnel_off_without_remote_database(monkeypatch):
    import config as cfg
    monkeypatch.setattr(cfg, "VPN_FOR_DATABASE", True)
    monkeypatch.setattr(cfg, "DATABASE_URL", "")
    assert vpn.database_target() is None
    monkeypatch.setattr(cfg, "DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/postgres")
    assert vpn.database_target() is None
    monkeypatch.setattr(cfg, "DATABASE_URL", "postgresql://u@db.example.com:6543/x?sslmode=require")
    assert vpn.database_target() == ("db.example.com", 6543)
    monkeypatch.setattr(cfg, "VPN_FOR_DATABASE", False)
    assert vpn.database_target() is None
    client = vpn.VPN()
    assert client.database_port() is None  # Xray не запущен — подключение напрямую


def test_vpn_starts_without_database_tunnel_if_xray_rejects_it(monkeypatch):
    import config as cfg
    monkeypatch.setattr(cfg, "DATABASE_URL", "postgresql://u@db.example.com/x?sslmode=require")
    monkeypatch.setattr(cfg, "VPN_FOR_DATABASE", True)
    client = vpn.VPN()
    started = []

    async def run_main(data):
        tunnel = any(i.get("protocol") == "dokodemo-door" for i in data["inbounds"])
        started.append(tunnel)
        return not tunnel  # «старый» Xray не знает туннеля

    client._run_main = run_main
    assert asyncio.run(client._run_with_db(lambda db: vpn.direct_config(10809, db)))
    assert started == [True, False] and client.db_tunnel_rejected
    assert client.database_port() is None


# --- VPN этого компьютера ------------------------------------------------------------


def test_pc_proxy_is_used_without_subscription(monkeypatch):
    monkeypatch.setattr(vpn.config, "PC_PROXY", "auto")
    candidates = vpn.pc_proxy_candidates()
    assert ("socks", "host.docker.internal", 10808) in candidates and ("http", "host.docker.internal", 10809) in candidates
    server = vpn.pc_server("socks", "host.docker.internal", 10808)
    assert server.outbound == {"protocol": "socks", "settings": {"servers": [{"address": "host.docker.internal", "port": 10808}]}}
    config = vpn.main_config(server, fragment=False, port=10809)
    assert config["outbounds"][0]["protocol"] == "socks" and config["outbounds"][0]["tag"] == "proxy"
    monkeypatch.setattr(vpn.config, "PC_PROXY", "http://192.168.1.5:7890")
    assert vpn.pc_proxy_candidates() == [("http", "192.168.1.5", 7890)]
    monkeypatch.setattr(vpn.config, "PC_PROXY", "nonsense:port")
    assert vpn.pc_proxy_candidates() == []


def test_pc_proxy_found_and_lost(monkeypatch, tmp_path):
    import socket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", True)
    monkeypatch.setattr(vpn.config, "PC_PROXY", f"socks5://127.0.0.1:{port}")
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "")
    monkeypatch.setattr(vpn.config, "VPN_URL", "")
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    fp = f"pc-socks-127.0.0.1-{port}"
    client.state.data["blacklist"][fp] = vpn.time.time()  # упал, пока VPN компьютера был выключен
    assert client.enabled and not client.subscription
    asyncio.run(client.refresh_servers(force=True))
    assert list(client.servers) == [fp] and fp not in client.state.data["blacklist"]
    listener.close()  # VPN на компьютере выключили
    asyncio.run(client.refresh_servers())
    assert client.servers == {}


def test_direct_mode_checks_pc_vpn_as_soon_as_it_appears(monkeypatch, tmp_path):
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    client.started = True
    probed = []
    server = vpn.pc_server("socks", "host.docker.internal", 10808)

    async def appeared():
        client.pc_found = (server.fingerprint,)
        client.servers = {server.fingerprint: server}
        return True

    async def probe(servers):
        probed.append([s.fingerprint for s in servers])
        return {}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", False)
    monkeypatch.setattr(client, "refresh_pc_proxies", appeared)
    monkeypatch.setattr(client, "refresh_servers", nothing)
    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "activate_direct", nothing)
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    asyncio.run(client.recheck(full=False))  # лёгкая проверка в режиме «напрямую»
    assert probed and probed[0] == [server.fingerprint]  # включённый VPN компьютера проверен сразу


def test_auto_pc_vpn_not_found_is_not_an_outage(monkeypatch):
    from cogs.ops import Ops
    from cogs.vpn_admin import status_embed
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "")
    monkeypatch.setattr(vpn.config, "VPN_URL", "")
    monkeypatch.setattr(vpn.config, "PC_PROXY", "auto")
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", True)
    client = vpn.VPN()
    assert client.enabled and not client.required
    status = client.status()
    monkeypatch.setattr("cogs.ops.VPN_CLIENT", client)
    # Автопоиск VPN компьютера ничего не нашёл — это обычный интернет, а не «VPN не работает».
    assert not Ops.vpn_broken(object())
    assert "не настроен" in status_embed(status).description
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "https://example.invalid/sub")
    assert client.required and Ops.vpn_broken(object())  # подписка задана, а сервера нет — тревога


def test_subscription_refresh_keeps_last_usable_feed_alongside_static_keys(monkeypatch, caplog):
    from unittest.mock import AsyncMock, MagicMock
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "https://feed.invalid/sub")
    monkeypatch.setattr(vpn.config, "VPN_URL", TROJAN)
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", False)
    reply = MagicMock(status=200)
    reply.text = AsyncMock(return_value=REALITY)
    session = MagicMock()
    session.return_value.__aenter__.return_value = MagicMock()
    session.return_value.__aenter__.return_value.get.return_value.__aenter__.return_value = reply
    monkeypatch.setattr(vpn.aiohttp, "ClientSession", session)
    client = vpn.VPN()

    def names():
        asyncio.run(client.refresh_servers(force=True))
        return {server.name for server in client.servers.values()}

    assert names() == {"Poland", "🇩🇪 Germany"}
    monkeypatch.setattr(vpn.config, "VPN_URL", GRPC)
    reply.status = 503
    assert names() == {"Sweden", "🇩🇪 Germany"}
    reply.status = 200
    caplog.set_level("INFO", logger="scrimbot.vpn")
    reply.text.return_value = '{"type":"secret-feed-token"}'
    assert names() == {"Sweden", "🇩🇪 Germany"}
    assert "secret-feed-token" not in caplog.text
    for body in ("temporary maintenance", '{"outbounds":7}', '{"type":"trojan","tls":42}', "vmess://W10="):
        reply.text.return_value = body
        assert names() == {"Sweden", "🇩🇪 Germany"}
    reply.text.return_value = XHTTP
    assert names() == {"Sweden", "Finland XHTTP"}


def test_exhausted_subscription_refetches_before_normal_cache_expiry(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    monkeypatch.setattr(vpn.config, "VPN_SUBSCRIPTION", "https://feed.invalid/sub")
    monkeypatch.setattr(vpn.config, "VPN_URL", "")
    monkeypatch.setattr(vpn.config, "PC_PROXY_ENABLED", False)
    now = [1_000_000.]
    monkeypatch.setattr(vpn.time, "time", lambda: now[0])
    reply = MagicMock(status=200)
    reply.text = AsyncMock(return_value=REALITY)
    session = MagicMock()
    session.return_value.__aenter__.return_value = MagicMock()
    session.return_value.__aenter__.return_value.get.return_value.__aenter__.return_value = reply
    monkeypatch.setattr(vpn.aiohttp, "ClientSession", session)
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    asyncio.run(client.refresh_servers())
    client.direct_failures = 1
    reply.text.return_value = XHTTP
    now[0] += 1
    asyncio.run(client.refresh_servers())
    assert {s.name for s in client.servers.values()} == {"🇩🇪 Germany"}
    now[0] += 600
    assert client.full_check_hours() <= 600 / 3600
    asyncio.run(client.refresh_servers())
    assert {s.name for s in client.servers.values()} == {"Finland XHTTP"}


def test_auto_pc_proxy_is_used_only_after_explicit_routes_fail(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from runpy import run_path
    monkeypatch.setenv("VPN_SUBSCRIPTION", "")
    monkeypatch.setenv("VPN_URL", TROJAN)
    monkeypatch.setenv("PC_PROXY", "auto")
    settings = run_path(vpn.config.__file__)
    for name in ("VPN_URL", "VPN_SUBSCRIPTION", "PC_PROXY", "PC_PROXY_ENABLED"):
        monkeypatch.setattr(vpn.config, name, settings[name])
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", False)
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    pc = vpn.pc_server("socks", "host.docker.internal", 10808)
    discovery = AsyncMock(return_value=[pc])
    monkeypatch.setattr(vpn, "find_pc_proxies", discovery)
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))
    primary_ok = True

    async def probe(servers):
        return {s.fingerprint: result(s.fingerprint, 10, ok=(s == pc or primary_ok)) for s in servers}

    monkeypatch.setattr(client, "probe", probe)
    asyncio.run(client.recheck())
    assert client.current.fingerprint == links.parse_link(TROJAN).fingerprint
    assert discovery.await_count == 0
    primary_ok = False
    asyncio.run(client.recheck())
    assert client.current and client.current.fingerprint == pc.fingerprint
    assert client.full_check_hours() <= 600 / 3600
    primary_ok = True
    asyncio.run(client.recheck())
    assert client.current.fingerprint == links.parse_link(TROJAN).fingerprint
    assert client.full_check_hours() == vpn.config.VPN_FULL_CHECK_HOURS


def test_unopened_xray_port_rejects_activation_and_stops_child(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    client = vpn.VPN()
    child = MagicMock(returncode=None)
    child.wait = AsyncMock(return_value=0)
    monkeypatch.setattr(vpn, "xray_accepts", AsyncMock(return_value=True))
    monkeypatch.setattr(vpn, "_write_config", lambda *_: tmp_path / "xray.json")
    monkeypatch.setattr(vpn.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    monkeypatch.setattr(vpn, "_ports_open", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "_pipe_logs", AsyncMock())
    assert not asyncio.run(client._run_main(vpn.direct_config(10809)))
    assert not client.ready
    child.terminate.assert_called_once()


def test_failed_activation_tries_next_working_server(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    fast, mid, slow = (links.parse_link(url) for url in (TROJAN, GRPC, REALITY))
    client.servers = {s.fingerprint: s for s in (fast, mid, slow)}
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", True)
    asked = []
    async def answers(candidate):
        asked.append(candidate.fingerprint)
        return None

    monkeypatch.setattr(client, "gemini_answers", answers)
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "probe", AsyncMock(return_value={
        fast.fingerprint: result(fast.fingerprint, 10), mid.fingerprint: result(mid.fingerprint, 50),
        slow.fingerprint: result(slow.fingerprint, 500),
    }))
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(side_effect=[False, False, True]))
    asyncio.run(client.recheck())
    assert client.current and client.current.fingerprint == slow.fingerprint
    assert asked == [fast.fingerprint, mid.fingerprint, slow.fingerprint]


def test_unconfirmed_gemini_fallback_does_not_outrank_working_candidates(monkeypatch, tmp_path):
    client, asked = _gemini_client(monkeypatch, tmp_path, {"a": False, "b": None, "c": True})
    monkeypatch.setattr(vpn, "GEMINI_CHECK_TRIES", 2)
    results = {fp: result(fp, latency) for fp, latency in (("a", 10), ("b", 20), ("c", 40))}
    choice = asyncio.run(client._choose_with_gemini(None, results, 1000.))
    assert asked == ["a", "b"]
    # Общий трафик может идти через лучший оставшийся сервер, но у Gemini ещё нет подтверждения.
    assert choice.fingerprint == "b" and choice.ok
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    client.current = choice
    assert not client.gemini_ready
    results = {"c": result("c", 40)}
    client.current = asyncio.run(client._choose_with_gemini(None, results, 1000.))
    assert client.gemini_ready
    client.started = True
    client.report_failure(region=True)
    assert not client.gemini_ready


def test_matching_fingerprint_restarts_when_probe_requires_new_fragment(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    server = links.parse_link(REALITY)
    client.servers[server.fingerprint] = server
    client.current = result(server.fingerprint, 10)
    choice = result(server.fingerprint, 10)
    choice.fragment = True
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", False)
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    monkeypatch.setattr(client, "_current_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "probe", AsyncMock(return_value={server.fingerprint: choice}))
    activated = []
    async def run_with_db(build):
        activated.append(build(None)["outbounds"][0]["streamSettings"]["sockopt"]["dialerProxy"])
        return True

    monkeypatch.setattr(client, "_run_with_db", run_with_db)
    asyncio.run(client.recheck())
    assert activated == ["fragment"] and client.current.fragment


def test_quick_replacement_expands_to_remaining_and_recently_failed_nodes(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    first, second, recover = (links.parse_link(url) for url in (TROJAN, GRPC, REALITY))
    client.servers = {s.fingerprint: s for s in (first, second, recover)}
    client.current = result("previous", 1)
    client.state.data["blacklist"][recover.fingerprint] = vpn.time.time()
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "_current_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(vpn.config, "VPN_CHECK_GEMINI", True)
    monkeypatch.setattr(vpn, "quick_sample", lambda candidates, good, **kwargs: candidates[:1])
    probed = []

    async def probe(batch):
        probed.extend(s.fingerprint for s in batch)
        return {s.fingerprint: result(s.fingerprint, 5) for s in batch}

    async def answers(route):
        return route.fingerprint != first.fingerprint

    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "gemini_answers", answers)
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(side_effect=[False, True]))
    asyncio.run(client.recheck(full=False))
    assert client.current and client.current.fingerprint == recover.fingerprint
    assert probed == [first.fingerprint, second.fingerprint, recover.fingerprint]


def test_ineligible_transport_change_does_not_relabel_the_live_route(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    client = vpn.VPN()
    client.state = vpn.VpnState(tmp_path / "vpn.json")
    client.state.load()
    server = links.parse_link(REALITY)
    client.servers[server.fingerprint] = server
    client.current = result(server.fingerprint, 10)
    different = result(server.fingerprint, 20, "RU")
    different.fragment = True
    monkeypatch.setattr(vpn.config, "VPN_EXCLUDE_COUNTRIES", ["RU"])
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    monkeypatch.setattr(client, "_current_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "probe", AsyncMock(return_value={server.fingerprint: different}))
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))
    asyncio.run(client.recheck())
    assert client.current is None and not client.gemini_ready


def test_full_checks_prepare_two_private_standbys_and_failover_rechecks_them(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    primary, reserve, second, newcomer = [links.parse_link(url).fingerprint for url in (TROJAN, GRPC, SS, REALITY)]
    verdicts = dict.fromkeys((primary, reserve, second, newcomer), True)
    client, asked = _gemini_client(monkeypatch, tmp_path, verdicts)
    client.servers = {s.fingerprint: s for s in map(links.parse_link, (TROJAN, GRPC, SS, REALITY))}
    latency = {primary: 10, reserve: 500, second: 600, newcomer: 700}
    async def probe(batch):
        return {s.fingerprint: result(s.fingerprint, latency[s.fingerprint]) for s in batch}

    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "_current_alive", AsyncMock(return_value=True))
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    monkeypatch.setattr(vpn, "GEMINI_CHECK_TRIES", 2)
    for backup in (reserve, second):
        asked.clear()
        asyncio.run(client.recheck())
        assert client.current.fingerprint == primary
        assert asked == [primary, backup]
    saved = json.loads((tmp_path / "vpn.json").read_text())["standbys"]
    assert set(saved) == {reserve, second} and all(isinstance(at, (int, float)) for at in saved.values())

    client.started = True
    client.report_failure(connection=True)
    latency[newcomer] = 1
    verdicts[reserve] = False
    asked.clear()
    asyncio.run(client.recheck(full=False))
    assert client.current.fingerprint == second and client.gemini_ready
    assert asked == [reserve, second]
    assert reserve in client.state.data["blacklist"] and reserve not in client.state.data["standbys"]

    asked.clear()
    asyncio.run(client.recheck(full=True))
    assert client.current.fingerprint == newcomer
    assert len(asked) <= 2


def test_expired_or_inconclusive_standby_does_not_skip_fresh_confirmation(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    servers = list(map(links.parse_link, (TROJAN, GRPC, REALITY)))
    old, backup, fast = [s.fingerprint for s in servers]
    client, asked = _gemini_client(monkeypatch, tmp_path, {backup: None, fast: True})
    client.servers = {s.fingerprint: s for s in servers}
    client.started = True
    now = vpn.time.time()
    latency = {old: 10, backup: 600, fast: 20}
    async def probe(batch):
        return {s.fingerprint: result(s.fingerprint, latency[s.fingerprint]) for s in batch}

    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    for age, expected in [(0, [backup, fast]), (24 * 3600, [fast])]:
        client.current = result(old, 10)
        client.state.data["standbys"] = {backup: now - age}
        client.report_failure(connection=True)
        asked.clear()
        asyncio.run(client.recheck(full=False))
        assert asked == expected
        assert client.current.fingerprint == fast and client.gemini_ready
        assert backup not in client.state.data["standbys"]


def test_slow_confirmed_standby_makes_the_first_quick_sample():
    servers = [links.parse_link(f"trojan://p{i}@s{i}.example.com:443#S{i}") for i in range(60)]
    good = {server.fingerprint: 100 + i for i, server in enumerate(servers)}
    sample = vpn.quick_sample(servers, good, standbys=(servers[-1].fingerprint,))
    assert servers[-1] in sample and len(sample) <= vpn.QUICK_CHECK_SIZE


def test_standby_check_keeps_a_concurrent_report_from_the_active_route(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    primary, backup = map(links.parse_link, (TROJAN, REALITY))
    client, _ = _gemini_client(monkeypatch, tmp_path, {})
    client.started = True
    client.servers = {s.fingerprint: s for s in (primary, backup)}
    async def answers(candidate):
        if candidate.fingerprint == backup.fingerprint:
            client.report_failure(connection=True)
        return True

    monkeypatch.setattr(client, "gemini_answers", answers)
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "probe", AsyncMock(return_value={
        primary.fingerprint: result(primary.fingerprint, 10), backup.fingerprint: result(backup.fingerprint, 100)
    }))
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))
    monkeypatch.setattr(type(client), "ready", property(lambda self: True))
    asyncio.run(client.recheck())
    assert primary.fingerprint in client.state.blacklisted(vpn.time.time())
    assert backup.fingerprint in client.state.data["standbys"] and not client.gemini_ready


@pytest.mark.parametrize("country", [None, "RU", "NL"])
def test_router_drops_stale_route_while_replacement_or_confirmation_is_pending(monkeypatch, tmp_path, country):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import llm

    server = links.parse_link(REALITY)
    client, _ = _gemini_client(monkeypatch, tmp_path, {})
    client.servers[server.fingerprint] = server
    client.current = result(server.fingerprint, 10, "DE")
    client.current.gemini_confirmed = True
    client.process = SimpleNamespace(returncode=None)
    monkeypatch.setattr(llm, "VPN_CLIENT", client)
    monkeypatch.setattr(vpn.config, "LLM_VPN_ONLY", ["gemini"])
    monkeypatch.setattr(vpn.config, "VPN_PROXY_URL", "http://127.0.0.1:10809")
    provider = llm.Provider("gemini", "https://example.invalid", "key", "model", proxy=vpn.config.VPN_PROXY_URL)
    observed = result(server.fingerprint, 20, country, ok=country is not None)
    monkeypatch.setattr(client, "_probe_one", AsyncMock(return_value=observed))
    monkeypatch.setattr(client, "refresh_servers", AsyncMock())
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))

    async def check():
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause(*_):
            entered.set()
            await release.wait()
            return True if country == "NL" else {}

        monkeypatch.setattr(client, "gemini_answers" if country == "NL" else "probe", pause)
        assert not llm._vpn_unavailable(provider)
        task = asyncio.create_task(client.recheck(full=False))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert llm._vpn_unavailable(provider) and not client.current.gemini_confirmed
            assert not client.current.ok and llm.proxy_for(provider) is None
        finally:
            release.set()
            await task

    asyncio.run(check())


@pytest.mark.parametrize("switch_during", ["health", "gemini"])
def test_light_check_cannot_overwrite_newer_activation(monkeypatch, tmp_path, switch_during):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    server, newer = map(links.parse_link, (REALITY, TROJAN))
    client, _ = _gemini_client(monkeypatch, tmp_path, {})
    client.servers = {s.fingerprint: s for s in (server, newer)}
    client.current = result(server.fingerprint, 10, "DE")
    client.current.gemini_confirmed = True
    client.process = SimpleNamespace(returncode=None)
    replacement = result(newer.fingerprint, 5, "FI")
    replacement.gemini_confirmed = True
    monkeypatch.setattr(client, "_run_with_db", AsyncMock(return_value=True))

    async def probe(*_):
        if switch_during == "health":
            await client.activate(replacement)
        return result(server.fingerprint, 10, "NL")

    async def confirm(_):
        if switch_during == "gemini":
            await client.activate(replacement)
        return True

    monkeypatch.setattr(client, "_probe_one", probe)
    monkeypatch.setattr(client, "gemini_answers", confirm)
    asyncio.run(client._current_alive())
    assert client.current is replacement and client.gemini_ready
    assert client.state.selected["fingerprint"] == newer.fingerprint
