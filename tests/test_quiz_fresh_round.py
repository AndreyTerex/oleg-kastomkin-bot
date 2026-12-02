import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import quiz
from cogs import quiz as game
from test_quiz_refill_runtime import fixture


REQUEST = "e38e6c1a69974967b5a4941685e1fc4b"
URL = "https://factorio.com/blog/post/fff-385"


def setup_round(tmp_path, monkeypatch):
    cog, guild = fixture(tmp_path)
    posted = SimpleNamespace(id=8765, jump_url="https://discord.com/channels/1/42/8765")
    channel = SimpleNamespace(id=42, guild=guild, send=AsyncMock(return_value=posted))
    client = SimpleNamespace(enabled=True, complete=AsyncMock())
    cog.bot.get_cog = lambda name: SimpleNamespace(client=client) if name == "Chat" else None
    cog.bot.get_channel = lambda n: channel if n == 42 else None
    monkeypatch.setattr(game.config, "QUIZ_CHANNEL_ID", 42)
    monkeypatch.setattr(game.config, "QUIZ_REFILL_DAILY_LIMIT", 12)
    marker = tmp_path / "request"
    monkeypatch.setattr(game, "FRESH_ROUND_FILE", marker)
    doc = SimpleNamespace(url=URL, text="Публичная статья издателя.")
    card = replace(quiz.LOCAL_QUESTIONS["games"][0], text="Новый сложный вопрос из двух наблюдений?",
                   answer="новое решение", aliases=(), explanation="Обоснование нового решения.", source=("Wube", URL))
    monkeypatch.setattr(game.quiz_sources, "read_document", AsyncMock(return_value=doc))
    monkeypatch.setattr(game.quiz_refill, "make_draft", AsyncMock(return_value={"answer": card.answer}))
    monkeypatch.setattr(game.quiz_refill, "review_draft", AsyncMock(return_value=card))
    marker.write_text(f"{REQUEST}\ngames\n{URL}\n")
    return cog, channel, card, marker


def test_fresh_round_uses_worker_and_delivers_only_new_card_after_restart(tmp_path, monkeypatch):
    cog, channel, card, marker = setup_round(tmp_path, monkeypatch)

    async def run():
        await cog.poll_fresh_request()
        cog.active[channel.id] = object()
        await cog._refill_pass()
        game.quiz_sources.read_document.assert_awaited_once()
        assert cog._extra_cards() == [card]
        assert not cog._guild(1).get("recent")
        channel.send.assert_not_awaited()
        restored, _ = fixture(tmp_path)
        restored.bot = cog.bot
        marker.write_text(REQUEST)
        await restored.poll_fresh_request()
        await restored._refill_pass()
        embed = channel.send.await_args.kwargs["embed"]
        assert card.text in embed.description
        assert restored.active[42].question == card
        assert restored._guild(1)["recent"] == [card.history_key]
        receipt = restored.store.data["_refill"]["fresh_rounds"][REQUEST]
        assert receipt["status"] == "sent" and receipt["message_id"] == 8765
        await restored.cog_unload()
        marker.write_text(REQUEST)
        await restored.poll_fresh_request()
        await restored._refill_pass()
        assert channel.send.await_count == 1
        assert game.quiz_refill.review_draft.await_count == 1

    asyncio.run(run())


def test_requested_round_keeps_background_author_and_uses_request_budget_for_review(tmp_path, monkeypatch):
    cog, _, card, _ = setup_round(tmp_path, monkeypatch)
    client = cog.bot.get_cog("Chat").client
    client.complete.return_value = SimpleNamespace(model="test", text="{}")

    async def author(topic, document, catalog, complete):
        await complete("author", "input")
        return {"draft": True}

    async def review(topic, document, draft, catalog, complete):
        await complete("solver", "puzzle")
        return card

    monkeypatch.setattr(game.quiz_refill, "make_draft", author)
    monkeypatch.setattr(game.quiz_refill, "review_draft", review)

    async def run():
        await cog.poll_fresh_request()
        await cog._refill_pass()
        assert [c.kwargs["economy"] for c in client.complete.await_args_list] == [True, False]
        assert all(c.kwargs["reserve_attempt"] == cog.reserve_attempt for c in client.complete.await_args_list)
        await cog.cog_unload()

    asyncio.run(run())


def test_unknown_delivery_is_never_replayed(tmp_path, monkeypatch):
    cog, channel, card, marker = setup_round(tmp_path, monkeypatch)
    channel.send.side_effect = TimeoutError("unknown delivery")

    async def run():
        await cog.poll_fresh_request()
        await cog._refill_pass()
        assert cog._guild(1)["recent"] == [card.history_key]
        assert cog.store.data["_refill"]["fresh_rounds"][REQUEST]["status"] == "uncertain"
        marker.write_text(REQUEST)
        await cog.poll_fresh_request()
        await cog._refill_pass()
        assert channel.send.await_count == 1

    asyncio.run(run())


def test_marker_rejects_noncanonical_article_and_ambiguous_channel(tmp_path, monkeypatch):
    cog, channel, _, marker = setup_round(tmp_path, monkeypatch)

    async def run():
        marker.write_text(f"{REQUEST}\ngames\nhttps://unrelated.example/article")
        await cog.poll_fresh_request()
        assert "_refill" not in cog.store.data
        marker.write_text(REQUEST)
        monkeypatch.setattr(game.config, "QUIZ_CHANNEL_ID", 0)
        monkeypatch.setattr(game.config, "ANNOUNCE_CHANNEL_ID", 0)
        other = SimpleNamespace(id=2)
        cog.bot.guilds.append(other)
        cog.channel_for = lambda guild: SimpleNamespace(id=99 + guild.id, guild=guild)
        await cog.poll_fresh_request()
        assert "_refill" not in cog.store.data
        channel.send.assert_not_awaited()

    asyncio.run(run())


