import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import config
from cogs import lobby
from cogs.mvp import MvpPolls
from cogs.stats import StatsCog
from stats import Stats


GUILD_ID = 4
CHANNEL_ID = 9
LOBBY_ID = 777
NAMES = {11: "Лиса", 12: "Белый шум", 13: "Night_Owl", 14: "Рысь"}


class Message:
    def __init__(self, channel, message_id, content=None, **options):
        self.id = message_id
        self.channel = channel
        self.guild = channel.guild
        self.author = channel.author
        self.created_at = datetime.fromtimestamp(time.time(), timezone.utc)
        self.content = content or ""
        self.options = options

    @property
    def embeds(self):
        embed = self.options.get("embed")
        return [embed] if embed is not None else []

    @property
    def text(self):
        pieces = [self.content]
        for embed in self.embeds:
            pieces.extend([embed.title or "", embed.description or ""])
            pieces.extend(field.value for field in embed.fields)
        return " ".join(pieces)

    async def edit(self, **changes):
        if "content" in changes:
            self.content = changes.pop("content") or ""
        self.options.update(changes)
        return self


class Channel:
    id = CHANNEL_ID

    def __init__(self, guild):
        self.guild = guild
        self.author = guild.me
        self.can_read_history = True
        self.can_send = True
        self.sent = []

    async def send(self, content=None, **options):
        if not self.can_send:
            response = SimpleNamespace(status=403, reason="Forbidden")
            raise discord.Forbidden(response, {"code": 50013, "message": "Missing Permissions"})
        message = Message(self, 1000 + len(self.sent), content, **options)
        self.sent.append(message)
        return message

    def get_partial_message(self, message_id):
        return next(message for message in self.sent if message.id == message_id)

    async def fetch_message(self, message_id):
        return self.get_partial_message(message_id)

    def permissions_for(self, member):
        assert member == self.guild.me
        return discord.Permissions(read_message_history=self.can_read_history, send_messages=self.can_send)

    async def history(self, *, after, before, oldest_first, limit):
        if not self.can_read_history:
            return
        messages = self.sent if oldest_first else reversed(self.sent)
        matches = [m for m in messages if after <= m.created_at <= before]
        for message in matches[:limit]:
            yield message


class Match:
    def __init__(self, members):
        self.guild = SimpleNamespace(id=GUILD_ID, get_member=members.get, me=SimpleNamespace(id=500))
        self.channel = Channel(self.guild)
        self.lobby_message = Message(self.channel, LOBBY_ID)
        self.bot = SimpleNamespace(
            user=self.channel.author,
            get_guild=lambda i: self.guild if i == GUILD_ID else None,
            get_channel=lambda i: self.channel if i == CHANNEL_ID else None,
            add_view=Mock(),
        )
        self.stats_cog = StatsCog(self.bot)
        self.stats_cog.stats.load()
        self.stats_cog.wallets.load()
        self.lobby = lobby.Lobby(self.bot)
        self.lobby.mvp = MvpPolls(self.bot, self.stats_cog.stats)
        self.bot.get_cog = {"Lobby": self.lobby, "Stats": self.stats_cog}.get
        self.lobby.store.data[str(LOBBY_ID)] = {
            "author_id": 11, "teams": [[11, 12], [13, 14]], "round": 1, "results": [],
            "kind": "custom", "channel_id": CHANNEL_ID, "series": 3, "stage": lobby.STAGE_DONE,
            "time": "сейчас", lobby.STATUS_IN: list(NAMES), lobby.STATUS_SUB: [], lobby.STATUS_OUT: [],
        }

    def interaction(self, voter, message):
        followups = []

        async def send(content=None, **options):
            reply = Message(self.channel, 2000 + len(followups), content, **options)
            followups.append(reply)
            return reply

        return SimpleNamespace(
            client=self.bot, guild=self.guild, guild_id=GUILD_ID, channel=self.channel,
            channel_id=CHANNEL_ID, message=message, user=SimpleNamespace(id=voter),
            response=SimpleNamespace(
                defer=AsyncMock(), edit_message=message.edit, send_message=send, is_done=lambda: False,
            ),
            followup=SimpleNamespace(send=send), edit_original_response=AsyncMock(), replies=followups,
        )

    async def report(self):
        event = self.interaction(11, self.lobby_message)
        await lobby.report_result(event, LOBBY_ID, 0)
        return event

    @property
    def game(self):
        return self.stats_cog.stats.game(GUILD_ID, 1)

    def restart(self):
        previous = self.stats_cog.stats
        self.stats_cog.stats = Stats(previous.store.path)
        self.stats_cog.stats.load()
        self.bot.add_view.reset_mock()
        self.lobby.mvp = MvpPolls(self.bot, self.stats_cog.stats)
        self.lobby.mvp.restore()

    async def vote(self, voter, candidate, *, view=None):
        card = self.channel.sent[0]
        buttons = (view or card.options["view"]).children
        button = next(b for b in buttons if b.custom_id.endswith(f":{candidate}"))
        await button.callback(self.interaction(voter, card))

    async def expire(self):
        self.game["mvp_poll"]["ends_at"] = 1
        await self.stats_cog.stats.store.save()

    def awards(self):
        return {uid: self.stats_cog.stats.player(GUILD_ID, uid).mvp for uid in NAMES}


