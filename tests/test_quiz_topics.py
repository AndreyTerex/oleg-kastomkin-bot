import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

from cogs.quiz import Quiz
import quiz


def test_mixed_rounds_cover_all_topics_and_keep_working_offline():
    cog = Quiz(None)

    async def play():
        history = []
        rounds = []
        for _ in range(10):
            question = await cog.make_question("mixed", history)
            rounds.append(question)
            history.append(question.history_key)
        return rounds

    rounds = asyncio.run(play())
    for start in (0, 5):
        assert {q.topic for q in rounds[start:start + 5]} == {"lol", "science", "games", "culture", "geography"}
    assert len({q.history_key for q in rounds}) == len(rounds)
    assert all(q.hint and q.explanation and q.accepts(q.answer) for q in rounds)


def test_single_topic_uses_whole_local_bank_before_repeats(monkeypatch):
    cog = Quiz(None)

    async def play():
        history = []
        for _ in quiz.LOCAL_QUESTIONS["science"]:
            q = await cog.make_question("science", history)
            assert q.topic == "science" and q.history_key not in history
            history.append(q.history_key)
        assert len(history) >= 4
        oldest = await cog.make_question("science", history)
        assert oldest.history_key == history[0]

    asyncio.run(play())


def test_chemical_formulas_keep_their_subscripts_and_do_not_accept_another_gas():
    assert quiz.is_correct("CO₂", "Углекислый газ", ("CO2",))
    assert not quiz.is_correct("CO", "Углекислый газ", ("CO2",))


def test_hints_do_not_include_the_answer_or_a_long_alias():
    for questions in quiz.LOCAL_QUESTIONS.values():
        for question in questions:
            for answer in (question.answer, *question.aliases):
                normalized = quiz.normalize(answer)
                if len(normalized) >= 4:
                    assert normalized not in quiz.normalize(question.hint), question.answer


def test_unload_finishes_timers_and_cancels_in_flight_question(tmp_path, monkeypatch):
    from storage import JsonStore
    cog = Quiz(None)
    cog.store = JsonStore(tmp_path / "quiz.json")
    cog.store.load()

    async def run():
        guild = SimpleNamespace(id=1)
        public = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
        loading = SimpleNamespace(id=3, guild=guild, send=AsyncMock())
        assert await cog.ask(public, "science")
        timer = cog.active[2].task
        started = asyncio.Event()
        async def slow(*args):
            started.set()
            await asyncio.Future()
        monkeypatch.setattr(cog, "make_question", slow)
        pending = asyncio.create_task(cog.ask(loading))
        try:
            await started.wait()
            await cog.cog_unload()
            assert timer.done() and not cog.active
            await asyncio.sleep(0)
            assert pending.done() and not cog.asking
            assert not await cog.ask(loading, "culture")
            loading.send.assert_not_awaited()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(run())


def test_failed_interaction_acknowledgement_releases_manual_cooldown():
    cog = Quiz(None)
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing permission")
    interaction = SimpleNamespace(channel_id=42, response=SimpleNamespace(send_message=AsyncMock(side_effect=forbidden)))
    with pytest.raises(discord.Forbidden):
        asyncio.run(Quiz.quiz_now.callback(cog, interaction, topic="games"))
    assert 42 not in cog.last_manual


def test_failed_timeout_message_does_not_remove_the_next_round(monkeypatch):
    from cogs import quiz as game
    cog = Quiz(None)
    old, new = [game.Active(q, 0) for q in quiz.LOCAL_QUESTIONS["science"][:2]]
    cog.active[42] = old
    monkeypatch.setattr(game.config, "QUIZ_ANSWER_SECONDS", 0)

    async def send(text, **kwargs):
        if text.startswith("💡"):
            return
        cog.active[42] = new
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing permission")

    asyncio.run(cog._timer(SimpleNamespace(id=42, send=send), old))
    assert cog.active.get(42) is new


