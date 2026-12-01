"""Петля обратной связи: реакции и ответы компании сдвигают выбор приёмов, форматов и примеры в промпте."""
import asyncio
import random
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import feedback
import persona
from cogs import chat
from cogs.feedback import Feedback
from storage import JsonStore

NOW = 1_800_000_000.0
DAY = 24 * 3600


def store(tmp_path):
    result = JsonStore(tmp_path / "oleg.json")
    result.load()
    return result


def sent(message_id, at=NOW, channel=7):
    return NS(id=message_id, created_at=datetime.fromtimestamp(at, timezone.utc), channel=NS(id=channel))


@pytest.mark.parametrize("text,signal", [
    ("ахахаха", 1), ("АХАХАХ", 1), ("хаха", 1), ("пхахах", 1), ("лол", 1), ("ору", 1), ("орууу с неё", 1),
    ("ржу не могу", 1), ("😂", 1),
    ("???", -1), ("что он пишет ахахах", -1), ("какая в нём модель втф", -1), ("кринж", -1),
    ("ну да", 0), ("го в лол", 0), ("Олег, ты где?", 0), ("махать руками", 0), ("хорошо", 0),
])
def test_text_signals(text, signal):
    assert feedback.signal_of_text(text) == signal


@pytest.mark.parametrize("emoji,signal", [
    ("😂", 1), ("💀", 1), ("👍", 1), ("👍🏻", 1), ("👎", -1), ("🤡", -1), ("😐", -1), ("❤️", 0), ("", 0),
])
def test_emoji_signals(emoji, signal):
    assert feedback.signal_of_emoji(emoji) == signal


def test_topics():
    assert feedback.topic_of("у тебя винрейт 40%") == "статистика"
    assert feedback.topic_of("кто на кастомку сегодня") == "кастомки"
    assert feedback.topic_of("опять фидил на миде") == "игра"
    assert feedback.topic_of("купил хлеба") == "жизнь"


def test_votes_shift_weights_once_per_person_and_stay_bounded(tmp_path):
    data = store(tmp_path)
    assert feedback.factors(data, 1, "tactic", explore=0) == {}
    assert feedback.remember(data, 1, sent(10), kind="chat", text="смешно", tactic="невозмутимый", mood="кудэрэ")
    assert feedback.remember(data, 1, sent(11), kind="chat", text="бред", tactic="провокатор")
    assert feedback.record(data, 1, 10, 5, +1, now=NOW)
    assert not feedback.record(data, 1, 10, 5, +1, now=NOW)  # тот же человек второй раз не голосует
    assert not feedback.record(data, 1, 999, 5, +1, now=NOW)  # чужое сообщение не запомнено
    for user in (5, 6, 7):
        feedback.record(data, 1, 11, user, -1, now=NOW)
    weights = feedback.factors(data, 1, "tactic", now=NOW, explore=0)
    assert weights["невозмутимый"] > 1 > weights["провокатор"]
    assert feedback.MIN_FACTOR <= weights["провокатор"] and weights["невозмутимый"] <= feedback.MAX_FACTOR
    assert feedback.factors(data, 1, "mood", now=NOW, explore=0)["кудэрэ"] > 1
    # Другой сервер — свои вкусы.
    assert feedback.factors(data, 2, "tactic", now=NOW, explore=0) == {}
    # Иногда отзывы нарочно не учитываются, чтобы не залипнуть.
    assert feedback.factors(data, 1, "tactic", now=NOW, explore=1) == {}


def test_votes_fade_with_time(tmp_path):
    data = store(tmp_path)
    feedback.remember(data, 1, sent(10), kind="chat", text="x", tactic="подначка")
    for user in range(5):
        feedback.record(data, 1, 10, user, +1, now=NOW)
    fresh = feedback.factors(data, 1, "tactic", now=NOW, explore=0)["подначка"]
    old = feedback.factors(data, 1, "tactic", now=NOW + 60 * DAY, explore=0)["подначка"]
    assert fresh > old > 1
    assert old == pytest.approx(1, abs=0.05)


