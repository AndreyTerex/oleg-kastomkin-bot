import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import aiohttp
import discord
import pytest

from cogs import chat as chat_module
from cogs.chat import (
    Chat, is_bare_call, pick_variant, question_lines, salvage_variants,
)

NOW = datetime.now(timezone.utc)


def msg(id, author, text="", age=0, reference=None):
    return NS(
        id=id, author=NS(id=author, display_name=f"P{author}"), content=text, clean_content=text,
        created_at=NOW - timedelta(seconds=age), reference=reference, embeds=[], attachments=[], stickers=[],
        channel=NS(id=1),
    )


def test_bare_call_detection():
    assert is_bare_call("Олег")
    assert is_bare_call("олежа, ")
    assert is_bare_call("<@123> эй")
    assert not is_bare_call("Олег?")
    assert not is_bare_call("Олег, как контрить Зеда")
    assert not is_bare_call("олег привет")


def test_explicit_reply_only_quotes_referenced_turn():
    me = NS(id=99)
    quoted = msg(5, 40, "кто идёт на топ?", age=100)
    question = msg(9, 10, "против Зеда", reference=NS(resolved=quoted))
    lines = question_lines(question, me, lambda user_id: False)
    assert lines[0] == "(в ответ на сообщение P40: «кто идёт на топ?»)"
    assert lines[1:] == ["P10: против Зеда"]


def test_salvage_variants_from_cut_json():
    cut = '{"variants": ["Первый вариант", "Второй \\"в кавычках\\"", "Тре'
    assert salvage_variants(cut) == ["Первый вариант", 'Второй "в кавычках"']
    assert pick_variant(cut) == "Первый вариант"
    broken = '{"variants": ["Один", "Два"], "best": 1,,}'
    assert salvage_variants(broken) == ["Один", "Два"]
    assert pick_variant('{"oops": 1') is None


class ChatFixture:
    def __init__(self, monkeypatch):
        self.prompts = []
        self.replies = []
        self.messages = []
        self.guild = NS(id=1, me=NS(id=99), get_member=lambda uid: None, members=[])
        self.channel = NS(
            id=1, history=self.history, fetch_message=self.fetch_message,
            typing=nullcontext, permissions_for=lambda member: NS(send_messages=True),
        )
        self.cog = Chat(NS(user=self.guild.me, get_cog=lambda name: None,
                           tree=NS(get_commands=lambda **kw: [])))
        self.cog.client = NS(enabled=True, complete=self.complete)

    async def history(self, **kwargs):
        for message in reversed(self.messages):
            if message.id < kwargs["before"].id:
                yield message

    async def fetch_message(self, message_id):
        return next(message for message in self.messages if message.id == message_id)

    async def complete(self, system, prompt, **kwargs):
        self.prompts.append(prompt)
        answer = "Ответ на вопрос."
        if not kwargs["validate"](answer):
            answer = f"Другой ответ на вопрос номер {len(self.prompts)}."
        return NS(text=answer, model="fixture", tokens=4)

    def message(self, mid, author, text, **kwargs):
        message = msg(mid, author, text, **kwargs)
        message.author.bot = author == 99
        message.guild, message.channel = self.guild, self.channel
        message.type = discord.MessageType.reply if message.reference else discord.MessageType.default
        message.mentions, message.role_mentions = [], []

        async def reply(text, **options):
            assert not options["mention_author"] and not options["allowed_mentions"].everyone
            self.replies.append((mid, text))

        message.reply = reply
        self.messages.append(message)
        return message


@pytest.mark.parametrize(("author", "perspective"), [
    (11, "Сторона автора вопроса в этом сборе — синяя. Соперники автора — красные."),
    (22, "Сторона автора вопроса в этом сборе — красная. Соперники автора — синие."),
    (33, "Сторона автора вопроса в этом сборе неизвестна."),
])
def test_draft_prompt_uses_author_id_when_players_have_the_same_name(monkeypatch, author, perspective):
    chat = ChatFixture(monkeypatch)
    record = {"teams": [[11], [22]], "deal": {"champions": {"11": ["Сона"], "22": ["Вейгар"]}}}
    lobby = NS(latest_open_record=lambda guild: (1, record), members_from_ids=lambda guild, ids: [])
    chat.cog.bot.get_cog = lambda name: lobby if name == "Lobby" else None
    chat.guild.get_member = lambda uid: NS(display_name="Искра")
    question = chat.message(1, author, "Олег, кого нам забанить?")
    question.author.display_name = "Искра"
    prompt, _ = asyncio.run(chat.cog.build_prompt(question, called=True, help_mode=True))
    context = prompt.split("<context>")[1].split("</context>")[0]
    assert perspective in context
    assert "Синяя сторона: Искра — Сона." in context
    assert "Красная сторона: Искра — Вейгар." in context
    assert '"reply"' in prompt and '"action"' in prompt


