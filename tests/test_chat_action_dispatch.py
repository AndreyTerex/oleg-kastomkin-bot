"""Проверяем ответы Олега и записи лобби через настоящий обработчик Discord."""
import asyncio
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import config
import persona
from cogs import chat, lobby


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    people = [
        NS(id=i, name=f"user{i}", global_name=None, display_name=name, roles=[], bot=False,
           guild_permissions=NS(manage_roles=False, manage_events=False))
        for i, name in enumerate(["Орг", "Twin", "Twin", "Seva"], 1)
    ]
    guild = NS(id=42, me=NS(), members=people, roles=[], get_role=lambda rid: None,
               get_member=lambda uid: next((m for m in people if m.id == uid), None))
    cogs = {}
    bot = NS(user=NS(id=100, bot=True), get_cog=cogs.get, get_channel=lambda cid: None)
    lobbies = cogs["Lobby"] = lobby.Lobby(bot)
    now = time.time()
    for key, guild_id, created in [("11", 42, now - 10), ("22", 42, now), ("33", 123, now + 1)]:
        lobbies.store.data[key] = {"guild_id": guild_id, "author_id": 1, "channel_id": 7,
                                   "created_at": created, "in": [2], "out": [], "sub": []}
    asyncio.run(lobbies.save())
    cog = chat.Chat(bot)
    # Историю и саму модель проверяют другие тесты. Здесь важны её JSON и адресат результата.
    cog.build_prompt = AsyncMock(return_value=("test prompt", set()))
    channel = NS(id=7, typing=nullcontext, permissions_for=lambda member: NS(send_messages=True))
    replies = []

    async def reply(text, **kwargs):
        assert text.strip()
        replies.append(text)

    def restart():
        nonlocal cog, lobbies
        cog = chat.Chat(bot)
        cog.build_prompt = AsyncMock(return_value=("test prompt", set()))
        lobbies = cogs["Lobby"] = lobby.Lobby(bot)
        lobbies.store.load()

    async def dispatch(content, *, action=None, model_text="Я всё сделала!", author=1, mentions=(), event_id=10,
                       raw=None, reply_target=None):
        async def complete(system, prompt, *, validate, **kwargs):
            payload = {"action": action}
            if model_text is not None:
                payload["reply"] = model_text
            text = raw if raw is not None else json.dumps(payload, ensure_ascii=False)
            if not validate(text):
                raise chat.LLMUnavailable("invalid response")
            return NS(text=text, model="fixture", tokens=10)
        cog.client = NS(enabled=action is not None or raw is not None, complete=complete)
        reference = None if reply_target is None else NS(resolved=NS(author=reply_target))
        message = NS(id=event_id, content=content, guild=guild, channel=channel, author=people[author-1],
                     type=discord.MessageType.reply if reference else discord.MessageType.default, reference=reference, role_mentions=[], mentions=list(mentions),
                     attachments=[], stickers=[], embeds=[], reply=reply)
        await cog.on_message(message)
    return NS(dispatch=dispatch, restart=restart, chat=cog, replies=replies, lobbies=lobbies, people=people, guild=guild,
              saved=lambda: json.loads(lobbies.store.path.read_text()))


@pytest.mark.parametrize("names", [["Twin"], ["Seva", "Twin"], ["Seva", "unknown"]])
def test_model_requires_each_target_to_be_unique(conversation, names):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для игроков", action={"type": "lobby", "to": "sub", "who": names}))
    assert c.saved() == before
    assert len(c.replies) == 1 and "@" in c.replies[0]


@pytest.mark.parametrize("text", ["Олег, переведи Twin в запас", "Олег, дай Twin мид"])
def test_direct_request_with_duplicate_nick_asks_for_mention(conversation, text):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch(text))
    assert c.saved() == before
    assert len(c.replies) == 1 and "@" in c.replies[0]


def test_model_action_without_reply_saves_correct_lobby_and_names_player(conversation):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для Севы", action={"type": "lobby", "who": ["Seva"], "to": "sub"},
                           model_text=None))
    after = c.saved()
    assert after["22"]["sub"] == [4] and after["11"] == before["11"] and after["33"] == before["33"]
    assert "Seva" in c.replies[0] and "запас" in c.replies[0]