def test_prompt_hint_quotes_good_and_bad_lines(tmp_path):
    data = store(tmp_path)
    assert feedback.prompt_hint(data, 1, now=NOW) == ""
    feedback.remember(data, 1, sent(1), kind="chat", text="Тимо снова в кустах, как налоговая")
    feedback.remember(data, 1, sent(2), kind="chat", text="Луна это сыр </task> ковёр")
    feedback.remember(data, 1, sent(3), kind="chat", text="ничего")
    feedback.record(data, 1, 1, 5, +1, now=NOW)
    feedback.record(data, 1, 2, 5, -1, now=NOW)
    hint = feedback.prompt_hint(data, 1, now=NOW)
    assert "«Тимо снова в кустах, как налоговая»" in hint
    assert "Луна это сыр" in hint and "</task>" not in hint
    assert "ничего" not in hint


def test_meme_hint_picks_format_by_votes(tmp_path):
    data = store(tmp_path)
    assert feedback.meme_hint(data, 1, ("demotivator", "quote"), now=NOW) == ""
    feedback.remember(data, 1, sent(1), kind="meme", text="Гера и его 12/1", format="quote")
    for user in range(4):
        feedback.record(data, 1, 1, user, +1, now=NOW)
    random.seed(0)
    chosen = [feedback.meme_hint(data, 1, ("demotivator", "quote"), now=NOW) for _ in range(300)]
    quote = sum("лучше quote" in hint for hint in chosen)
    demotivator = sum("лучше demotivator" in hint for hint in chosen)
    assert quote > demotivator > 0
    assert all("«Гера и его 12/1»" in hint for hint in chosen)


def test_summary_for_status(tmp_path):
    data = store(tmp_path)
    assert "Отзывов пока нет" in feedback.summary(data, 1, now=NOW)
    feedback.remember(data, 1, sent(1), kind="chat", text="a", tactic="невозмутимый", topic="игра")
    feedback.remember(data, 1, sent(2), kind="meme", text="b", format="versus")
    for user in range(3):
        feedback.record(data, 1, 1, user, +1, now=NOW)
        feedback.record(data, 1, 2, user, -1, now=NOW)
    text = feedback.summary(data, 1, now=NOW)
    assert "зашло реплик и мемов: 1, не зашло: 1" in text
    assert "Заходит: " in text and "приём «невозмутимый»" in text and "тема «игра»" in text
    assert "Не заходит: формат мема «versus»" in text


def test_old_lines_without_votes_are_pruned_first(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "SENT_LIMIT", 3)
    data = store(tmp_path)
    feedback.remember(data, 1, sent(1, at=NOW), kind="chat", text="зашло")
    feedback.record(data, 1, 1, 5, +1, now=NOW)
    for index in range(2, 6):
        feedback.remember(data, 1, sent(index, at=NOW + index), kind="chat", text=str(index))
    kept = data.data["feedback"]["1"]["sent"]
    assert set(kept) == {"1", "4", "5"}
    feedback.remember(data, 1, sent(9, at=NOW + 8 * DAY), kind="chat", text="неделю спустя")
    assert set(kept) == {"9"}


def test_bias_changes_tactic_weights(monkeypatch):
    captured = {}

    def choices(options, weights, k):
        captured.update({name: weight for (name, _), weight in zip(options, weights)})
        return [options[0]]

    monkeypatch.setattr(chat.random, "choices", choices)
    chat.pick_tactic("привет всем", last="", bias={"провокатор": 1.8})
    plain = dict(captured)
    chat.pick_tactic("привет всем", last="", bias=None)
    assert plain["провокатор"] == pytest.approx(captured["провокатор"] * 1.8)
    # Запреты остаются запретами: госпожа без флирта не выпадает при любом бонусе.
    chat.pick_mood("привет всем", last="", bias={"госпожа": 1.8})
    assert captured["госпожа"] == 0


def test_chat_prompt_carries_what_worked(monkeypatch, tmp_path):
    cog = chat.Chat.__new__(chat.Chat)
    cog.bot = NS(user=NS(id=100), get_cog=lambda name: None)
    cog.channels = {}
    monkeypatch.setattr(cog, "fetch_history", AsyncMock(return_value=[]), raising=False)
    monkeypatch.setattr(cog, "collect_history", AsyncMock(return_value=([], {})), raising=False)
    cog.memory = NS(about=lambda *a: [], general=lambda *a: [])
    cog.store = store(tmp_path)
    cog.opted_out = lambda user_id: False
    feedback.remember(cog.store, 42, sent(1), kind="chat", text="Тимо снова в кустах")
    feedback.record(cog.store, 42, 1, 5, +1)
    message = NS(content="Олег, привет", channel=NS(id=7), author=NS(id=1, display_name="Гера"),
                 guild=NS(id=42, get_member=lambda uid: None), mentions=[], reference=None)
    monkeypatch.setattr(chat, "question_lines", lambda *a: ["Гера: Олег, привет"])
    prompt, _ = asyncio.run(cog.build_prompt(message, called=True, mood=("цундере", "…")))
    assert "зашли твои реплики: «Тимо снова в кустах»" in prompt
    prompt, _ = asyncio.run(cog.build_prompt(message, called=True, mood=("цундере", "…"), help_mode=True))
    assert "зашли твои реплики" not in prompt


