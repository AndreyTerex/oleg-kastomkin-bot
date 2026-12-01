"""Бюджет сильных моделей и переспрос после бракованного ответа (llm.LLMClient)."""
import asyncio
import time
from datetime import datetime

import pytest

import config
import llm
from llm import AMBIENT, DIRECT, REQUEST, LLMClient, Provider
from storage import JsonStore
from tests.test_llm import _FakeResponse, _FakeSession, _ok

FLASH = Provider(name="gemini", url="u", api_key="k", model="gemini-3.6-flash", scarce=True)
FLASH_2 = Provider(name="gemini", url="u", api_key="k", model="gemini-3.8-flash", scarce=True)
LITE = Provider(name="gemini", url="u", api_key="k", model="gemini-3.5-flash-lite")
GROQ = Provider(name="groq", url="u", api_key="k", model="openai/gpt-oss-120b")
WEAK = Provider(name="zai", url="u", api_key="k", model="glm-4.5-flash")


@pytest.fixture(autouse=True)
def ranking(monkeypatch):
    monkeypatch.setattr(config, "LLM_STRONG_MODELS",
                        ["gemini-3.6-flash", "gemini-3.8-flash", "openai/gpt-oss-120b", "gemini-3.5-flash-lite"])
    monkeypatch.setattr(config, "GEMINI_FLASH_DAILY", 20)
    monkeypatch.setattr(config, "GEMINI_LITE_DAILY", 500)
    monkeypatch.setattr(config, "LLM_DIRECT_RESERVE", 0.5)
    monkeypatch.setattr(config, "LLM_REQUEST_RESERVE", 0.8)


def _client(tmp_path, chain, used=None):
    store = JsonStore(tmp_path / "llm_usage.json")
    store.data.update({"day": llm.usage_day(), "counts": dict(used or {})})
    return LLMClient(chain, store)


def _pacific(hour, minute=0):
    return datetime(2026, 12, 1, hour, minute, tzinfo=llm._pacific()).timestamp()


def test_reserve_melts_towards_google_reset():
    just_reset, late = _pacific(0, 5), _pacific(23, 0)
    assert llm.reserve(20, DIRECT, just_reset) == 0
    assert llm.reserve(20, REQUEST, just_reset) == 10  # половину держим для прямых вопросов
    assert llm.reserve(20, AMBIENT, just_reset) == 16
    assert llm.reserve(20, REQUEST, late) == 1  # перед сбросом беречь почти нечего
    assert llm.reserve(20, REQUEST, _pacific(12)) == 5


def test_budget_by_priority(tmp_path, monkeypatch):
    client = _client(tmp_path, [FLASH, LITE, GROQ], {FLASH.label: 12, LITE.label: 90})
    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    # Осталось 8 из 20, а 10 держим для вопросов: обращение и мем Flash не получат, вопрос — получит.
    assert client.budget_allows(FLASH, DIRECT)
    assert not client.budget_allows(FLASH, REQUEST)
    assert not client.budget_allows(FLASH, AMBIENT)
    monkeypatch.setattr(llm, "day_left", lambda now=None: 0.5)
    assert client.budget_allows(FLASH, REQUEST)  # к вечеру резерв меньше
    assert not client.budget_allows(FLASH, AMBIENT)  # «сама встряла» редкие модели не тратит никогда
    # Lite: 410 из 500 осталось — болтовне хватает, пока не тронут резерв в 80 %.
    assert client.budget_allows(LITE, AMBIENT)
    assert client.budget_allows(GROQ, AMBIENT)  # лимит неизвестен — не считаем
    assert client.budget_left(FLASH) == 8 and client.budget_left(GROQ) is None


def test_direct_question_goes_to_strong_models_first_even_after_the_first_is_exhausted(tmp_path):
    # Порядок как у бота: 3.6-flash, затем Lite, затем 3.8-flash. Вечером 3.6 на суточном лимите —
    # раньше отвечала Lite, теперь прямой вопрос получает 3.8-flash.
    client = _client(tmp_path, [FLASH, LITE, FLASH_2, GROQ])
    client._blocked_until[FLASH.label] = time.time() + 3600
    client._blocked_daily[FLASH.label] = True
    client._session = _FakeSession([_ok("сильный ответ")])
    reply = asyncio.run(client.complete("s", "u", priority=DIRECT))
    assert client._session.calls == ["gemini-3.8-flash"] and reply.model == FLASH_2.label
    assert client.last_reply.model == FLASH_2.label and client.last_reply.priority == DIRECT