def test_direct_mention_disambiguates_and_replayed_event_cannot_undo_a_later_command(conversation):
    c = conversation
    async def scenario():
        async def original():
            await c.dispatch("Олег, переведи <@3> в запас", mentions=[c.people[2]], event_id=11)
        await original()
        assert c.saved()["22"]["sub"] == [3] and c.saved()["22"]["in"] == [2]
        await c.dispatch("Олег, убери <@3> из сбора", mentions=[c.people[2]], event_id=12)
        await original()
    asyncio.run(scenario())
    assert c.saved()["22"]["sub"] == []
    assert len(c.replies) == 2


def test_chat_write_failure_reports_failure_and_restores_roster(conversation, monkeypatch):
    c = conversation
    before = c.saved()
    monkeypatch.setattr(c.lobbies, "save", AsyncMock(side_effect=OSError("offline")))
    asyncio.run(c.dispatch("Олег, переведи Seva в запас"))
    assert c.saved() == c.lobbies.store.data == before
    assert len(c.replies) == 1 and "сохран" in c.replies[0].casefold() and "готово" not in c.replies[0].casefold()


def test_denied_action_explains_refusal_and_preserves_roster(conversation):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для Севы", author=2, action={"type": "lobby", "who": ["Seva"], "to": "sub"}))
    assert c.saved() == before and c.replies == [persona.LOBBY_FORBIDDEN]


def test_missing_requested_lane_never_confirms_model_text(conversation):
    c = conversation
    asyncio.run(c.dispatch("Олег, хочу попробовать другую линию", action={
        "type": "lane", "op": "give", "lanes": ["top"], "who": ["автор"]}))
    assert len(c.replies) == 1 and "роль" in c.replies[0].casefold() and c.replies[0] != "Я всё сделала!"


def test_model_uses_mentioned_twin_and_rejects_a_conflicting_target(conversation):
    c = conversation
    async def scenario():
        await c.dispatch("Олег, резерв для <@3>", mentions=[c.people[2]],
                         action={"type": "lobby", "who": ["Twin"], "to": "sub"})
        assert c.saved()["22"]["sub"] == [3]
        await c.dispatch("Олег, резерв для <@3>", event_id=25, mentions=[c.people[2]],
                         action={"type": "lobby", "who": ["Seva"], "to": "sub"})
    asyncio.run(scenario())
    assert c.saved()["22"]["sub"] == [3] and "@" in c.replies[-1]


def test_malformed_model_targets_never_confirm_or_apply_partial_action(conversation):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для игроков", action={"type": "lobby", "to": "sub", "who": ["Seva", None]}))
    assert c.saved() == before and len(c.replies) == 1 and c.replies[0] != "Я всё сделала!"


def enable_mid_role(c):
    from tests.conftest import FakeRole

    author = c.people[0]
    guild = c.guild
    mid = FakeRole(config.LANE_BY_KEY["mid"].role_id, name="мид")
    mid.managed, mid.permissions, mid.is_default = False, discord.Permissions.none(), lambda: False
    guild.me.top_role = FakeRole(99, position=10)
    guild.get_role = lambda rid: mid if rid == mid.id else None

    async def give(*roles, **kwargs):
        author.roles.extend(roles)
    author.add_roles = give

    return mid


def test_unknown_recipient_cannot_accidentally_give_the_author_a_lane(conversation):
    c = conversation
    author = c.people[0]
    mid = enable_mid_role(c)

    async def scenario():
        await c.dispatch("Олег, дай Еноту мид")
        assert author.roles == [] and "@" in c.replies[-1]
        await c.dispatch("Олег, дай мид, пожалуйста", event_id=25)
        assert author.roles == [mid] and author.display_name in c.replies[-1]
    asyncio.run(scenario())


@pytest.mark.parametrize("who", [["автор"], ["Seva"], ["автор", "Seva"]])
def test_model_cannot_drop_an_explicit_recipient(conversation, who):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для <@3> и <@4>", mentions=c.people[2:],
                           action={"type": "lobby", "to": "sub", "who": who}))
    assert c.saved() == before and "@" in c.replies[-1]


@pytest.mark.parametrize("text", [
    "Олег, переведи <@3> и Seva в запас",
    "Олег, переведи <@3> и Енота в запас",
    "Олег, переведи меня и <@3> в запас",
    "Олег, дай <@3> и Seva мид",
])
def test_mixed_named_and_tagged_recipients_require_clarification(conversation, text):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch(text, mentions=[c.people[2]]))
    assert c.saved() == before and "@" in c.replies[-1]


