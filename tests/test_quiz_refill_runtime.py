import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import discord

import quiz
from cogs import quiz as game
from storage import JsonStore


def fixture(tmp_path):
    guild = SimpleNamespace(id=1)
    bot = SimpleNamespace(guilds=[guild], wait_until_ready=AsyncMock(), get_cog=lambda name: None)
    cog = game.Quiz(bot)
    cog.store = JsonStore(tmp_path / "quiz.json")
    cog.store.load()
    return cog, guild


def test_reservation_precedes_discord_and_survives_ambiguous_delivery(tmp_path):
    cog, guild = fixture(tmp_path)
    cards = quiz.LOCAL_QUESTIONS["science"]
    older = [f"science:retired{i}" for i in range(250)]
    cog._guild(guild.id)["recent"] = older + [q.history_key for q in cards[:-1]]
    disk = JsonStore(cog.store.path)

    async def send(**kwargs):
        stored = disk.load()["1"]["recent"]
        assert stored == older + [q.history_key for q in cards]
        raise TimeoutError("delivery unknown")

    async def run():
        channel = SimpleNamespace(id=42, guild=guild, send=send)
        assert not await cog.ask(channel, "science")
        restored, _ = fixture(tmp_path)
        channel.send = AsyncMock()
        assert not await restored.ask(channel, "science")
        channel.send.assert_not_awaited()
        assert await restored.ask(channel, "mixed")
        assert restored.active[42].question.topic != "science"
        await restored.cog_unload()

    asyncio.run(run())