def test_busy_calls_answer_each_question_once_with_its_own_context(monkeypatch):
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 11, "Олег, какие новости?", age=3)
    second = chat.message(2, 20, "Олег, кто играет?", age=2)
    third = chat.message(3, 20, "Олег, где расписание?", age=1)

    async def complete(system, prompt, **kwargs):
        if not chat.prompts:
            for message in (second, third, second):
                await chat.cog.on_message(message)
        return await chat.complete(system, prompt, **kwargs)

    chat.cog.client.complete = complete
    async def run():
        await chat.cog.on_message(first)
        await chat.cog.on_message(second)

    asyncio.run(run())
    assert [target for target, _ in chat.replies] == [1, 2, 3]
    assert "где расписание" not in chat.prompts[1]
    question = chat.prompts[2].split("<question>")[1].split("</question>")[0]
    assert "где расписание" in question and "кто играет" not in question


def test_social_question_does_not_load_lobby(monkeypatch):
    chat = ChatFixture(monkeypatch)
    chat.cog.lobby_summary = lambda *a, **kw: pytest.fail("irrelevant lobby")
    message = chat.message(1, 2, "Олег, как спасти банановый хлеб?")
    prompt, _ = asyncio.run(chat.cog.build_prompt(message, called=True, help_mode=True))
    assert "банановый хлеб" in prompt


def test_repeated_line_rejected_after_restart_in_another_channel(monkeypatch, tmp_path):
    from storage import JsonStore

    first = ChatFixture(monkeypatch)
    first.cog.store = JsonStore(tmp_path / "oleg.json")
    asyncio.run(first.cog.on_message(first.message(1, 8, "Олег, почему?")))
    again = ChatFixture(monkeypatch)
    again.channel.id = 72
    again.cog.store = JsonStore(first.cog.store.path)
    again.cog.store.load()
    asyncio.run(again.cog.on_message(again.message(2, 8, "Олег, зачем?")))
    assert first.replies[0][1] != again.replies[0][1]


def test_timeout_saving_chat_history_does_not_send_second_reply(monkeypatch):
    from unittest.mock import AsyncMock

    chat = ChatFixture(monkeypatch)
    chat.cog.store.save = AsyncMock(side_effect=TimeoutError)
    asyncio.run(chat.cog.on_message(chat.message(17, 8, "Олег, что случилось?")))
    assert chat.replies == [(17, "Ответ на вопрос.")]


def test_duplicate_detection_preserves_the_math():
    digest = chat_module.reply_digest
    assert digest("Это −30!") != digest("Это +30!")
    assert digest("3/5") != digest("3,5")
    assert digest("Вот так!") == digest("ВОТ ТАК. 😎")


def test_old_generated_joke_survives_more_than_a_thousand_new_lines(monkeypatch):
    from unittest.mock import AsyncMock

    chat = ChatFixture(monkeypatch).cog
    chat.store.save = AsyncMock()
    chat.recent_replies.extend(chat_module.reply_digest(f"Реплика {i}") for i in range(1100))
    assert asyncio.run(chat.claim_line("Свежий ответ.", limit=120))
    assert chat.fresh_line("Реплика 0!", limit=120) is None


@pytest.mark.parametrize("addressed", [False, True])
def test_bare_call_consumes_followup_once_even_while_busy(monkeypatch, addressed):
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 11, "Олег, какие новости?")
    bare = chat.message(2, 20, "Олег")
    second = chat.message(3, 20, ("Олег, " if addressed else "") + "где расписание?")

    async def complete(system, prompt, **kwargs):
        if not chat.prompts:
            waiting = asyncio.create_task(chat.cog.on_message(bare))
            await asyncio.sleep(0)
            await chat.cog.on_message(second)
            await waiting
        return await chat.complete(system, prompt, **kwargs)

    chat.cog.client.complete = complete
    asyncio.run(chat.cog.on_message(first))
    assert [target for target, _ in chat.replies] == [1, 3]