def test_contextual_mention_is_separate_from_joint_recipient_list(conversation):
    c = conversation
    before = c.saved()
    async def scenario():
        await c.dispatch("Олег, переведи <@3> в запас, потом скажи <@4>", mentions=c.people[2:])
        assert c.saved() == before and "@" in c.replies[-1]
        await c.dispatch("Олег, переведи <@3> и <@4> в запас", mentions=c.people[2:], event_id=25)
        assert c.saved()["22"]["sub"] == [3, 4]
    asyncio.run(scenario())


@pytest.mark.parametrize("targets", ["Seva и Енота", "меня и Енота"])
def test_unknown_plain_name_prevents_partial_roster_change(conversation, targets):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch(f"Олег, переведи {targets} в запас"))
    assert c.saved() == before and "@" in c.replies[-1]


def test_truncated_action_cannot_pass_off_a_variant_as_confirmation(conversation):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, резерв для игроков",
                           raw='{"variants":["Я всё сделала!"],"action":{"type":"lobby","who":["Seva"]'))
    assert c.saved() == before and len(c.replies) == 1 and c.replies[0] != "Я всё сделала!"


@pytest.mark.parametrize("restart", [False, True])
def test_roster_replay_after_cache_eviction_or_restart(conversation, restart):
    c = conversation
    async def scenario():
        await c.dispatch("Олег, переведи Seva в запас", event_id=1)
        assert c.saved()["22"]["sub"] == [4]
        await c.dispatch("Олег, убери Seva из сбора", event_id=2)
        for event_id in range(3, 58):
            await c.dispatch("Олег, привет", event_id=event_id)
        if restart:
            c.restart()
        before = c.saved()
        await c.dispatch("Олег, переведи Seva в запас", event_id=1)
        assert c.saved() == before and c.saved()["22"]["sub"] == []
    asyncio.run(scenario())


@pytest.mark.parametrize(("text", "target"), [("Олег, переведи в запас", 3), ("Олег, переведи Seva в запас", 4)])
def test_implicit_reply_ping_only_targets_replied_player_if_nobody_is_named(conversation, text, target):
    c = conversation
    replied = Mock(spec=discord.Member, id=3, bot=False, display_name="Twin")
    asyncio.run(c.dispatch(text, mentions=[replied], reply_target=replied))
    assert c.saved()["22"]["sub"] == [target]


def test_empty_normalized_model_name_cannot_match_absent_global_name():
    import llm_actions

    member = NS(id=3, name="seva", display_name="Seva", global_name=None)
    assert llm_actions.resolve(("@",), member, [], [member]) == []


@pytest.mark.parametrize("invalid", ["bot", "unresolved"])
@pytest.mark.parametrize("route", ["lobby", "role", "model"])
def test_invalid_raw_mention_never_falls_back_to_author_or_reply(conversation, invalid, route):
    c = conversation
    enable_mid_role(c)
    before = c.saved()
    tag = "<@!7>" if invalid == "bot" else "<@999>"
    mentioned = [NS(id=7, bot=True)] if invalid == "bot" else []
    replied = Mock(spec=discord.Member, id=3, bot=False, display_name="Twin")
    text = {"lobby": f"Олег, переведи {tag} в запас", "role": f"Олег, дай {tag} мид",
            "model": f"Олег, резерв для {tag}"}[route]
    action = {"type": "lobby", "to": "sub", "who": ["автор"]} if route == "model" else None

    async def scenario():
        async def send():
            await c.dispatch(text, action=action, mentions=mentioned, reply_target=replied if route == "lobby" else None)
        c.chat.store.data["modes"] = {"7": chat.MODE_OFF}
        await send()
        assert c.replies == [] and c.saved() == before and not c.people[0].roles
        c.chat.store.data["modes"]["7"] = chat.MODE_CALLED
        await send()
        await send()
    asyncio.run(scenario())
    assert c.saved() == before and not c.people[0].roles
    assert len(c.replies) == 1 and "@" in c.replies[0]


def test_period_after_destination_does_not_change_self_request(conversation):
    c = conversation
    asyncio.run(c.dispatch("Олег, запиши меня в запас."))
    assert c.saved()["22"]["sub"] == [1]


def test_lobby_vocabulary_cannot_hide_an_unresolved_group_member(conversation):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch("Олег, переведи Seva и Игрока в запас"))
    assert c.saved() == before and "@" in c.replies[-1]