def test_two_channels_share_the_last_card_while_another_guild_can_play_it(tmp_path):
    cog, guild = fixture(tmp_path)
    history = [q.history_key for q in quiz.LOCAL_QUESTIONS["games"][:-1]]
    cog._guild(guild.id)["recent"] = history.copy()
    cog._guild(2)["recent"] = history.copy()

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def send(**kwargs):
            started.set()
            await release.wait()

        first = SimpleNamespace(id=10, guild=guild, send=send)
        second = SimpleNamespace(id=11, guild=guild, send=AsyncMock())
        other = SimpleNamespace(id=12, guild=SimpleNamespace(id=2), send=AsyncMock())
        pending = asyncio.create_task(cog.ask(first, "games"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert not await cog.ask(second, "games")
            second.send.assert_not_awaited()
            assert await cog.ask(other, "games")
        finally:
            release.set()
            await pending
            await cog.cog_unload()

    asyncio.run(run())


def test_exhausted_manual_topic_explains_and_releases_cooldown(tmp_path):
    cog, guild = fixture(tmp_path)
    cog._guild(1)["recent"] = [q.history_key for q in quiz.LOCAL_QUESTIONS["games"]]
    channel = SimpleNamespace(id=42, guild=guild, send=AsyncMock())
    interaction = SimpleNamespace(channel=channel, channel_id=42, response=SimpleNamespace(send_message=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    asyncio.run(game.Quiz.quiz_now.callback(cog, interaction, topic="games"))
    assert "Игры" in interaction.followup.send.await_args.args[0]
    assert 42 not in cog.last_manual
    channel.send.assert_not_awaited()


def test_budget_is_persisted_before_each_attempt_and_resets_at_utc_midnight(tmp_path, monkeypatch):
    cog, _ = fixture(tmp_path)
    monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", 2)

    async def run():
        assert await cog.reserve_attempt()
        restored, _ = fixture(tmp_path)
        assert await restored.reserve_attempt()
        assert not await restored.reserve_attempt()
        budget = json.loads(cog.store.path.read_text())["_refill"]["budget"]
        assert budget["used"] == 2
        restored.store.data["_refill"]["budget"]["day"] = "2001-01-01"
        assert await restored.reserve_attempt()
        monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", 0)
        assert not await restored.reserve_attempt()

    asyncio.run(run())


def test_refill_considers_all_active_guilds_and_rotates_after_failed_generation(tmp_path, monkeypatch):
    cog, first = fixture(tmp_path)
    second, inactive = SimpleNamespace(id=2), SimpleNamespace(id=3)
    cog.bot.guilds = [first, second, inactive]
    for guild, topic in [(first, "science"), (second, "games"), (inactive, "culture")]:
        data = cog._guild(guild.id)
        data["recent"] = [q.history_key for q in quiz.LOCAL_QUESTIONS[topic]]
        data["last_at"] = 0 if guild is inactive else time.time()
    cog.bot.get_cog = lambda name: SimpleNamespace(client=SimpleNamespace(enabled=True))
    docs = []

    async def source(session, topic, cursor, seen_urls):
        assert quiz.LOCAL_QUESTIONS[topic][0].source[1] in seen_urls
        docs.append((topic, cursor))
        return SimpleNamespace(url="https://example.org/" + topic, text="Проверенный материал"), "next-" + topic

    async def draft(topic, document, existing, complete):
        if topic == "science":
            raise TimeoutError("provider unavailable")
        return {"answer": "Совершенно другой ответ"}

    async def review(topic, document, saved_draft, existing, complete):
        return replace(quiz.LOCAL_QUESTIONS[topic][0], answer="Совершенно другой ответ", aliases=(),
                       text="Какой сложный вопрос мы только что сочинили?", explanation="Другая проверенная история.",
                       source=("Новая справка", document.url))

    monkeypatch.setattr(game.quiz_sources, "next_document", source)
    monkeypatch.setattr(game.quiz_refill, "make_draft", draft)
    monkeypatch.setattr(game.quiz_refill, "review_draft", review)

    async def run():
        await cog._refill_pass()
        await cog._refill_pass()
        await cog._refill_pass()
        assert docs == [("science", None), ("games", None), ("science", None)]
        state = cog.store.data["_refill"]
        assert state["cursors"] == {"games": "next-games"}
        assert len(state["cards"]) == 1
        restored, _ = fixture(tmp_path)
        q = await restored.make_question("games", cog._guild(2)["recent"])
        assert q and q.answer == "Совершенно другой ответ"
        assert q not in quiz.LOCAL_QUESTIONS["games"]

    asyncio.run(run())


def test_manual_only_worker_waits_for_readiness_and_cancels_source_on_unload(tmp_path, monkeypatch):
    cog, _ = fixture(tmp_path)
    cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["lol"]])
    monkeypatch.setattr(game.config, "QUIZ_MINUTES", 0)
    monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", 12)

    async def run():
        await cog.store.save()
        ready, started = asyncio.Event(), asyncio.Event()
        cog.bot.wait_until_ready = ready.wait
        cog.bot.get_cog = lambda name: SimpleNamespace(client=SimpleNamespace(enabled=True))

        async def source(*args):
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(game.quiz_sources, "next_document", source)
        await cog.cog_load()
        task = cog.refill_loop.get_task()
        try:
            await asyncio.sleep(0)
            assert task and not task.done() and not started.is_set()
            assert not cog.loop.is_running()
            ready.set()
            await asyncio.wait_for(started.wait(), 2)
        finally:
            await cog.cog_unload()
        assert task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["disabled", "budget", "stock", "no_chat"])
def test_source_http_is_skipped_when_generation_cannot_run(tmp_path, monkeypatch, reason):
    cog, _ = fixture(tmp_path)
    if reason != "stock":
        cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["science"]])
    client = SimpleNamespace(enabled=True)
    cog.bot.get_cog = lambda name: None if reason == "no_chat" else SimpleNamespace(client=client)
    limit = 0 if reason == "disabled" else 1
    monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", limit)
    source = AsyncMock()
    monkeypatch.setattr(game.quiz_sources, "next_document", source)

    async def run():
        if reason == "budget":
            assert await cog.reserve_attempt()
        await cog._refill_pass()
        source.assert_not_awaited()

    asyncio.run(run())


