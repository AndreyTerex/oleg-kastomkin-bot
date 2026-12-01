import asyncio
import json

import pytest

import config
import health
import llm
from health import HealthLog
from llm import LLMClient, LLMUnavailable, Provider, Reply


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_log(tmp_path=None):
    clock = Clock()
    return HealthLog(tmp_path / health.HEALTH_FILE if tmp_path else None, clock=clock), clock


def test_counts_replies_failures_and_expired_for_last_day():
    log, clock = make_log()
    log.llm_failure("истекло время ожидания ответа")
    log.llm_failure("все модели на лимите")
    log.llm_reply("gemini/flash")
    log.llm_reply("gemini/flash")
    log.llm_reply("groq/oss")
    log.count("chat_fail")
    log.count("expired:button")
    log.count("expired:command")
    summary = log.summary()
    assert summary.replies == {"gemini/flash": 2, "groq/oss": 1}
    assert summary.failures == {"timeout": 1, "limit": 1}
    assert summary.chat_failures == 1
    assert summary.expired == {"button": 1, "command": 1}
    # Через двое суток старое выпадает из окна.
    clock.now += 2 * 86400
    later = log.summary()
    assert later.reply_total == 0 and later.failure_total == 0 and not later.troubled()


def test_llm_outage_opens_after_two_failures_and_closes_on_reply():
    log, clock = make_log()
    log.llm_failure("сеть")
    assert log.ongoing("llm") is None  # одна неудача — ещё не сбой
    start = clock.now
    clock.now += 30
    log.llm_failure("сеть")
    assert log.ongoing("llm") == start
    clock.now += 120
    log.llm_reply("groq/oss")
    stats = log.summary().outages["llm"]
    assert stats.count == 1 and stats.total == pytest.approx(150) and stats.ongoing_since is None


def test_serious_llm_only_while_still_failing():
    log, clock = make_log()
    log.llm_failure("сеть")
    for _ in range(12):
        clock.now += 60
        log.llm_failure("сеть")
    assert [kind for kind, _ in log.serious()] == ["llm"]
    # Больше никто не спрашивал: тревожить не о чем, а через 15 минут сбой закрывается на последнем отказе.
    clock.now += 600
    assert log.serious() == []
    clock.now += 300
    log.sample_llm(False, {})
    assert log.ongoing("llm") is None
    assert log.summary().outages["llm"].total == pytest.approx(12 * 60)


def test_all_blocked_and_daily_limits_are_sampled_once():
    log, clock = make_log()
    until = clock.now + 7200
    log.sample_llm(True, {"gemini/flash": until})
    log.sample_llm(True, {"gemini/flash": until})
    clock.now += 601
    log.sample_llm(True, {"gemini/flash": until})
    summary = log.summary()
    assert [(label, end) for _, label, end in summary.limits] == [("gemini/flash", until)]
    assert [kind for kind, _ in summary.serious] == ["llm"]
    clock.now += 60
    log.sample_llm(False, {})
    assert log.serious() == [] and log.summary().outages["llm"].count == 1


def test_database_outage_counts_duration_and_serious():
    log, clock = make_log()
    log.set_state("database", True, since=clock.now - 700)
    assert [kind for kind, _ in log.serious()] == ["database"]
    clock.now += 100
    log.set_state("database", False)
    stats = log.summary().outages["database"]
    assert stats.count == 1 and stats.total == pytest.approx(800)
    assert log.serious() == []


def test_discord_disconnects_add_up():
    log, clock = make_log()
    for length in (10, 50):
        log.set_state("discord", True)
        clock.now += length
        log.set_state("discord", False)
        clock.now += 1000
    stats = log.summary().outages["discord"]
    assert stats.count == 2 and stats.total == pytest.approx(60) and stats.longest == pytest.approx(50)