def test_failed_post_redraw_still_confirms_the_committed_roster(conversation, monkeypatch):
    import aiohttp

    c = conversation
    monkeypatch.setattr(c.lobbies, "refresh_post", AsyncMock(side_effect=aiohttp.ClientConnectionError()))
    asyncio.run(c.dispatch("Олег, переведи Seva в запас"))
    assert c.saved()["22"]["sub"] == [4] and "Seva" in c.replies[-1] and "запас" in c.replies[-1]


@pytest.mark.parametrize("targets", ["Олега и Seva", "Seva и Олега", "Олега, Seva", "Seva, Олега",
                                     "Олега, <@4>", "<@4>, Олега", "Сборка, <@4>", "<@4>, Сборка"])
def test_entire_coordinated_list_is_resolved_in_either_order(conversation, targets):
    c = conversation
    before = c.saved()
    mentions = [c.people[3]] if "<@4>" in targets else []
    asyncio.run(c.dispatch(f"Олег, переведи {targets} в запас.", mentions=mentions))
    assert c.saved() == before and "@" in c.replies[-1]


@pytest.mark.parametrize("targets", ["user3 и Seva", "user3, Seva"])
def test_clear_plain_name_lists_keep_both_recipients(conversation, targets):
    c = conversation
    asyncio.run(c.dispatch(f"Олег, переведи {targets} в запас."))
    assert c.saved()["22"]["sub"] == [3, 4]


def test_tagged_request_with_commentary_is_executed(conversation):
    # Со скриншота: тег, мат и пояснение вокруг просьбы — просьба понятна, уточнять нечего.
    c = conversation
    asyncio.run(c.dispatch("олег <@4> ебаного запиши в основной состав он овощ не может кнопку нажать",
                           mentions=[c.people[3]]))
    assert 4 in c.saved()["22"]["in"] and "@" not in c.replies[-1]


@pytest.mark.parametrize("text", [
    "олег запиши меня в состав вместо <@4>",
    "олег не переводи <@4> в запас, он сам",
    "олег запиши <@4> в состав, а то он в запасе",
    "олег запиши <@4> в состав и убери Seva",
])
def test_commentary_that_changes_the_request_still_asks(conversation, text):
    c = conversation
    before = c.saved()
    asyncio.run(c.dispatch(text, mentions=[c.people[3]]))
    assert c.saved() == before and "@" in c.replies[-1]


def test_answering_who_with_a_tag_finishes_the_request(conversation):
    c = conversation

    async def scenario():
        await c.dispatch("Олег, переведи Twin в основной состав", event_id=31)
        assert "Кого именно" in c.replies[-1]
        # Чужой тег не доделывает чужую просьбу.
        await c.dispatch("<@4>", mentions=[c.people[3]], author=2, event_id=32)
        assert 4 not in c.saved()["22"]["in"]
        await c.dispatch("<@4>", mentions=[c.people[3]], event_id=33)
        assert 4 in c.saved()["22"]["in"]
        # Второй раз тот же тег — уже обычное сообщение.
        await c.dispatch("<@3>", mentions=[c.people[2]], event_id=34)
        assert 3 not in c.saved()["22"]["in"]

    asyncio.run(scenario())


def test_echoed_chat_transcript_is_not_sent():
    echo = ("Føxý (Дениска): ЧТОООО Føxý (Дениска): АХХААХ FruzyPore (Гера): У олега шиза началась "
            "Олег (ты): Костяныч в основном составе, а ты в запасе.")
    assert chat.pick_variant(json.dumps({"reply": echo}, ensure_ascii=False)) == \
        "Костяныч в основном составе, а ты в запасе."
    assert chat.pick_variant("Føxý: ЧТО FruzyPore (Гера): лол Дениска: ахах") is None
    assert chat.pick_variant("Вывод: банить Ари. Сбор в 19:30.") == "Вывод: банить Ари. Сбор в 19:30."


def test_leaked_instructions_and_masks_are_not_sent():
    assert chat.pick_variant('{"reply": "ну вот █ Упс, я начала с «а ещё…», так что тут только Гера"}') is None
    assert chat.pick_variant('{"variants": ["Упс, я начала с «а ещё…»", "Гера, держи винрейт"], "best": 0}') == \
        "Гера, держи винрейт"