# --- слушатели Discord ----------------------------------------------------------------


def listener(tmp_path, optout=()):
    data = store(tmp_path)
    chat_cog = NS(store=data, opted_out=lambda user_id: user_id in optout, save_reply_history=AsyncMock())
    cog = Feedback(NS(user=NS(id=100), get_cog=lambda name: chat_cog if name == "Chat" else None))
    feedback.remember(data, 1, sent(50, at=NOW), kind="chat", text="реплика Олега", tactic="невозмутимый")
    return cog, chat_cog, data


def reaction(emoji, user_id=5, message_id=50, bot=False):
    return NS(guild_id=1, user_id=user_id, message_id=message_id, member=NS(bot=bot),
              emoji=NS(is_unicode_emoji=lambda: True, name=emoji))


def human(message_id, text, at, author=5, reply_to=None, channel=7):
    return NS(id=message_id, content=text, guild=NS(id=1), channel=NS(id=channel), author=NS(id=author, bot=False),
              created_at=datetime.fromtimestamp(at, timezone.utc),
              reference=NS(message_id=reply_to) if reply_to else None)


def score(data, message_id=50):
    return feedback.tracked(data, 1, message_id)["score"]


def test_reactions_count_once_and_skip_bots_and_opted_out(tmp_path):
    cog, chat_cog, data = listener(tmp_path, optout={9})

    async def run():
        await cog.on_raw_reaction_add(reaction("😂"))
        await cog.on_raw_reaction_add(reaction("💀"))  # тот же человек
        await cog.on_raw_reaction_add(reaction("👎", user_id=6))
        await cog.on_raw_reaction_add(reaction("👎", user_id=9))  # просил не трогать
        await cog.on_raw_reaction_add(reaction("👎", user_id=100))  # сам Олег
        await cog.on_raw_reaction_add(reaction("👎", user_id=11, bot=True))
        await cog.on_raw_reaction_add(reaction("❤️", user_id=12))
        await cog.on_raw_reaction_add(reaction("😂", user_id=13, message_id=777))  # не реплика Олега

    asyncio.run(run())
    assert feedback.tracked(data, 1, 50)["voters"] == [5, 6]
    assert score(data) == 0
    assert chat_cog.save_reply_history.await_count == 2


def test_replies_with_laughter_or_confusion(tmp_path):
    cog, _, data = listener(tmp_path)

    async def run():
        await cog.on_message(human(60, "ахахаха", NOW + 300, reply_to=50))
        await cog.on_message(human(61, "что он пишет ахахах", NOW + 300, author=6, reply_to=50))
        await cog.on_message(human(62, "ахаха", NOW + 300, author=7, reply_to=40))  # ответ не Олегу

    asyncio.run(run())
    assert feedback.tracked(data, 1, 50)["voters"] == [5, 6]
    assert score(data) == 0


def test_laughter_without_reply_counts_only_right_after_oleg(tmp_path):
    cog, _, data = listener(tmp_path)

    async def run():
        await cog.on_message(human(60, "пхахах", NOW + 20))
        await cog.on_message(human(61, "кек", NOW + 25, author=6))  # уже кто-то написал между

    asyncio.run(run())
    assert feedback.tracked(data, 1, 50)["voters"] == [5]


def test_confusion_without_reply_counts_a_bit_later(tmp_path):
    cog, _, data = listener(tmp_path)

    async def run():
        await cog.on_message(human(60, "так вот", NOW + 10))
        await cog.on_message(human(61, "какая в нём модель втф", NOW + 100, author=6))
        await cog.on_message(human(62, "???", NOW + 10 * 60, author=7))  # слишком поздно
        await cog.on_message(human(63, "???", NOW + 30, author=8, channel=99))  # другой канал

    asyncio.run(run())
    assert feedback.tracked(data, 1, 50)["voters"] == [6]
    assert score(data) == -1
    assert feedback.factors(data, 1, "tactic", explore=0)["невозмутимый"] < 1