def test_bare_call_does_not_redirect_a_reply_to_another_player(monkeypatch):
    chat = ChatFixture(monkeypatch)
    quoted = chat.message(1, 30, "Кто на миде?")
    bare = chat.message(2, 20, "Олег")
    elsewhere = chat.message(3, 20, "Я", reference=NS(resolved=quoted))
    followup = chat.message(4, 20, "где расписание?")

    async def run():
        waiting = asyncio.create_task(chat.cog.on_message(bare))
        await asyncio.sleep(0)
        await chat.cog.on_message(elsewhere)
        await chat.cog.on_message(followup)
        await waiting

    asyncio.run(run())
    assert [target for target, _ in chat.replies] == [4]


def test_unresolved_reply_uses_referenced_bot_message(monkeypatch):
    chat = ChatFixture(monkeypatch)
    chat.message(1, 99, "В резерве Петя.", age=2)
    chat.message(2, 20, "совсем другой вопрос", age=1)
    question = chat.message(3, 20, "А почему?", reference=NS(message_id=1, channel_id=1, resolved=None))
    asyncio.run(chat.cog.on_message(question))
    assert chat.replies == [(3, "Ответ на вопрос.")]
    focused = chat.prompts[0].split("<question>")[1].split("</question>")[0]
    assert "В резерве Петя" in focused and "совсем другой вопрос" not in focused


def test_followup_about_old_roster_uses_live_lobby_at_answer_time(monkeypatch):
    from cogs.lobby import Lobby

    chat = ChatFixture(monkeypatch)
    lobby = Lobby(chat.cog.bot)
    chat.cog.bot.get_cog = {"Lobby": lobby}.get
    players = {uid: NS(id=uid, display_name=name, bot=False, name=name, global_name=None)
               for uid, name in [(55, "Миша"), (66, "Аня")]}
    chat.guild.get_member = players.get
    lobby.store.data["123"] = record = {
        "guild_id": 1, "created_at": NOW.timestamp(), "in": [55], "sub": [], "out": [],
    }
    quote = msg(1, 99, "Ближайший сбор: играет Миша.")
    first = chat.message(2, 11, "Олег, какие новости?")
    followup = chat.message(3, 20, "а сейчас", reference=NS(resolved=quote))

    async def complete(system, prompt, **kwargs):
        if not chat.prompts:
            await chat.cog.on_message(followup)
            record["in"] = [66]
        return await chat.complete(system, prompt, **kwargs)

    chat.cog.client.complete = complete
    asyncio.run(chat.cog.on_message(first))
    assert [target for target, _ in chat.replies] == [2, 3]
    facts = chat.prompts[-1].split("</context>")[0]
    assert "Играют: Аня" in facts and "Миша" not in facts


def test_quoted_opted_out_text_is_not_in_prompt(monkeypatch):
    chat = ChatFixture(monkeypatch)
    chat.cog.store.data["optout"] = [77]
    quote = chat.message(1, 77, "личная реплика", age=1)
    question = chat.message(2, 20, "Олег, что думаешь?", reference=NS(resolved=quote))
    asyncio.run(chat.cog.on_message(question))
    assert chat.replies and "личная реплика" not in chat.prompts[0]


def test_history_http_failure_still_delivers_direct_reply(monkeypatch):
    chat = ChatFixture(monkeypatch)
    async def history(**kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing permissions")
        yield

    chat.channel.history = history
    question = chat.message(1, 11, "Олег, какие новости?")
    asyncio.run(chat.cog.on_message(question))
    assert chat.replies == [(1, "Ответ на вопрос.")]
    assert "какие новости" in chat.prompts[0]


@pytest.mark.parametrize("unavailable", ["history", "reference", "send"])
def test_discord_disconnect_isolated_to_current_request(monkeypatch, unavailable):
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 11, "Олег, какие новости?")
    reference = NS(resolved=None, channel_id=1, message_id=99) if unavailable == "reference" else None
    second = chat.message(2, 20, "Олег, где расписание?", reference=reference)
    third = chat.message(3, 21, "Олег, кто играет?")
    started, release = asyncio.Event(), asyncio.Event()

    async def complete(system, prompt, **kwargs):
        if not chat.prompts:
            started.set()
            await release.wait()
        return await chat.complete(system, prompt, **kwargs)

    async def disconnected(*args, **kwargs):
        raise aiohttp.ServerDisconnectedError()

    async def history(**kwargs):
        if kwargs["before"].id == 2:
            raise aiohttp.ServerDisconnectedError()
        async for message in chat.history(**kwargs):
            yield message

    chat.cog.client.complete = complete
    if unavailable == "history":
        chat.channel.history = history
    elif unavailable == "reference":
        chat.channel.fetch_message = disconnected
    else:
        second.reply = disconnected

    async def run():
        thinking = asyncio.create_task(chat.cog.on_message(first))
        await started.wait()
        try:
            await chat.cog.on_message(second)
            await chat.cog.on_message(third)
        finally:
            release.set()
        await thinking

    asyncio.run(run())
    assert [target for target, _ in chat.replies] == ([1, 3] if unavailable == "send" else [1, 2, 3])
    assert len(chat.prompts) == 3 and "где расписание?" in chat.prompts[1]