def test_generation_cannot_insert_duplicate_committed_while_editor_was_running(tmp_path, monkeypatch):
    from dataclasses import asdict

    cog, _ = fixture(tmp_path)
    cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["games"]])
    doc = SimpleNamespace(url="https://example.org/new", text="Материал для проверки")
    candidate = replace(quiz.LOCAL_QUESTIONS["games"][0], answer="Другой ответ", aliases=(),
                        text="Описание другого факта?", explanation="Обоснование другого факта.",
                        source=("Источник", doc.url))
    client = SimpleNamespace(enabled=True, complete=AsyncMock(return_value=SimpleNamespace(text="черновик")))
    cog.bot.get_cog = lambda name: SimpleNamespace(client=client)
    monkeypatch.setattr(game.quiz_sources, "next_document", AsyncMock(return_value=(doc, "next")))

    async def review(topic, document, saved_draft, existing, complete):
        assert await complete("system", "prompt") == "черновик"
        # Другой принятый вопрос по этой же статье появился после получения снимка каталога.
        concurrent = replace(candidate, text="Иное условие", answer="Сосед", explanation="Иное объяснение.")
        cog.store.data["_refill"]["cards"] = [asdict(concurrent)]
        return candidate

    monkeypatch.setattr(game.quiz_refill, "make_draft", AsyncMock(return_value={"answer": "Другой ответ"}))
    monkeypatch.setattr(game.quiz_refill, "review_draft", review)
    asyncio.run(cog._refill_pass())
    assert [q.answer for q in cog._extra_cards()] == ["Сосед"]
    client.complete.assert_awaited_once_with("system", "prompt", economy=True, reserve_attempt=cog.reserve_attempt)


@pytest.mark.parametrize("operation", ["budget", "rotation", "card"])
def test_cancelling_caller_during_shared_commit_does_not_invalidate_backend(tmp_path, monkeypatch, operation):
    import storage

    cog, _ = fixture(tmp_path)
    cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["games"]])
    cog.bot.get_cog = lambda name: SimpleNamespace(client=SimpleNamespace(enabled=True))
    monkeypatch.setattr(game.quiz_sources, "next_document", AsyncMock(return_value=(None, "next")))

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        committed = []
        invalidations = []

        async def arun(_, entries):
            if operation != "card" or committed:
                entered.set()
                await release.wait()
            committed.append(entries)

        backend = SimpleNamespace(handles=lambda path: True, _check_stopped=lambda: None,
                                  invalidate=lambda: invalidations.append(1), arun=arun)
        monkeypatch.setattr(storage, "_SHARED", backend)
        task = asyncio.create_task(cog.reserve_attempt() if operation == "budget" else cog._refill_pass())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert invalidations == []
        assert committed[-1]["quiz.json"]["_refill"] == cog.store.data["_refill"]

    asyncio.run(run())


def test_failed_cursor_write_leaves_worker_available_for_a_later_pass(tmp_path, monkeypatch):
    import storage

    cog, _ = fixture(tmp_path)
    cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["games"]])
    cog.bot.get_cog = lambda name: SimpleNamespace(client=SimpleNamespace(enabled=True))
    real_write = storage._write_json
    failing = True

    def write(path, data):
        nonlocal failing
        if failing:
            failing = False
            raise OSError("write failed")
        real_write(path, data)

    monkeypatch.setattr(storage, "_write_json", write)
    source = AsyncMock(return_value=(None, "next"))
    monkeypatch.setattr(game.quiz_sources, "next_document", source)

    async def run():
        await cog._refill_pass()
        source.assert_not_awaited()
        await cog._refill_pass()
        assert cog.store.data["_refill"]["cursors"]["games"] == "next"

    asyncio.run(run())


def test_real_shared_write_error_still_fences_backend_and_rejects_reservation(tmp_path, monkeypatch):
    import storage

    cog, _ = fixture(tmp_path)
    fenced = []
    backend = SimpleNamespace(handles=lambda path: True, _check_stopped=lambda: None,
                              invalidate=lambda: fenced.append(True), arun=AsyncMock(side_effect=OSError("database")))
    monkeypatch.setattr(storage, "_SHARED", backend)
    with pytest.raises(OSError, match="database"):
        asyncio.run(cog.reserve_attempt())
    assert fenced == [True]
    assert "_refill" not in cog.store.data