def test_survives_restart_and_records_downtime(tmp_path):
    first, clock = make_log(tmp_path)
    first.attach(tmp_path / health.HEALTH_FILE)
    first.llm_reply("gemini/flash")
    first.set_state("database", True, since=clock.now)
    clock.now += 60
    first.save()

    clock.now += 600  # бот был выключен 10 минут
    second = HealthLog(clock=clock)
    second.attach(tmp_path / health.HEALTH_FILE)
    summary = second.summary()
    assert summary.replies == {"gemini/flash": 1}
    assert summary.starts == 2
    bot = summary.outages["bot"]
    assert bot.count == 1 and bot.total == pytest.approx(600)
    # Открытый сбой базы закрыт на последней записи; продолжился после перезапуска — тот же сбой.
    assert second.ongoing("database") is None
    second.set_state("database", True, since=clock.now - 600)
    assert second.summary().outages["database"].count == 1


def test_broken_file_does_not_break_start(tmp_path):
    (tmp_path / health.HEALTH_FILE).write_text("{not json", encoding="utf-8")
    log, _ = make_log(tmp_path)
    log.attach(tmp_path / health.HEALTH_FILE)
    assert log.summary().starts == 1
    json.loads(log.to_json())


def test_hooks_never_raise():
    log = HealthLog(clock=lambda: 1 / 0)
    log.count("x")
    log.llm_reply("m")
    log.llm_failure("x")
    log.set_state("vpn", True)
    log.sample_llm(True, {"a": 1})
    log.event("limit", "a")


def test_texts_are_readable():
    log, clock = make_log()
    log.llm_reply("gemini/flash")
    log.llm_failure("истекло время ожидания ответа")
    log.count("expired:button", 3)
    log.sample_llm(False, {"gemini/flash": clock.now + 3600})
    log.set_state("discord", True)
    clock.now += 125
    log.set_state("discord", False)
    summary = log.summary()
    assert health.verdict(summary).startswith("🟡")
    assert "1 ответ" in health.replies_text(summary) and "не уложились по времени 1" in health.replies_text(summary)
    assert "`gemini/flash`" in health.limits_text(summary)
    assert "Discord: 1 раз, всего 2 мин" in health.outages_text(summary)
    assert health.expired_text(summary).startswith("3 (кнопки 3)")
    daily = health.daily_text(summary)
    assert "Ответов нейросетей: 1" in daily and "/oleg-health" in daily
    assert health.verdict(HealthLog(clock=clock).summary()).startswith("🟢")
    assert health.plural(21, "ответ", "ответа", "ответов") == "21 ответ"
    assert health.plural(12, "ответ", "ответа", "ответов") == "12 ответов"
    assert health.duration_text(3 * 3600 + 5 * 60) == "3 ч 5 мин"


def test_llm_client_reports_replies_and_failures(monkeypatch):
    log, _ = make_log()
    monkeypatch.setattr(health, "HEALTH", log)
    client = LLMClient([Provider("groq", "u", "k", "oss")])

    async def ok(*args, **kwargs):
        return Reply("привет", "groq/oss", 5)

    async def limited(*args, **kwargs):
        raise LLMUnavailable("все модели на лимите")

    async def run():
        monkeypatch.setattr(client, "_complete", ok)
        await client.complete("s", "u")
        monkeypatch.setattr(client, "_complete", limited)
        with pytest.raises(LLMUnavailable):
            await client.complete("s", "u")

    asyncio.run(run())
    summary = log.summary()
    assert summary.replies == {"groq/oss": 1} and summary.failures == {"limit": 1}


def test_llm_client_reports_timeout(monkeypatch):
    log, _ = make_log()
    monkeypatch.setattr(health, "HEALTH", log)
    monkeypatch.setattr(llm.config, "LLM_REPLY_TIMEOUT", 0.01)
    client = LLMClient([Provider("groq", "u", "k", "oss")])

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(client, "_complete", slow)

    async def run():
        with pytest.raises(LLMUnavailable):
            await client.complete("s", "u")

    asyncio.run(run())
    assert log.summary().failures == {"timeout": 1}


# --- cogs/health.py --------------------------------------------------------------------


class FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.edits: list[str] = []

    async def edit(self, content: str) -> None:
        self.edits.append(content)
        self.content = content