@pytest.fixture
def match(tmp_path, monkeypatch, make_member):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "MVP_VOTE_MINUTES", 5)
    return Match({uid: make_member(uid, name=name) for uid, name in NAMES.items()})


def test_result_posts_one_public_card_with_named_buttons_and_private_undo(match):
    async def scenario():
        interaction = await match.report()
        assert len(match.channel.sent) == 1
        card = match.channel.sent[0]
        assert isinstance(card.options["embed"], discord.Embed)
        assert card.options["nonce"]
        view = card.options["view"]
        assert view.is_persistent()
        assert all(isinstance(item, discord.ui.Button) for item in view.children)
        assert {int(b.custom_id.rsplit(":", 1)[1]): b.label for b in view.children} == NAMES
        assert match.game["mvp_poll"]["card_id"] == card.id
        assert all(reply.options.get("ephemeral") for reply in interaction.replies)
        assert any(isinstance(reply.options.get("view"), lobby.UndoResultView) for reply in interaction.replies)

    asyncio.run(scenario())


def test_only_match_players_can_vote_for_others_and_replace_their_vote_after_restart(match):
    async def scenario():
        await match.report()
        card = match.channel.sent[0]
        await match.vote(99, 11)
        await match.vote(11, 11)
        assert match.game["mvp_poll"]["votes"] == {}
        await match.vote(11, 13)
        match.restart()
        assert match.game["mvp_poll"]["votes"] == {"11": 13}
        registered = match.bot.add_view.call_args
        assert registered.kwargs["message_id"] == card.id
        view = registered.args[0]
        assert view.is_persistent()
        await match.vote(11, 12, view=view)
        await match.vote(13, 12, view=view)
        assert match.game["mvp_poll"]["votes"] == {"11": 12, "13": 12}
        assert len(match.channel.sent) == 1
        await match.expire()
        match.restart()
        view = match.bot.add_view.call_args.args[0]
        await match.lobby.mvp.tick()
        assert match.game["mvp"] == [12]
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id
        assert match.awards() == {11: 0, 12: 1, 13: 0, 14: 0}
        await match.vote(14, 11, view=view)
        match.restart()
        await match.lobby.mvp.tick()
        assert match.game["mvp_poll"]["votes"] == {"11": 12, "13": 12}
        assert match.awards() == {11: 0, 12: 1, 13: 0, 14: 0}
        assert len(match.channel.sent) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(("ballots", "eligible", "winner_count"), [
    ([], set(), 0),
    ([(11, 12), (11, 13)], set(), 0),
    ([(11, 13), (12, 14)], {13, 14}, 2),
    ([(11, 12), (12, 13), (13, 11)], {11, 12, 13}, 2),
], ids=["zero-voters", "one-voter-revotes", "two-tied", "draw-among-three-leaders"])
def test_deadline_publishes_separate_result_and_persists_only_eligible_awards(match, ballots, eligible, winner_count):
    async def scenario():
        await match.report()
        card = match.channel.sent[0]
        view = card.options["view"]
        for voter, candidate in ballots:
            await match.vote(voter, candidate)
        assert len(match.channel.sent) == 1
        before_deadline = dict(match.game["mvp_poll"]["votes"])
        await match.expire()
        await asyncio.gather(match.vote(14, 12, view=view), match.lobby.mvp.tick())
        await match.lobby.mvp.tick()
        assert match.game["mvp_poll"]["votes"] == before_deadline
        assert len(match.channel.sent) == 2
        result = match.channel.sent[1]
        assert result.id != card.id and result.id == match.game["mvp_poll"]["result_id"]
        assert result.embeds[0].url == f"https://discord.com/channels/{GUILD_ID}/{CHANNEL_ID}/{card.id}"
        assert result.options["nonce"] and result.options["nonce"] != card.options["nonce"]
        winners = set(match.game.get("mvp") or [])
        assert winners <= eligible and len(winners) == winner_count
        for uid in winners:
            assert NAMES[uid] in result.text.replace("\\", "") or f"<@{uid}>" in result.text
        expected = {uid: int(uid in winners) for uid in NAMES}
        assert match.awards() == expected
        match.restart()
        await match.lobby.mvp.tick()
        assert set(match.game.get("mvp") or []) == winners
        assert match.awards() == expected
        assert len(match.channel.sent) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_edit", [None, 0, 1], ids=["delivered", "retry-match-card", "retry-result-card"])