@pytest.mark.parametrize("failed_step", ["question", "hint", "reveal"])
@pytest.mark.parametrize("error", [aiohttp.ClientPayloadError, ConnectionResetError, TimeoutError])
def test_transport_error_releases_round_without_resending(tmp_path, monkeypatch, failed_step, error):
    from cogs import quiz as game
    from storage import JsonStore

    cog = Quiz(None)
    cog.store = JsonStore(tmp_path / "quiz.json")
    cog.store.load()
    monkeypatch.setattr(game.config, "QUIZ_ANSWER_SECONDS", 0)

    async def run():
        finish = asyncio.Event()
        attempts = []

        async def send(text="", *, embed=None, **kwargs):
            step = "question" if embed else "hint" if text.startswith("💡") else "reveal"
            attempts.append(step)
            if step == "hint":
                await finish.wait()
            if step == failed_step:
                raise error("delivery unknown")

        channel = SimpleNamespace(id=42, guild=SimpleNamespace(id=1), send=send)
        try:
            if failed_step == "question":
                assert not await cog.ask(channel, "games")
                assert attempts == ["question"]
                assert cog._guild(1).get("recent", []) == []
            else:
                assert await cog.ask(channel, "games")
                timer = cog.active[channel.id].task
                finish.set()
                await timer
                assert attempts == ["question", "hint", "reveal"]
            assert channel.id not in cog.active
            channel.send = AsyncMock()
            assert await cog.ask(channel, "games")
        finally:
            finish.set()
            await cog.cog_unload()

    asyncio.run(run())


@pytest.mark.parametrize("topic", [*quiz.TOPICS])
def test_every_theme_uses_sourced_local_questions(topic):
    cog = Quiz(None)
    q = asyncio.run(cog.make_question(topic, ["lol:previous"]))
    assert q.topic == topic and q in quiz.LOCAL_QUESTIONS[topic]


def test_bank_has_unique_sourced_cards_with_playable_aliases():
    for topic, questions in quiz.LOCAL_QUESTIONS.items():
        assert len(questions) >= 15, topic
        assert len({q.history_key for q in questions}) == len(questions)
        for q in questions:
            assert q.hint and q.explanation and q.source[0]
            assert q.source[1].startswith("https://")
            assert all(q.accepts(a) for a in (q.answer, *q.aliases)), q.answer


def test_optional_slash_choice_and_local_alias_award_only_the_first_answer(tmp_path, monkeypatch):
    from cogs import quiz as game
    from bets import Wallets
    from storage import JsonStore

    choice = Quiz.quiz_now.parameters[0]
    assert not choice.required
    assert {option.value for option in choice.choices} == {"mixed", "lol", "science", "games", "culture", "geography"}
    wallet = Wallets(tmp_path / "wallet.json")
    wallet.load()
    initial_balance = wallet.balance(1, 3)
    stats = SimpleNamespace(wallets=wallet)
    cog = Quiz(SimpleNamespace(get_cog=lambda name: stats if name == "Stats" else None))
    cog.store = JsonStore(tmp_path / "quiz.json")
    cog.store.load()
    monkeypatch.setattr(game.config, "QUIZ_COINS", 50)
    guild = SimpleNamespace(id=1)
    channel = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
    message = SimpleNamespace(author=SimpleNamespace(id=3, bot=False, display_name="Игрок"), channel=channel,
                              guild=guild, content="", reply=AsyncMock())
    other = SimpleNamespace(author=SimpleNamespace(id=4, bot=False, display_name="Второй"), channel=channel,
                            guild=guild, content="", reply=AsyncMock())

    async def play():
        interaction = SimpleNamespace(channel=channel, channel_id=channel.id, response=SimpleNamespace(send_message=AsyncMock()))
        await Quiz.quiz_now.callback(cog, interaction, topic="games")
        question = cog.active[channel.id].question
        assert question in quiz.LOCAL_QUESTIONS["games"]
        message.content = (question.aliases[0] if question.aliases else question.answer).upper() + "!"
        other.content = question.answer
        assert not await cog.ask(channel, "games")
        await asyncio.gather(cog.on_message(message), cog.on_message(other), cog.on_message(message))

        return question

    question = asyncio.run(play())
    wallet.load()
    assert wallet.balance(1, 3) == initial_balance + 50
    other.reply.assert_not_awaited()
    cog.store.load()
    assert cog.store.data["1"]["scores"] == {"3": 1}
    assert question.history_key in cog.store.data["1"]["recent"]