def test_request_keeps_the_direct_reserve(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    client = _client(tmp_path, [FLASH, LITE], {FLASH.label: 15})
    client._session = _FakeSession([_ok("ответ lite")])
    reply = asyncio.run(client.complete("s", "u"))  # по умолчанию — обращение
    assert client._session.calls == ["gemini-3.5-flash-lite"] and reply.text == "ответ lite"
    # Тот же остаток прямому вопросу доступен.
    client._session = _FakeSession([_ok("ответ flash")])
    assert asyncio.run(client.complete("s", "u", priority=DIRECT)).text == "ответ flash"


def test_rejected_reply_is_reasked_from_a_stronger_model(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    # Обращение: Flash отложена бюджетом, первой отвечает слабая модель — и пишет бред.
    client = _client(tmp_path, [WEAK, LITE, FLASH, GROQ], {FLASH.label: 15})
    client._session = _FakeSession([_ok("бред"), _ok("нормально")])
    reply = asyncio.run(client.complete("s", "u", validate=lambda text: text != "бред"))
    # После брака сначала модели сильнее забракованной — по рейтингу и порядку цепочки, а Flash, отложенная
    # бюджетом обращений, теперь тоже доступна (бюджет на ступень щедрее).
    assert client._session.calls == ["glm-4.5-flash", "gemini-3.5-flash-lite"]
    assert reply.text == "нормально"
    assert client.last_reply.rejected == 1
    assert client.rejections_today(WEAK.label) == 1


def test_rejected_reply_escalates_into_held_strong_model(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    client = _client(tmp_path, [LITE, FLASH, WEAK], {FLASH.label: 15})
    client._session = _FakeSession([_ok("бред"), _ok("умный ответ")])
    reply = asyncio.run(client.complete("s", "u", priority=REQUEST, validate=lambda text: text != "бред"))
    # Lite забракована → сильнее неё только Flash (из резерва прямых вопросов), слабая zai — потом.
    assert client._session.calls == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
    assert reply.model == FLASH.label


def test_ambient_reply_never_escalates_into_scarce_models(tmp_path):
    client = _client(tmp_path, [FLASH, LITE, WEAK])
    client._session = _FakeSession([_ok("бред"), _ok("ок")])
    reply = asyncio.run(client.complete("s", "u", economy=True, validate=lambda text: text != "бред"))
    assert client._session.calls == ["gemini-3.5-flash-lite", "glm-4.5-flash"] and reply.text == "ок"


def test_all_rejected_means_no_reply(tmp_path):
    client = _client(tmp_path, [LITE, WEAK])
    client._session = _FakeSession([_ok("бред"), _ok("бред")])
    with pytest.raises(llm.LLMUnavailable, match="забракован"):
        asyncio.run(client.complete("s", "u", validate=lambda text: False))
    assert client.last_reply is None


def test_reasking_stays_within_the_reply_deadline(tmp_path, monkeypatch):
    """Переспрос не растягивает ответ: общий срок LLM_REPLY_TIMEOUT действует на всю цепочку."""
    monkeypatch.setattr(config, "LLM_REPLY_TIMEOUT", 0.3)
    client = _client(tmp_path, [LITE, WEAK])

    async def slow_ask(provider, *args, **kwargs):
        await asyncio.sleep(0.2)
        return llm._REJECTED

    monkeypatch.setattr(client, "_ask", slow_ask)
    client._session = _FakeSession([])
    started = time.monotonic()
    with pytest.raises(llm.LLMUnavailable, match="время"):
        asyncio.run(client.complete("s", "u"))
    assert time.monotonic() - started < 1.0


def test_status_shows_last_model_and_strong_budget(tmp_path, monkeypatch):
    from cogs.ops import budget_lines, last_reply_text, usage_hint

    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    client = _client(tmp_path, [FLASH, LITE, GROQ], {FLASH.label: 4})
    assert last_reply_text(client) == "с запуска ещё не отвечала"
    client.last_reply = llm.LastReply(FLASH.label, 1_700_000_000, DIRECT, rejected=1)
    assert last_reply_text(client) == "`gemini:gemini-3.6-flash` <t:1700000000:R> · прямой вопрос · до этого забраковала 1"
    assert budget_lines(client) == ["`gemini-3.6-flash` — осталось ~16 из 20, 10 держу для вопросов"]
    assert usage_hint(LITE, 3, rejected=2) == "3/500 сегодня · брак 2"


def test_concurrent_requests_cannot_spend_the_reserved_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    client = _client(tmp_path, [WEAK, LITE, GROQ], {LITE.label: 249})

    async def run():
        ready = asyncio.Event()
        weak_calls = 0

        class WaitForBoth(_FakeResponse):
            async def json(self, **kwargs):
                await ready.wait()
                return await super().json(**kwargs)

        class Session(_FakeSession):
            def post(self, url, **kwargs):
                nonlocal weak_calls
                model = kwargs["json"]["model"]
                self.calls.append(model)
                if model == WEAK.model:
                    weak_calls += 1
                    if weak_calls == 2:
                        ready.set()
                    return WaitForBoth(400, {"error": {"message": "bad request"}})
                return _FakeResponse(*_ok("ответ"))

        client._session = Session([])
        replies = await asyncio.gather(*(client.complete("s", "u") for _ in range(2)))
        assert len(replies) == 2
        assert client._session.calls.count(LITE.model) == 1
        assert client._session.calls.count(GROQ.model) == 1
        assert client.requests_today(LITE.label) == 250

    asyncio.run(run())


@pytest.mark.parametrize("failure", [(503, {}), (200, TimeoutError())], ids=["retry", "route-fallback"])
def test_retries_and_routes_recheck_budget(tmp_path, monkeypatch, failure):
    from dataclasses import replace

    monkeypatch.setattr(llm, "day_left", lambda now=None: 1.0)
    monkeypatch.setattr(llm, "OVERLOAD_RETRY_DELAYS", (0.0,))
    monkeypatch.setattr(config, "LLM_OVERLOAD_RETRIES", 1)
    client = _client(tmp_path, [replace(LITE, proxy="http://proxy.invalid:8123")], {LITE.label: 249})
    client._session = _FakeSession([failure, _ok("резерв потрачен")])
    with pytest.raises(llm.LLMUnavailable):
        asyncio.run(client.complete("s", "u"))
    assert client._session.calls == [LITE.model]
    assert client.requests_today(LITE.label) == 250