def test_timeout_reports_failure_and_drains_next_call(monkeypatch):
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 11, "Олег, какие новости?")
    second = chat.message(2, 20, "Олег, где расписание?")

    async def complete(system, prompt, **kwargs):
        if "какие новости?" in prompt.split("<question>")[1].split("</question>")[0]:
            await chat.cog.on_message(second)
            raise TimeoutError
        return await chat.complete(system, prompt, **kwargs)

    chat.cog.client.complete = complete
    asyncio.run(chat.cog.on_message(first))
    assert [target for target, _ in chat.replies] == [1, 2]
    assert "позже" in chat.replies[0][1].lower()
    assert chat.replies[1][1] == "Ответ на вопрос."


def test_overflow_and_expired_calls_get_addressed_feedback(monkeypatch):
    monkeypatch.setattr(chat_module, "PENDING_LIMIT", 1)
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 11, "Олег, какие новости?")
    stale = chat.message(2, 20, "Олег, где расписание?", age=9999)
    overflow = chat.message(3, 33, "Олег, кто играет?")
    async def complete(system, prompt, **kwargs):
        if not chat.prompts:
            await chat.cog.on_message(stale)
            await chat.cog.on_message(overflow)
        return await chat.complete(system, prompt, **kwargs)

    chat.cog.client.complete = complete
    asyncio.run(chat.cog.on_message(first))
    assert sorted(target for target, _ in chat.replies) == [1, 2, 3]
    responses = dict(chat.replies)
    assert responses[1] == "Ответ на вопрос."
    assert "очеред" in responses[2].lower() and "очеред" in responses[3].lower()


def test_replayed_action_runs_once_in_flight_and_after_another_call(monkeypatch):
    chat = ChatFixture(monkeypatch)
    first = chat.message(1, 10, "Олег, запомни эту катку")
    second = chat.message(2, 10, "Олег, запомни другую катку")
    started, release = asyncio.Event(), asyncio.Event()
    writes = []

    async def remember(message):
        writes.append(message.id)
        if message.id == 1 and len(writes) == 1:
            started.set()
            await release.wait()
        return True

    chat.cog.handle_memory = remember

    async def run():
        task = asyncio.create_task(chat.cog.on_message(first))
        await started.wait()
        await chat.cog.on_message(first)
        release.set()
        await task
        await chat.cog.on_message(second)
        await chat.cog.on_message(first)

    asyncio.run(run())
    assert writes == [1, 2]


def test_reply_falls_back_when_message_deleted():
    sent = []

    async def reply(*args, **kwargs):
        raise discord.NotFound(NS(status=404, reason="x"), "Unknown Message")

    async def send(text, **kwargs):
        sent.append(text)

    message = msg(1, 10, "олег")
    message.reply = reply
    message.channel = NS(id=1, send=send)
    cog = Chat.__new__(Chat)
    asyncio.run(cog.reply_or_send(message, "привет"))
    assert sent == ["P10, привет"]
    assert chat_module.RETRY_AFTER_FAILURE > 0


def test_stats_topic_catches_table_questions():
    from cogs.chat import STATS_TOPIC

    assert STATS_TOPIC.search("дай инфу по остальным трем отдельной табличкой")
    assert STATS_TOPIC.search("какое у меня место?")
    assert STATS_TOPIC.search("сколько у меня эло")
    assert not STATS_TOPIC.search("пойдём вместе на мид")


def test_leaderboard_summary_lists_everyone_including_newcomers():
    from stats import Record

    people = {i: NS(display_name=f"P{i}") for i in range(1, 15)}
    ranking = [(i, Record(3, 1, 1000 + i)) for i in range(1, 13)]
    newcomers = [(13, Record(1, 1)), (14, Record(0, 1))]
    stats_cog = NS(
        ranking=lambda guild_id: ranking, newcomers=lambda guild_id: newcomers,
        stats=NS(games_count=lambda guild_id: 20),
    )
    cog = Chat.__new__(Chat)
    cog.bot = NS(get_cog=lambda name: stats_cog)
    text = cog.leaderboard_summary(NS(id=1, get_member=lambda i: people.get(i)))
    assert "12. P12" in text
    assert "меньше 3 каток" in text and "P13" in text and "P14" in text
