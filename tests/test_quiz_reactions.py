import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs import quiz as game
from storage import JsonStore


class Riddle:
    topic = "games"
    answer = "Шесть"
    explanation = "Два треугольника дают шесть вершин."
    hint = "Посчитайте углы каждой фигуры."
    text = "Сколько вершин у двух непересекающихся треугольников?"
    kind = "games"
    image = None
    history_key = "games:triangles"
    trap = "Квадрат уже записался в треугольники?"

    def accepts(self, guess):
        return guess.casefold().strip("!.") in ("шесть", "6")

    def wrong_reaction(self, guess):
        return self.trap if guess.strip("!.") == "4" else None


def fixture(tmp_path, monkeypatch):
    ignored = set()
    memes = SimpleNamespace(maybe_quiz_meme=AsyncMock())
    cogs = {"Chat": SimpleNamespace(opted_out=ignored.__contains__), "Memes": memes}
    cog = game.Quiz(SimpleNamespace(get_cog=cogs.get))
    cog.store = JsonStore(tmp_path / "quiz.json")
    cog.store.load()
    monkeypatch.setattr(game.random, "random", lambda: 0)
    question = Riddle()
    monkeypatch.setattr(cog, "make_question", AsyncMock(return_value=question))
    guild = SimpleNamespace(id=1)
    channel = SimpleNamespace(id=2, guild=guild, send=AsyncMock())
    def message(content, author_id=3):
        return SimpleNamespace(content=content, author=SimpleNamespace(id=author_id, bot=False, display_name="Игрок"),
                               channel=channel, guild=guild, reply=AsyncMock())
    return cog, channel, question, ignored, memes, message


def test_quip_only_for_confident_known_trap_once_and_after_optout_check(tmp_path, monkeypatch):
    cog, channel, q, ignored, memes, message = fixture(tmp_path, monkeypatch)
    async def run():
        await cog.ask(channel)
        embed = channel.send.await_args.kwargs["embed"]
        assert q.explanation not in embed.description and q.answer not in embed.description
        for guess in ("пойдём в 4?", "это точно не 4", "4"):
            other = message(guess)
            await cog.on_message(other)
            await asyncio.sleep(0)
            other.reply.assert_not_awaited()
        ignored.add(3)
        nope = message("Точно 4!")
        await cog.on_message(nope)
        await asyncio.sleep(0)
        nope.reply.assert_not_awaited()
        hit = message("Точно 4!", 5)
        await cog.on_message(hit)
        await asyncio.sleep(0)
        assert q.trap in hit.reply.await_args.args[0]
        assert q.explanation not in hit.reply.await_args.args[0] and q.answer not in hit.reply.await_args.args[0]
        again = message("4!", 6)
        await cog.on_message(again)
        await asyncio.sleep(0)
        again.reply.assert_not_awaited()
        winner = message("Ответ: 6", 7)
        await cog.on_message(winner)
        assert q.answer in winner.reply.await_args.args[0] and q.explanation in winner.reply.await_args.args[0]
        assert cog.store.data["1"]["scores"] == {"7": 1}
        memes.maybe_quiz_meme.assert_awaited_once_with(channel, topic="games", answer=q.answer, winner_id=7)
        await cog.ask(channel)
        await cog.on_message(again)
        await asyncio.sleep(0)
        again.reply.assert_not_awaited()
        await cog.cog_unload()
    asyncio.run(run())


def test_correct_answer_can_close_round_during_pending_wrong_reply(tmp_path, monkeypatch):
    cog, channel, q, _, _, message = fixture(tmp_path, monkeypatch)
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        async def wait(*args, **kwargs):
            started.set()
            await release.wait()
        await cog.ask(channel)
        wrong = message("4!")
        wrong.reply = wait
        task = asyncio.create_task(cog.on_message(wrong))
        try:
            async with asyncio.timeout(1):
                await started.wait()
                winner = message("6", 5)
                await cog.on_message(winner)
                assert q.explanation in winner.reply.await_args.args[0]
        finally:
            release.set()
            await task
            await cog.cog_unload()
    asyncio.run(run())


def test_timeout_reveals_explanation_and_notifies_meme_cog(tmp_path, monkeypatch):
    cog, channel, q, _, memes, _ = fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(game.config, "QUIZ_ANSWER_SECONDS", 0)
    async def run():
        active = game.Active(q, 0)
        cog.active[channel.id] = active
        await cog._timer(channel, active)
        clue, reveal = [call.args[0] for call in channel.send.await_args_list]
        assert q.explanation not in clue and q.answer not in clue
        assert q.explanation in reveal and q.answer in reveal
        memes.maybe_quiz_meme.assert_awaited_once_with(channel, topic="games", answer=q.answer, winner_id=None)
    asyncio.run(run())


def test_scheduled_question_shares_manual_selection_and_keeps_other_theme_history(tmp_path, monkeypatch):
    cog, channel, q, _, _, _ = fixture(tmp_path, monkeypatch)
    requested = []
    def local(recent, *, topic):
        requested.append(topic)
        return q
    monkeypatch.setattr(game.quiz, "local_question", local)
    monkeypatch.setattr(game, "CHAMPION_SHARE", 0)
    monkeypatch.setattr(cog, "make_question", game.Quiz.make_question.__get__(cog))
    monkeypatch.setattr(cog, "channel_for", lambda guild: channel)
    monkeypatch.setattr(game.config, "QUIZ_HOURS", "0-24")
    cog.bot.guilds = [channel.guild]
    cog.activity[channel.id] = time.time()
    cog._guild(1)["recent"] = ["science:previous"] + ["games:old"] * game.quiz.HISTORY_LIMIT
    async def run():
        await cog.loop()
        # Сыгранные темы (наука, игры) уступают ещё не сыгранным.
        assert len(requested) == 1 and requested[0] in {"lol", "culture", "geography"}
        assert cog.active[channel.id].question is q
        assert cog._guild(1)["recent"] == ["science:previous", "games:old", q.history_key]
        await cog.cog_unload()
    asyncio.run(run())


def test_second_channel_sees_first_channels_pending_question(tmp_path, monkeypatch):
    cog, first, q, _, _, _ = fixture(tmp_path, monkeypatch)
    histories = []
    async def choose(topic, recent):
        histories.append(list(recent))
        return q
    monkeypatch.setattr(cog, "make_question", choose)
    async def run():
        posting, release = asyncio.Event(), asyncio.Event()
        async def pending(**kwargs):
            posting.set()
            await release.wait()
        first.send = pending
        other = SimpleNamespace(id=6, guild=first.guild, send=AsyncMock())
        task = asyncio.create_task(cog.ask(first))
        try:
            await posting.wait()
            await cog.ask(other)
            assert histories == [[], [q.history_key]]
        finally:
            release.set()
            await task
            await cog.cog_unload()
    asyncio.run(run())