def test_last_vote_announces_immediately_and_undo_retracts_both_awards_and_messages(match, monkeypatch, failed_edit):
    async def scenario():
        report = await match.report()
        undo_reply = next(r for r in report.replies if isinstance(r.options.get("view"), lobby.UndoResultView))
        poll_view = match.channel.sent[0].options["view"]
        for voter, candidate in [(11, 12), (13, 12), (12, 11)]:
            await match.vote(voter, candidate)
        assert len(match.channel.sent) == 1
        await match.vote(14, 11)
        assert len(match.channel.sent) == 2
        assert set(match.game["mvp"]) == {11, 12}
        assert match.awards() == {11: 1, 12: 1, 13: 0, 14: 0}
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id
        undo = undo_reply.options["view"].children[0]
        with monkeypatch.context() as patch:
            if failed_edit is not None:
                message = match.channel.sent[failed_edit]
                patch.setattr(message, "edit", AsyncMock(side_effect=OSError("Discord unavailable")))
            await undo.callback(match.interaction(11, undo_reply))
            if failed_edit is not None:
                assert "отмен" not in message.text.lower()
        await match.vote(13, 14, view=poll_view)
        match.restart()
        await match.lobby.mvp.tick()
        assert match.game is None
        assert match.awards() == {11: 0, 12: 0, 13: 0, 14: 0}
        assert len(match.channel.sent) == 2
        assert all(m.options.get("view") is None for m in match.channel.sent)
        assert all("отмен" in m.text.lower() for m in match.channel.sent)

    asyncio.run(scenario())


@pytest.mark.parametrize("lost_receipt", [False, True], ids=["failed-send", "sent-but-response-lost"])
def test_restart_recovers_interrupted_result_delivery_once(match, monkeypatch, lost_receipt):
    async def scenario():
        await match.report()
        await match.vote(11, 12)
        await match.vote(13, 12)
        await match.expire()
        send = match.channel.send

        async def broken_send(*args, **kwargs):
            if lost_receipt:
                await send(*args, **kwargs)
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(match.channel, "send", broken_send)
            await match.lobby.mvp.tick()
        initial_count = 2 if lost_receipt else 1
        assert len(match.channel.sent) == initial_count
        match.restart()
        match.channel.can_read_history = False
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == initial_count
        assert not match.game["mvp_poll"].get("result_id")
        match.channel.can_read_history = True
        await match.lobby.mvp.tick()
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 2
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id
        assert match.awards() == {11: 0, 12: 1, 13: 0, 14: 0}

    asyncio.run(scenario())


@pytest.fixture
def clock(monkeypatch):
    wall_clock = Mock(return_value=1_800_000_000)
    monkeypatch.setattr(time, "time", wall_clock)
    return wall_clock