class FakeTarget:
    def __init__(self) -> None:
        self.sent: list[FakeMessage] = []

    async def send(self, text: str, **kwargs) -> FakeMessage:
        message = FakeMessage(text)
        self.sent.append(message)
        return message


class FakeApp:
    def __init__(self, owner) -> None:
        self.team = None
        self.owner = owner


class FakeBot:
    def __init__(self) -> None:
        self.owner = FakeTarget()
        self.channel = FakeTarget()
        self.offline_since = None

    async def application_info(self):
        return FakeApp(self.owner)

    def get_channel(self, channel_id):
        return self.channel if channel_id else None

    def get_cog(self, name):
        return None

    def is_ready(self) -> bool:
        return True


def make_cog(monkeypatch):
    from cogs import health as cog_module

    log, clock = make_log()
    monkeypatch.setattr(cog_module, "HEALTH", log)
    monkeypatch.setattr(cog_module, "shared_backend", lambda directory: None)
    bot = FakeBot()
    return cog_module.Health(bot), bot, log, clock


def test_serious_alert_is_sent_once_then_marked_fixed(monkeypatch):
    cog, bot, log, clock = make_cog(monkeypatch)
    monkeypatch.setattr(config, "HEALTH_ALERT_DM", True)
    monkeypatch.setattr(config, "HEALTH_ALERT_USER_ID", 0)

    async def run():
        log.set_state("database", True, since=clock.now - 601)
        await cog.check_serious(clock.now)
        clock.now += 30
        await cog.check_serious(clock.now)
        assert len(bot.owner.sent) == 1 and "общая база недоступна" in bot.owner.sent[0].content
        log.set_state("database", False)
        await cog.check_serious(clock.now)
        assert "Починилось" in bot.owner.sent[0].content
        # Снова сломалось через 10 минут — в течение часа без нового сообщения.
        clock.now += 600
        log.set_state("database", True, since=clock.now - 700)
        await cog.check_serious(clock.now)
        assert len(bot.owner.sent) == 1
        log.set_state("database", False)
        await cog.check_serious(clock.now)
        clock.now += 3600
        log.set_state("database", True, since=clock.now - 700)
        await cog.check_serious(clock.now)
        assert len(bot.owner.sent) == 2

    asyncio.run(run())


def test_serious_alert_goes_to_channel_without_dm(monkeypatch):
    cog, bot, log, clock = make_cog(monkeypatch)
    monkeypatch.setattr(config, "HEALTH_ALERT_DM", False)
    monkeypatch.setattr(config, "HEALTH_CHANNEL_ID", 0)
    monkeypatch.setattr(config, "ALERT_CHANNEL_ID", 42)
    log.set_state("database", True, since=clock.now - 601)
    asyncio.run(cog.check_serious(clock.now))
    assert len(bot.channel.sent) == 1 and not bot.owner.sent


def test_daily_post_is_off_by_default_and_once_per_day(monkeypatch):
    cog, bot, log, clock = make_cog(monkeypatch)
    monkeypatch.setattr(config, "ALERT_CHANNEL_ID", 42)
    monkeypatch.setattr(config, "HEALTH_DAILY_HOUR", -1)
    asyncio.run(cog.daily_if_due())
    assert not bot.channel.sent
    monkeypatch.setattr(config, "HEALTH_DAILY_HOUR", 0)
    asyncio.run(cog.daily_if_due())
    asyncio.run(cog.daily_if_due())
    assert len(bot.channel.sent) == 1 and "Олег за сутки" in bot.channel.sent[0].content


def test_health_embed_shows_sections(monkeypatch):
    cog, bot, log, clock = make_cog(monkeypatch)
    log.llm_reply("gemini/flash")
    embed = cog.health_embed()
    names = [field.name for field in embed.fields]
    assert names[:4] == ["Нейросети", "Суточные лимиты", "Сбои связи", "Не успели ответить"]
    assert "Общая база" in names
    assert "1 ответ" in embed.fields[0].value
