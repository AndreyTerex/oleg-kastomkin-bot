import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.quiz import Quiz
import quiz


def test_mixed_rounds_cover_all_topics_and_keep_working_offline(monkeypatch):
    from cogs import quiz as game
    monkeypatch.setattr(game, "CHAMPION_SHARE", 0)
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
    question = next(q for q in quiz.LOCAL_QUESTIONS["science"] if q.answer == "Углекислый газ")
    assert question.accepts("CO₂") and question.accepts("CO2")
    assert not question.accepts("CO")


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


@pytest.mark.parametrize("topic", [*quiz.TOPICS])
def test_every_theme_uses_the_local_bank_when_champions_are_skipped(topic, monkeypatch):
    from cogs import quiz as game
    monkeypatch.setattr(game, "CHAMPION_SHARE", 0)
    cog = Quiz(None)
    question = object()
    def select(recent, *, topic):
        assert recent == ["lol:previous"] and topic == selected
        return question
    selected = topic
    monkeypatch.setattr(quiz, "local_question", select)
    assert asyncio.run(cog.make_question(topic, ["lol:previous"])) is question


def test_champion_round_falls_back_to_the_bank_when_data_dragon_is_down(monkeypatch):
    import aiohttp
    from cogs import quiz as game
    monkeypatch.setattr(game, "CHAMPION_SHARE", 1)
    cog = Quiz(None)
    monkeypatch.setattr(cog, "_champion_question", AsyncMock(side_effect=aiohttp.ClientConnectionError()))
    question = asyncio.run(cog.make_question("lol", []))
    assert question.topic == "lol" and question in quiz.LOCAL_QUESTIONS["lol"]


def test_champion_round_comes_from_data_dragon(monkeypatch):
    from cogs import quiz as game
    monkeypatch.setattr(game, "CHAMPION_SHARE", 1)
    cog = Quiz(None)
    champion = quiz.build_question("title", {"name": "Ари", "id": "Ahri", "title": "Девятихвостая лиса"})
    monkeypatch.setattr(cog, "_champion_question", AsyncMock(return_value=champion))
    assert asyncio.run(cog.make_question("lol", [])) is champion
    assert champion.accepts("ahri") and champion.accepts("Ари")


def test_bank_has_medium_questions_with_facts_and_no_olympiad_puzzles():
    assert not hasattr(quiz, "EXPERT_QUESTIONS")
    for topic, questions in quiz.LOCAL_QUESTIONS.items():
        assert len(questions) >= 15, topic
        assert len({q.history_key for q in questions}) == len(questions)
        for q in questions:
            assert q.explanation and q.hint and q.accepts(q.answer) and len(q.text) < 160, q.text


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
    question = next(q for q in quiz.LOCAL_QUESTIONS["games"] if q.accepts("тетрис"))
    monkeypatch.setattr(cog, "make_question", AsyncMock(return_value=question))
    monkeypatch.setattr(game.config, "QUIZ_COINS", 50)
    guild = SimpleNamespace(id=1)
    channel = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
    message = SimpleNamespace(author=SimpleNamespace(id=3, bot=False, display_name="Игрок"), channel=channel,
                              guild=guild, content="TETRIS!", reply=AsyncMock())
    other = SimpleNamespace(author=SimpleNamespace(id=4, bot=False, display_name="Второй"), channel=channel,
                            guild=guild, content="тетрис", reply=AsyncMock())

    async def play():
        interaction = SimpleNamespace(channel=channel, channel_id=channel.id, response=SimpleNamespace(send_message=AsyncMock()))
        await Quiz.quiz_now.callback(cog, interaction, topic="games")
        cog.make_question.assert_awaited_once_with("games", [])
        assert not await cog.ask(channel, "games")
        await asyncio.gather(cog.on_message(message), cog.on_message(other), cog.on_message(message))

    asyncio.run(play())
    wallet.load()
    assert wallet.balance(1, 3) == initial_balance + 50
    other.reply.assert_not_awaited()
    cog.store.load()
    assert cog.store.data["1"]["scores"] == {"3": 1}
    assert question.history_key in cog.store.data["1"]["recent"]