def test_ready_question_reserved_from_other_channels_and_json_key_order(tmp_path, monkeypatch):
    cog, channel, card, marker = setup_round(tmp_path, monkeypatch)
    cog._guild(1)["recent"] = [q.history_key for q in quiz.LOCAL_QUESTIONS["games"]]

    async def run():
        await cog.poll_fresh_request()
        cog.active[42] = object()
        await cog._refill_pass()
        rounds = cog.store.data["_refill"]["fresh_rounds"]
        rounds["old"] = {"status": "sent", "message_id": 11}
        other = SimpleNamespace(id=12, guild=channel.guild, send=AsyncMock())
        assert await cog.ask(other, "games") is None
        other.send.assert_not_awaited()
        del cog.active[42]
        await cog._refill_pass()
        assert cog.active[42].question == card
        await cog.cog_unload()

    asyncio.run(run())


def test_removed_target_does_not_hold_future_requests(tmp_path, monkeypatch):
    cog, channel, _, _ = setup_round(tmp_path, monkeypatch)

    async def run():
        await cog.poll_fresh_request()
        cog.bot.get_channel = lambda n: None
        cog.bot.is_ready = lambda: True
        await cog._refill_pass()
        assert cog._fresh_round() is None
        channel.send.assert_not_awaited()

    asyncio.run(run())


def test_slash_fresh_defers_without_letting_every_player_spend_quota(tmp_path, monkeypatch):
    cog, channel, _, marker = setup_round(tmp_path, monkeypatch)
    marker.unlink()
    user = SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=False))
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False)
    interaction = SimpleNamespace(user=user, channel=channel, guild=channel.guild, channel_id=42,
                                  response=response, followup=SimpleNamespace(send=AsyncMock()))

    async def run():
        await game.Quiz.quiz_now.callback(cog, interaction, topic="games", fresh=True)
        assert cog._fresh_round() is None
        user.guild_permissions.manage_guild = True
        await game.Quiz.quiz_now.callback(cog, interaction, topic="games", fresh=True)
        assert cog._fresh_round()["topic"] == "games"
        channel.send.assert_not_awaited()
        response.defer.assert_awaited_once()

    asyncio.run(run())


def test_retired_history_key_is_only_admitted_for_other_servers(tmp_path, monkeypatch):
    cog, channel, card, _ = setup_round(tmp_path, monkeypatch)
    cog._guild(1)["recent"] = [card.history_key]
    new_url = "https://factorio.com/blog/post/fff-386"
    doc = SimpleNamespace(url=new_url, text="Следующая публикация.")
    monkeypatch.setattr(game.quiz_sources, "next_document", AsyncMock(return_value=(doc, "next")))
    replacement = replace(card, answer="другое решение", text="Иное условие задачи?",
                          explanation="Другая причинная связь.", source=("Wube", new_url))

    async def run():
        await cog.poll_fresh_request()
        await cog._refill_pass()
        assert cog._extra_cards() == [card]
        assert cog._fresh_round()["status"] == "queued"
        channel.send.assert_not_awaited()
        game.quiz_refill.review_draft.return_value = replacement
        await cog._refill_pass()
        assert cog.active[42].question == replacement
        assert cog._guild(1)["recent"] == [card.history_key, replacement.history_key]
        await cog.cog_unload()

    asyncio.run(run())


@pytest.mark.parametrize("stale", ["missing", "played"])
def test_stale_ready_request_restored_from_disk_is_requeued(tmp_path, monkeypatch, stale):
    cog, channel, card, _ = setup_round(tmp_path, monkeypatch)

    async def run():
        await cog.poll_fresh_request()
        cog.active[42] = object()
        await cog._refill_pass()
        if stale == "missing":
            cog.store.data["_refill"]["cards"] = []
        else:
            cog._guild(1)["recent"] = [card.history_key]
        await cog.store.save()
        restored, _ = fixture(tmp_path)
        restored.bot = cog.bot
        await restored._refill_pass()
        request = restored._fresh_round()
        assert request["status"] == "queued"
        assert "key" not in request and "source" not in request
        channel.send.assert_not_awaited()
        assert restored._guild(1).get("recent", []) == ([card.history_key] if stale == "played" else [])

    asyncio.run(run())


def test_fixed_tick_never_catches_up_model_requests_after_long_idle_or_slow_work(tmp_path, monkeypatch):
    cog, _, _, marker = setup_round(tmp_path, monkeypatch)
    marker.unlink()
    now = [0.0]
    monkeypatch.setattr(game, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1_000_000 + now[0]))
    calls = []

    async def record(*, requested_topic=None):
        calls.append((now[0], requested_topic))
        if requested_topic:
            now[0] += 45  # Один проход дольше обычного интервала срочных запросов.

    monkeypatch.setattr(cog, "_refill_once", record)
    async def run():
        await cog.refill_loop()
        now[0] = 250
        marker.write_text(f"{REQUEST}\ngames\n{URL}")
        await cog.refill_loop()
        for _ in range(9):
            await cog.refill_loop()
        now[0] = 324
        await cog.refill_loop()
        assert calls == [(0, None), (250, "games")]
        now[0] = 325
        await cog.refill_loop()
        assert calls[-1] == (325, None)  # Фоновому банку в срок достался свой проход.
        now[0] = 355
        await cog.refill_loop()
        assert calls == [(0, None), (250, "games"), (325, None), (355, "games")]

    asyncio.run(run())