@pytest.mark.parametrize("error", [discord.Forbidden, discord.NotFound])
def test_definitive_discord_rejection_restores_only_that_question(tmp_path, error):
    cog, guild = fixture(tmp_path)
    history = [q.history_key for q in quiz.LOCAL_QUESTIONS["science"][:-2]]
    cog._guild(1).update(last_at=123, recent=history.copy())

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def rejected(**kwargs):
            entered.set()
            await release.wait()
            raise error(SimpleNamespace(status=403, reason="refused"), "refused")

        bad = SimpleNamespace(id=1, guild=guild, send=rejected)
        good = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
        first = asyncio.create_task(cog.ask(bad, "science"))
        await asyncio.wait_for(entered.wait(), 2)
        assert await cog.ask(good, "science")
        accepted = cog.active[2].question.history_key
        last_at = cog._guild(1)["last_at"]
        release.set()
        assert not await first
        restored, _ = fixture(tmp_path)
        assert restored._guild(1)["recent"] == history + [accepted]
        assert restored._guild(1)["last_at"] == last_at > 123
        assert await restored.ask(good, "science")
        await restored.cog_unload()
        await cog.cog_unload()

    asyncio.run(run())


@pytest.mark.parametrize("resume", ["ok", "temporarily_unavailable", "review_unavailable", "changed", "expired", "gone"])
def test_one_request_per_day_reviews_saved_draft_after_restart(tmp_path, monkeypatch, resume):
    from test_quiz_refill_editor import DOC, DRAFT, PASS

    cog, _ = fixture(tmp_path)
    cog._guild(1).update(last_at=time.time(), recent=[q.history_key for q in quiz.LOCAL_QUESTIONS["culture"]])
    monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", 1)
    clock = [datetime.now(timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(game, "datetime", Clock)
    phases = []

    async def complete(system, user, *, economy, reserve_attempt):
        assert await reserve_attempt()
        data = json.loads(user)
        review = "puzzle" in data
        phases.append("review" if review else "draft")
        if review and resume == "review_unavailable" and phases.count("review") == 1:
            raise TimeoutError("provider unavailable")
        return SimpleNamespace(text=json.dumps(PASS if review else DRAFT, ensure_ascii=False))

    chat = SimpleNamespace(client=SimpleNamespace(enabled=True, complete=complete))
    cog.bot.get_cog = lambda name: chat
    discovery = AsyncMock(return_value=(DOC, "next"))
    monkeypatch.setattr(game.quiz_sources, "next_document", discovery)
    read = AsyncMock(return_value=DOC)
    monkeypatch.setattr(game.quiz_sources, "read_document", read)

    async def run():
        await cog._refill_pass()
        assert phases == ["draft"]
        restored, _ = fixture(tmp_path)
        state = restored.store.data["_refill"]
        assert state["pending"]["culture"]["draft"] == DRAFT
        assert DOC.text not in restored.store.path.read_text(encoding="utf-8")
        assert not state.get("cards")
        restored.bot.get_cog = lambda name: chat
        await restored._refill_pass()
        read.assert_not_awaited()
        clock[0] += timedelta(days=1)
        if resume == "changed":
            read.return_value = SimpleNamespace(**{**vars(DOC), "text": DOC.text + " Revised."})
        elif resume == "temporarily_unavailable":
            read.return_value = None
            await restored._refill_pass()
            assert phases == ["draft"] and state["pending"]["culture"]["draft"] == DRAFT
            state["pending"]["culture"]["retry_at"] = 0
            read.return_value = DOC
        elif resume == "expired":
            state["pending"]["culture"]["created_at"] = 0
        elif resume == "gone":
            read.side_effect = game.quiz_sources.PageGone()
        await restored._refill_pass()
        if resume == "review_unavailable":
            assert phases == ["draft", "review"] and state["pending"]["culture"]["draft"] == DRAFT
            assert not state.get("cards")
            clock[0] += timedelta(days=1)
            state["pending"]["culture"]["retry_at"] = 0
            await restored._refill_pass()
        if resume in ("changed", "expired", "gone"):
            assert phases == ["draft"]
            assert not state.get("cards")
        else:
            assert phases == ["draft", "review"] + (["review"] if resume == "review_unavailable" else [])
            assert restored._extra_cards()[0].answer == DRAFT["answer"]
        discovery.assert_awaited_once()
        assert "culture" not in state["pending"]
        assert state["cursors"]["culture"] == "next"

    asyncio.run(run())