def test_missing_send_permission_announces_match_then_opens_full_ballot_after_restart(match, clock):
    async def scenario():
        match.channel.can_send = False
        report = await match.report()
        public = [reply for reply in report.replies if not reply.options.get("ephemeral")]
        assert len(public) == 1
        notice = public[0]
        assert notice.options.get("view") is None
        assert "син" in notice.text.lower() and "побед" in notice.text.lower()
        assert "mvp" in notice.text.lower() or "голос" in notice.text.lower()
        assert "разреш" in notice.text.lower() or "прав" in notice.text.lower()
        assert any(isinstance(reply.options.get("view"), lobby.UndoResultView) and reply.options.get("ephemeral")
                   for reply in report.replies)
        assert not match.game["mvp_poll"].get("card_id")
        assert match.game["mvp_poll"]["votes"] == {}
        assert match.channel.sent == []

        match.restart()
        clock.return_value += 7200
        await match.lobby.mvp.tick()
        assert match.channel.sent == []
        assert not match.game["mvp_poll"].get("closed")
        match.channel.can_send = True
        clock.return_value += 600
        await match.lobby.mvp.tick()
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 1
        card = match.channel.sent[0]
        assert match.game["mvp_poll"]["card_id"] == card.id
        assert {button.label for button in card.options["view"].children} == set(NAMES.values())
        assert match.game["mvp_poll"]["ends_at"] == clock.return_value + 300
        clock.return_value += 299
        await match.vote(11, 12)
        await match.vote(13, 12)
        assert match.game["mvp_poll"]["votes"] == {"11": 12, "13": 12}
        assert len(match.channel.sent) == 1
        clock.return_value += 1
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 2
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id
        assert match.game["mvp"] == [12]
        assert match.awards()[12] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(("http_delay", "restart_delay"), [(0, 90), (0, 7200), (600, 90)],
                         ids=["before-deadline", "after-deadline", "rate-limited"])
def test_initial_card_lost_receipt_keeps_original_deadline_after_restart(match, clock, monkeypatch, http_delay, restart_delay):
    async def scenario():
        sent_at = clock.return_value + http_delay
        send = match.channel.send

        async def send_without_receipt(*args, **kwargs):
            clock.return_value += http_delay
            await send(*args, **kwargs)
            raise TimeoutError("Discord accepted the message but the response was lost")

        with monkeypatch.context() as patch:
            patch.setattr(match.channel, "send", send_without_receipt)
            await match.report()
        assert len(match.channel.sent) == 1
        card = match.channel.sent[0]
        assert card.options["view"] is not None
        assert not match.game["mvp_poll"].get("card_id")
        clock.return_value += restart_delay
        match.restart()
        await match.lobby.mvp.tick()
        assert match.game["mvp_poll"]["card_id"] == card.id
        assert match.game["mvp_poll"]["ends_at"] == sent_at + 300
        if restart_delay < 300:
            assert len(match.channel.sent) == 1
            assert f"<t:{sent_at + 300}:R>" in card.text
            restored = match.bot.add_view.call_args
            assert restored.kwargs["message_id"] == card.id
            await match.vote(11, 13, view=restored.args[0])
            assert match.game["mvp_poll"]["votes"] == {"11": 13}
            clock.return_value = sent_at + 300
        await match.lobby.mvp.tick()
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 2
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id
        assert match.channel.sent[0].options.get("view") is None

    asyncio.run(scenario())


@pytest.mark.parametrize("network_failure", [False, True], ids=["delayed-discord-send", "failed-first-attempt"])
def test_ballot_displays_full_deadline_from_actual_discord_publication(match, clock, monkeypatch, network_failure):
    async def scenario():
        send = match.channel.send

        async def first_attempt(*args, **kwargs):
            if network_failure:
                raise OSError("Connection lost before Discord received the request")
            clock.return_value += 600
            return await send(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(match.channel, "send", first_attempt)
            await match.report()
        if network_failure:
            assert match.channel.sent == []
            clock.return_value += 7200
            match.restart()
            await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 1
        card = match.channel.sent[0]
        deadline = int(card.created_at.timestamp()) + 300
        assert match.game["mvp_poll"]["ends_at"] == deadline
        assert f"<t:{deadline}:R>" in card.text
        clock.return_value = deadline - 1
        await match.vote(11, 12)
        assert match.game["mvp_poll"]["votes"] == {"11": 12}
        assert len(match.channel.sent) == 1
        clock.return_value = deadline
        await match.lobby.mvp.tick()
        assert len(match.channel.sent) == 2
        assert match.game["mvp_poll"]["result_id"] == match.channel.sent[1].id

    asyncio.run(scenario())
