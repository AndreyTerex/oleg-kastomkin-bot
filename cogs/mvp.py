"""Persistent player ballots attached to the match result."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from collections import Counter
from datetime import datetime, timezone

import aiohttp
import discord

from storage import async_atomic

log = logging.getLogger("scrimbot.mvp")
DELIVERY_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)


class MissingMessageHistory(PermissionError):
    """Discord cannot confirm whether an interrupted send already succeeded."""


def mvp_winners(votes: dict) -> list[int]:
    """All candidates tied for first, before the two-award limit."""
    counts = Counter(votes.values())
    top = max(counts.values(), default=0)
    return sorted(uid for uid, count in counts.items() if count == top)


def new_poll(guild, teams, channel_id, title, description, minutes):
    names = {}
    for team in teams:
        for uid in team:
            member = guild.get_member(uid)
            names[str(uid)] = member.display_name if member else f"Игрок · {uid}"
    return {
        "teams": [list(team) for team in teams], "names": names, "channel_id": channel_id,
        "title": title, "description": description, "ends_at": int(time.time() + minutes * 60),
        "votes": {},
    }


def match_card(poll, side, marker):
    embed = discord.Embed(title=poll["title"], description=poll["description"],
                          colour=(0x5865F2, 0xD94854)[side])
    if poll.get("closed"):
        embed.add_field(name="MVP", value="Голосование завершено.", inline=False)
    else:
        embed.add_field(
            name="Кто вытащил катку?",
            value=f"Нажми на имя другого игрока. До конца голосования выбор можно изменить.\n"
                  f"Проголосовали **{len(poll['votes'])}/{len(poll['names'])}** · "
                  f"нужны минимум двое · итоги <t:{poll['ends_at']}:R>.",
            inline=False,
        )
    return embed.set_footer(text=marker)


def result_card(game, marker):
    poll = game["mvp_poll"]
    winners = game.get("mvp") or []
    total = len(poll["votes"])
    if winners:
        names = " и ".join(f"**{discord.utils.escape_markdown(poll['names'][str(uid)])}**" for uid in winners)
        score = sum(uid == winners[0] for uid in poll["votes"].values())
        description = f"{names}\n" + (f"Голосов за каждого — {score}." if len(winners) == 2
                                       else f"Голосов за игрока — {score}.")
        if poll.get("draw"):
            description += f"\nПервое место разделили {poll['draw']} игроков. Двоих выбрал жребий."
    else:
        description = ("Никто не проголосовал." if not total else "Проголосовал один участник.") + " Для MVP нужны двое."
    embed = discord.Embed(title=f"⭐ MVP · катка {game['round']}", description=description,
                          colour=0xE0AD42 if winners else 0x747F8D)
    return embed.set_footer(text=f"Проголосовали {total} из {len(poll['names'])} · {marker}")


class PlayerTiles(discord.ui.View):
    def __init__(self, polls, key, poll):
        super().__init__(timeout=None)
        self.lock = asyncio.Lock()
        self.shown_count = 0
        self.reporting_webhook = None
        self.latest_webhook = None
        row = 0
        for side, team in enumerate(poll["teams"]):
            for index, uid in enumerate(team):
                button = discord.ui.Button(
                    label=poll["names"][str(uid)][:80], row=row + index // 5,
                    style=(discord.ButtonStyle.primary, discord.ButtonStyle.danger)[side],
                    custom_id=f"mvp:{key[0]}:{key[1]}:{uid}",
                )
                async def cast(interaction, candidate=uid):
                    await polls.vote(key, interaction, candidate)
                button.callback = cast
                self.add_item(button)
            row += (len(team) + 4) // 5


class MvpPolls:
    def __init__(self, bot, stats):
        self.bot = bot
        self.stats = stats
        self.active: dict[tuple[int, int], PlayerTiles] = {}
        self.retractions: set[tuple[int, int]] = set()

    def track(self, key, poll):
        if key not in self.active:
            self.active[key] = PlayerTiles(self, key, poll)
        return self.active[key]

    def forget(self, key):
        view = self.active.pop(key, None)
        if view:
            view.stop()

    def restore(self):
        for guild_id in self.stats.guild_ids():
            guild = self.stats.store.data[str(guild_id)]
            self.retractions.update((guild_id, int(gid)) for gid in guild.get("mvp_retractions", {}))
            for game in guild.get("games", []):
                poll = game.get("mvp_poll")
                if poll and not poll.get("delivered"):
                    view = self.track((guild_id, game["id"]), poll)
                    if poll.get("card_id"):
                        self.bot.add_view(view, message_id=poll["card_id"])

    async def vote(self, key, interaction, candidate):
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = self.active.get(key)
        reply = "Голосование уже закрыто."
        if view:
            async with view.lock:
                # Interactions can still post a public follow-up in channels where direct sends are denied.
                view.latest_webhook = interaction.followup
                game = self.stats.game(*key)
                poll = game and game["mvp_poll"]
                if (poll and not poll.get("closed") and time.time() < poll["ends_at"]
                        and len(poll["votes"]) < len(poll["names"])):
                    voter = str(interaction.user.id)
                    if voter not in poll["names"] or str(candidate) not in poll["names"]:
                        reply = "Голосуют только участники этой катки."
                    elif voter == str(candidate):
                        reply = "За себя нельзя. Кто из остальных затащил?"
                    else:
                        changed = voter in poll["votes"]
                        async with async_atomic(self.stats.store):
                            poll["votes"][voter] = candidate
                        name = discord.utils.escape_markdown(poll["names"][str(candidate)])
                        reply = ("Теперь твой выбор" if changed else "Твой голос") + f" — **{name}**."
        try:
            await interaction.followup.send(reply, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        finally:
            if view:
                try:
                    await self.update_if_due(key)
                except DELIVERY_ERRORS as error:
                    log.warning("MVP %s: обновление карточки отложено (%s)", key, type(error).__name__)

    async def update_if_due(self, key):
        game = self.stats.game(*key)
        if not game:
            self.forget(key)
            return
        poll = game["mvp_poll"]
        view = self.active.get(key)
        if view and (not poll.get("card_id") or poll.get("closed") or time.time() >= poll["ends_at"]
                or view.shown_count != len(poll["votes"])
                or len(poll["votes"]) == len(poll["names"])):
            await self.sync(key)

    async def tick(self):
        for key in list(self.retractions):
            await self.retract(key)
        for key in list(self.active):
            try:
                await self.update_if_due(key)
            except DELIVERY_ERRORS as error:
                log.warning("MVP %s: доставка отложена (%s)", key, type(error).__name__)

    def remember_undo(self, key, poll, round_no):
        """Called inside the same transaction that removes the game and revokes its awards."""
        messages = [poll[k] for k in ("card_id", "result_id") if poll.get(k)]
        marker = f"Матч №{key[1]}"
        attempts = []
        if "card_attempt" in poll:
            attempts.append([poll["card_attempt"], poll["title"], marker])
        if "result_attempt" in poll:
            result = result_card({"round": round_no, "mvp_poll": poll}, marker)
            attempts.append([poll["result_attempt"], result.title, result.footer.text])
        if messages or attempts:
            guild = self.stats.store.data[str(key[0])]
            guild.setdefault("mvp_retractions", {})[str(key[1])] = {
                "channel": poll["channel_id"], "messages": messages, "round": round_no, "attempts": attempts,
            }

    async def retract(self, key, original=None):
        pending = self.stats.store.data[str(key[0])].get("mvp_retractions", {})
        record = pending.get(str(key[1]))
        if not record:
            return
        self.retractions.add(key)
        try:
            channel = self.bot.get_channel(record["channel"]) or await self.bot.fetch_channel(record["channel"])
            changes = {"content": f"↩️ Результат катки {record['round']} отменён.", "embed": None, "view": None}
            for mid in record["messages"]:
                message = original if original and original.id == mid else channel.get_partial_message(mid)
                try:
                    await message.edit(**changes)
                except discord.NotFound:
                    continue
            for attempt in record["attempts"]:
                found = await self.find_sent(channel, *attempt)
                if found is not None:
                    await found.edit(**changes)
        except discord.NotFound:
            pass  # The entire channel was deleted.
        except DELIVERY_ERRORS as error:
            log.warning("MVP %s: отметка отмены отложена (%s)", key, type(error).__name__)
            return
        async with async_atomic(self.stats.store):
            pending.pop(str(key[1]), None)
        self.retractions.discard(key)

    async def sync(self, key, channel=None, followup=None):
        view = self.active.get(key)
        if not view:
            return None
        async with view.lock:
            game = self.stats.game(*key)
            if not game:
                self.forget(key)
                return None
            poll = game["mvp_poll"]
            if not poll.get("closed") and (time.time() >= poll["ends_at"] or len(poll["votes"]) == len(poll["names"])):
                async with async_atomic(self.stats.store):
                    leaders = mvp_winners(poll["votes"]) if len(poll["votes"]) >= 2 else []
                    if len(leaders) > 2:
                        poll["draw"] = len(leaders)
                        leaders = sorted(secrets.SystemRandom().sample(leaders, 2))
                    if leaders:
                        await self.stats.set_mvp(*key, leaders)
                    poll["closed"] = True

            channel = channel or self.bot.get_channel(poll["channel_id"])
            if channel is None:
                channel = await self.bot.fetch_channel(poll["channel_id"])
            side = 0 if poll["teams"][0] == game["winners"] else 1
            marker = f"Матч №{key[1]}"
            if followup is not None:
                view.reporting_webhook = view.latest_webhook = followup
            if not poll.get("card_id"):
                card = await self.send_once(key, poll, channel, "card", match_card(poll, side, marker),
                                            view=None if poll.get("closed") else view, followup=view.latest_webhook)
            else:
                card = channel.get_partial_message(poll["card_id"])
            if poll.get("closed") and not poll.get("delivered"):
                if not poll.get("result_id"):
                    result = result_card(game, marker)
                    result.url = f"https://discord.com/channels/{key[0]}/{poll['channel_id']}/{card.id}"
                    await self.send_once(key, poll, channel, "result", result, followup=view.latest_webhook)
                try:
                    await self.edit_card(card, view, embed=match_card(poll, side, marker), view=None)
                except discord.NotFound:
                    pass  # The separate result is already visible.
                async with async_atomic(self.stats.store):
                    poll["delivered"] = True
                self.forget(key)
            elif not poll.get("closed") and view.shown_count != len(poll["votes"]):
                await self.edit_card(card, view, embed=match_card(poll, side, marker))
                view.shown_count = len(poll["votes"])
            return card

    @staticmethod
    async def edit_card(card, tiles, **changes):
        try:
            await card.edit(**changes)
        except discord.Forbidden:
            if tiles.reporting_webhook is None:
                raise
            await tiles.reporting_webhook.edit_message(card.id, **changes)

    async def find_sent(self, channel, attempted, title, footer):
        if not channel.permissions_for(channel.guild.me).read_message_history:
            raise MissingMessageHistory("Для сверки доставки MVP нужно право «Читать историю сообщений».")
        after = datetime.fromtimestamp(attempted - 2, timezone.utc)
        before = datetime.fromtimestamp(attempted + 300, timezone.utc)
        async for message in channel.history(after=after, before=before, oldest_first=True, limit=None):
            if (message.author.id == self.bot.user.id and message.embeds
                    and message.embeds[0].footer.text == footer and message.embeds[0].title == title):
                return message
        return None

    async def send_once(self, key, poll, channel, kind, embed, *, followup=None, **options):
        # If Discord accepted a previous attempt just before a crash, recover its ID before posting again.
        stamp = f"{kind}_attempt"
        message = None
        if stamp in poll:
            message = await self.find_sent(channel, poll[stamp], embed.title, embed.footer.text)
            if message and options.get("view") is not None:
                self.bot.add_view(options["view"], message_id=message.id)
        if message is None:
            async with async_atomic(self.stats.store):
                poll[stamp] = time.time()
            nonce = hashlib.blake2s(f"mvp:{key[0]}:{key[1]}:{kind}".encode(), digest_size=12).hexdigest()
            options.update(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            try:
                message = await channel.send(nonce=nonce, **options)
            except discord.Forbidden:
                try:
                    if followup is None:
                        raise
                    message = await followup.send(wait=True, ephemeral=False, **options)
                except (discord.Forbidden, discord.NotFound):
                    # Explicit rejections leave nothing to reconcile on the next attempt.
                    async with async_atomic(self.stats.store):
                        poll.pop(stamp, None)
                    raise
        async with async_atomic(self.stats.store):
            poll[f"{kind}_id"] = message.id
            poll.pop(stamp, None)
        return message
