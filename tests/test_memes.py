import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from cogs.memes import Memes
from memes import CACHE_TTL, MemeCache, parse_feed, topic_matches
from storage import JsonStore


NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
DID = "did:plc:" + "a" * 24
IMAGE = f"https://cdn.bsky.app/img/feed_thumbnail/plain/{DID}/bafk" + "a" * 50
JOKE = ('{"headings":[],"format":"comic_strip","evidence":"Two drawn panels show a shield vanishing into a slime",'
        '"kind":"visual_joke","confidence":"high","setup":"The player equips a huge shield",'
        '"punchline":"The tiny slime swallows the shield whole"}')


@pytest.mark.parametrize("changes", [
    {"headings": ["My Game of the Year (1962–1991)"]},
    {"headings": ["MY GAME OF THE YEAR", "1962", "1963", "1964"]},
    {"format": "cover_grid"}, {"format": "tier_list"}, {"format": "screenshot"},
    {"format": "funny"}, {"evidence": "meme"}, {"headings": None},
    {"evidence": "A grid of video game covers is organized by year"},
])
def test_image_inventory_overrides_confident_but_invented_punchline(vision, changes):
    from memes import review_image
    verdict = {**json.loads(JOKE), **changes}
    vision.complete.return_value = NS(text=json.dumps(verdict))
    assert asyncio.run(review_image(vision, IMAGE)) is False


def test_gemini_markdown_wrapped_verdict(vision):
    from memes import review_image

    vision.complete.return_value = NS(text="```json\n" + JOKE + "\n```")
    assert asyncio.run(review_image(vision, IMAGE)) is True


@pytest.fixture
def vision(monkeypatch):
    import memes
    monkeypatch.setattr(memes, "fetch_thumbnail", AsyncMock(return_value=(b"public-thumbnail", "image/jpeg")),
                        raising=False)
    return NS(providers=[NS(name="gemini", scarce=False)], complete=AsyncMock(return_value=NS(text=JOKE)))


def entry(key, text, *, likes=11, ago=1, labels=None, media="images"):
    stamp = (NOW - timedelta(days=ago)).isoformat()
    return {"post": {
        "uri": f"at://{DID}/app.bsky.feed.post/{key}",
        "author": {"did": DID},
        "record": {"text": text, "createdAt": stamp},
        "indexedAt": stamp,
        "likeCount": likes,
        "labels": labels or [],
        "embed": {"$type": f"app.bsky.embed.{media}#view", "images": [{"alt": "comic", "thumb": IMAGE}]},
    }}


def test_public_feed_requires_fresh_popular_permalink_and_filters_unsafe_posts():
    rows = [
        entry("fresh1234", "League of Legends meme"),
        entry("other1234", "minecraft meme", likes=500),
        entry("older1234", "League of Legends meme", ago=10),
        entry("unpop1234", "League of Legends meme", likes=1),
        entry("adult1234", "League of Legends meme", labels=[{"val": "porn"}]),
        entry("video1234", "League of Legends meme", media="video"),
        entry("crude1234", "League of Legends hentai meme"),
        entry("fake1234", "League of Legends meme"),
        {"post": {"record": []}},
    ]
    rows[-2]["post"]["uri"] += "?redirect=https://somewhere.example"
    pool = parse_feed({"feed": rows}, now=NOW)
    assert len(pool) == 2
    cache = MemeCache()
    cache.sources["feed"] = (100, pool)
    selected = cache.choose("мем про Лигу легенд", now=NOW, tick=110)
    assert selected.url == f"https://bsky.app/profile/{DID}/post/fresh1234"
    assert selected.image == IMAGE
    assert cache.choose("наука", now=NOW, tick=110) is None
    assert cache.choose("мем про Лигу легенд", now=NOW, tick=100 + CACHE_TTL + 1) is None
    assert cache.choose("Лига легенд", now=NOW, tick=110, excluded={selected.url}) is None


def test_existing_chat_handler_contract_and_quiz_cooldown(monkeypatch, tmp_path, vision):
    import cogs.memes as module

    opted_out = set()
    chat = NS(client=vision, mode_for=lambda channel: channel.mode, is_quiet=lambda _channel: False,
              opted_out=lambda author: author in opted_out, store=JsonStore(tmp_path / "oleg.json"))
    me = NS(id=100)
    cog = Memes(NS(user=me, get_cog=lambda name: chat if name == "Chat" else None))
    permissions = lambda _member: NS(send_messages=True, embed_links=True)
    guild = NS(id=3, me=me)
    channel = NS(id=1, guild=guild, mode="called", send=AsyncMock(), permissions_for=permissions)
    quiz_channel = NS(id=2, guild=guild, mode="chatty", send=AsyncMock(), permissions_for=permissions)
    second_channel = NS(id=4, guild=guild, mode="off", send=AsyncMock(), permissions_for=permissions)
    clock = 1000
    monkeypatch.setenv("OLEG_MEMES", "1")
    monkeypatch.setattr(module.time, "monotonic", lambda: clock)
    monkeypatch.setattr(module, "current_time", lambda: NOW)
    monkeypatch.setattr(module.random, "random", lambda: 0)
    assert cog.enabled
    cog.cache.sources["feed"] = (clock, parse_feed({"feed": [
        entry("fresh1234", "League of Legends meme", likes=51),
        entry("other1234", "League of Legends comic", likes=41),
        entry("science12", "chemistry meme", likes=55),
    ]}, now=NOW))

    def question(content, target=channel, author=7):
        return NS(content=content, channel=target, guild=guild,
                  author=NS(id=author, bot=False), reply=AsyncMock(), mentions=[])

    async def run():
        first = question("Олег, скинь мем про Лигу легенд")
        blocked = question("Олег, скинь мем про Лигу легенд", second_channel)
        opted_out.add(7)
        assert not await cog.maybe_chat_meme(first, called=True)
        opted_out.clear()
        assert not await cog.maybe_chat_meme(blocked, called=True)
        assert await cog.maybe_chat_meme(first, called=True)
        assert await cog.maybe_chat_meme(first, called=True)  # explicit cooldown only consumes the request
        await cog.maybe_quiz_meme(quiz_channel, topic="lol", answer="Ари", winner_id=7)
        await asyncio.gather(*cog.pending)
        first.reply.assert_awaited_once()
        quiz_channel.send.assert_awaited_once()
        explicit_embed = first.reply.call_args.kwargs["embed"]
        assert "fresh1234" in explicit_embed.url and explicit_embed.image.url == IMAGE
        assert "other1234" in quiz_channel.send.call_args.kwargs["embed"].url
        assert not second_channel.send.called

        second = question("Химия опять поплыла", quiz_channel, author=8)
        assert not await cog.maybe_chat_meme(second, called=False)  # shared automatic cooldown
        unknown_channel = NS(id=5, guild=guild, mode="chatty", permissions_for=permissions)
        unknown = question("Олег, покажи мем про столяров", unknown_channel)
        assert await cog.maybe_chat_meme(unknown, called=True)
        await asyncio.gather(*cog.pending)
        assert "по теме" in unknown.reply.call_args.args[0]
        assert "https://" not in unknown.reply.call_args.args[0]
        assert unknown.reply.call_args.kwargs["suppress_embeds"]

        auto_channel = NS(id=6, guild=guild, mode="chatty", permissions_for=permissions, send=AsyncMock())
        automatic = question("Сегодня химия победила", auto_channel, author=9)
        for text in ("Олег, не кидай мем про котов", "Олег, не мем", "Не кидай мем про химию"):
            negated = question(text, auto_channel)
            assert not await cog.maybe_chat_meme(negated, called=text.startswith("Олег"))
            negated.reply.assert_not_awaited()
        assert await cog.maybe_chat_meme(automatic, called=False)
        await asyncio.gather(*cog.pending)
        assert "science12" in auto_channel.send.call_args.kwargs["embed"].url

    asyncio.run(run())


def test_pets_topic_does_not_match_unrelated_words():
    for text in ("который час?", "это кошмар", "open the catalog"):
        assert not topic_matches(text)
    for text in ("мем про милого кота", "у соседки трое кошек и котёнок", "three cats and a kitten"):
        assert "pets" in topic_matches(text)


def test_history_survives_restart_across_channels_and_failed_send_is_reusable(monkeypatch, tmp_path, vision):
    import cogs.memes as module

    clock = 1000
    now = NOW
    monkeypatch.setenv("OLEG_MEMES", "1")
    monkeypatch.setattr(module.time, "monotonic", lambda: clock)
    monkeypatch.setattr(module, "current_time", lambda: now)
    monkeypatch.setattr(module, "HISTORY_SAVE_RETRIES", (0,), raising=False)
    guild = NS(id=77, me=NS())
    catalog = parse_feed({"feed": [
        entry("first1234", "League of Legends", likes=15, ago=0),
        entry("next12345", "League of Legends", likes=12, ago=0),
    ]}, now=NOW)
    path = tmp_path / "oleg.json"

    def start():
        store = JsonStore(path)
        store.load()
        chat = NS(client=vision, store=store, mode_for=lambda channel: "called", is_quiet=lambda _channel: False,
                  opted_out=lambda _author: False)
        cog = Memes(NS(get_cog=lambda name: chat if name == "Chat" else None))
        cog.cache.sources["feed"] = (clock, catalog)
        return cog, store

    def question(channel_id, error=None):
        channel = NS(id=channel_id, guild=guild,
                     permissions_for=lambda _member: NS(send_messages=True, embed_links=True))
        return NS(content="Олег, скинь мем про Лигу легенд", channel=channel, mentions=[],
                  author=NS(id=7, bot=False), reply=AsyncMock(side_effect=error))

    async def run():
        nonlocal now
        cog, store = start()
        store.data["optout"] = [13]
        save = store.save
        calls = AsyncMock(side_effect=[OSError("write failed"), None])

        async def intermittent_save():
            await calls()
            await save()

        store.save = intermittent_save
        first = question(1)
        assert await cog.maybe_chat_meme(first, called=True)
        # Retrying the marker must not send again.
        await asyncio.gather(*cog.pending)
        first.reply.assert_awaited_once()
        assert calls.await_count == 2
        assert "first1234" in first.reply.call_args.kwargs["embed"].url
        after_error = question(2, error=OSError("connection lost"))
        assert await cog.maybe_chat_meme(after_error, called=True)
        await asyncio.gather(*cog.pending)
        assert "next12345" in after_error.reply.call_args.kwargs["embed"].url

        now += timedelta(days=6)
        restarted, loaded_store = start()
        assert loaded_store.data["optout"] == [13]
        second = question(2)
        assert await restarted.maybe_chat_meme(second, called=True)
        await asyncio.gather(*restarted.pending)
        assert "next12345" in second.reply.call_args.kwargs["embed"].url

        third_process, _ = start()
        no_meme_left = question(1)
        assert await third_process.maybe_chat_meme(no_meme_left, called=True)
        await asyncio.gather(*third_process.pending)
        assert "по теме" in no_meme_left.reply.call_args.args[0]

    asyncio.run(run())


def test_feed_failure_preserves_cache_without_sending_user_text():
    import aiohttp
    from memes import APPVIEW, FEEDS

    class Unavailable:
        async def __aenter__(self):
            raise aiohttp.ClientConnectionError

        async def __aexit__(self, *args):
            pass

    class Session:
        def get(self, url, **kwargs):
            assert url == APPVIEW
            assert kwargs == {"params": {"feed": FEEDS[0], "limit": 100}, "allow_redirects": False}
            return Unavailable()

    cache = MemeCache()
    cached = (100, parse_feed({"feed": [entry("fresh1234", "League of Legends")]}, now=NOW))
    cache.sources[FEEDS[0]] = cached
    assert not asyncio.run(cache.refresh(Session(), FEEDS[0]))
    assert cache.sources[FEEDS[0]] == cached


def test_image_url_outside_allowlist_is_only_a_safe_permalink():
    row = entry("fresh1234", "League of Legends")
    other_did = "did:plc:" + "b" * 24
    for image in (IMAGE + "?tracking=1", IMAGE.replace(DID, other_did), "https://img.example/cat.jpg"):
        row["post"]["embed"]["images"][0]["thumb"] = image
        (meme,) = parse_feed({"feed": [row]}, now=NOW)
        assert meme.image is None
        assert meme.url.startswith("https://bsky.app/")


@pytest.mark.parametrize("title", [
    "My Game of the Year (1962–1991) #meme",
    "Monthly video game sales chart #gaming #meme",
    "Sponsored: buy our latest Xbox game today #meme",
    "Breaking news: new game release dates announced #meme",
])
def test_rankings_charts_ads_and_headlines_lose_to_a_real_game_meme(title):
    pool = parse_feed({"feed": [entry("rank12345", title, likes=5000),
                                entry("joke12345", "When the game boss drops a wooden spoon", likes=12)]}, now=NOW)
    cache = MemeCache()
    cache.sources["feed"] = (100, pool)
    assert cache.choose("мем про игры", now=NOW, tick=101).url.endswith("joke12345")


def test_image_verdict_controls_real_delivery_and_contains_only_public_thumbnail(monkeypatch, tmp_path, vision):
    import cogs.memes as module
    import memes
    from llm import LLMUnavailable

    guild = NS(id=3, me=NS())
    store = JsonStore(tmp_path / "oleg.json")
    chat = NS(client=vision, store=store, opted_out=lambda _author: False, mode_for=lambda _channel: "chatty",
              is_quiet=lambda _channel: False)
    channel = NS(id=9, guild=guild, send=AsyncMock(),
                 permissions_for=lambda _me: NS(send_messages=True, embed_links=True))
    message = NS(channel=channel, author=NS(id=1, bot=False), mentions=[], reply=AsyncMock(),
                 content="Олег, скинь мем про игры SECRET-DISCORD")
    monkeypatch.setattr(module, "current_time", lambda: NOW)
    monkeypatch.setattr(module.random, "random", lambda: 0)
    async def run():
        for answer in ('{"kind":"photo","setup":"","punchline":""}', JOKE.replace("high", "uncertain"),
                       '{"kind":"visual_joke","confidence":"high","setup":"meme","punchline":"funny"}',
                       "garbage", LLMUnavailable("offline"), JOKE):
            cog = Memes(NS(get_cog=lambda _name: chat))
            cog.cache.sources["feed"] = (module.time.monotonic(), parse_feed(
                {"feed": [entry("photo1234", "#gaming #meme")]}, now=NOW))
            vision.complete.side_effect = [answer if isinstance(answer, Exception) else NS(text=answer)]
            assert await cog.maybe_chat_meme(message, called=True)
            await asyncio.gather(*cog.pending)
            if answer == JOKE:
                assert message.reply.await_args.kwargs["embed"].image.url == IMAGE
                assert f"3:https://bsky.app/profile/{DID}/post/photo1234" in store.data["meme_history"]
            else:
                assert "по теме" in message.reply.await_args.args[0]
                assert not store.data.get("meme_history")
            assert not cog.reserved
            message.reply.reset_mock()
        for call in vision.complete.await_args_list:
            assert "SECRET-DISCORD" not in str(call)
            assert call.kwargs["only"] == {"gemini"}
            assert call.args[1][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert memes.fetch_thumbnail.await_count == 6
    asyncio.run(run())


@pytest.mark.parametrize("caption", ["meme", "#game #meme", "A gaming photo", "Just another day"])
def test_vague_text_only_or_unreviewable_image_never_qualifies(caption):
    text_only = entry("text12345", caption)
    del text_only["post"]["embed"]
    untrusted = entry("image1234", caption)
    untrusted["post"]["embed"]["images"][0]["thumb"] = "https://example.com/fake.jpg"
    cache = MemeCache()
    cache.sources["feed"] = (100, parse_feed({"feed": [text_only, untrusted]}, now=NOW))
    assert cache.choose("", now=NOW, tick=100, any_topic=True) is None


def test_skips_popular_photo_then_sends_reviewed_game_joke_once(monkeypatch, tmp_path, vision):
    import cogs.memes as module
    guild = NS(id=9, me=NS())
    store = JsonStore(tmp_path / "oleg.json")
    channel = NS(id=4, guild=guild, permissions_for=lambda _me: NS(send_messages=True, embed_links=False))
    chat = NS(client=vision, store=store, opted_out=lambda uid: False, mode_for=lambda _ch: "called",
              is_quiet=lambda _id: False)
    message = NS(channel=channel, author=NS(id=10, bot=False), mentions=[], content="Олег, скинь мем про игры",
                 reply=AsyncMock())
    cog = Memes(NS(get_cog=lambda name: chat))
    monkeypatch.setattr(module, "current_time", lambda: NOW)
    photo = entry("photogame", "game night #meme", likes=5000)
    joke = entry("jokegame1", "game night", likes=7)
    joke["post"]["embed"]["images"][0]["thumb"] = IMAGE[:-1] + "b"
    cog.cache.sources["feed"] = (module.time.monotonic(), parse_feed({"feed": [photo, joke]}, now=NOW))
    vision.complete.side_effect = [NS(text='{"kind":"other"}'), NS(text=JOKE)]
    async def run():
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        message.reply.assert_awaited_once()
        assert "/jokegame1>" in message.reply.await_args.args[0]
        assert message.reply.await_args.kwargs["suppress_embeds"]
        assert list(store.data["meme_history"]) == [f"9:https://bsky.app/profile/{DID}/post/jokegame1"]
        assert vision.complete.await_count == 2
        assert not cog.reserved
    asyncio.run(run())


@pytest.mark.parametrize("status,mime,size,permanent", [
    (404, "text/plain", 0, True), (410, "text/plain", 0, True),
    (200, "text/html", 10, True), (200, "image/jpeg", 512 * 1024 + 1, True),
    (429, "text/html", 10, False), (503, "text/html", 10, False),
    (None, "", 0, False),
])
def test_bad_thumbnail_skips_only_that_post_and_cdn_outages_remain_retryable(
    monkeypatch, tmp_path, status, mime, size, permanent,
):
    import aiohttp
    import cogs.memes as module

    calls = []
    good_image = IMAGE[:-1] + "b"

    def get(url, **kwargs):
        calls.append(url)
        if url == IMAGE and status is None:
            raise aiohttp.ClientConnectionError()
        code, kind, length = (status, mime, size) if url == IMAGE else (200, "image/jpeg", 31)

        async def chunks(chunk_size):
            for offset in range(0, length, chunk_size):
                yield bytes(min(chunk_size, length - offset))

        return nullcontext(NS(status=code, content_type=kind, content=NS(iter_chunked=chunks)))

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kw: nullcontext(NS(get=get)))
    monkeypatch.setattr(module, "current_time", lambda: NOW)
    vision = NS(providers=[NS(name="gemini", scarce=False)], complete=AsyncMock(return_value=NS(text=JOKE)))
    chat = NS(store=JsonStore(tmp_path / "oleg.json"), client=vision, mode_for=lambda ch: "called",
              is_quiet=lambda uid: False, opted_out=lambda uid: False)
    cog = Memes(NS(get_cog=lambda name: chat))
    channel = NS(id=2, guild=NS(id=8, me=NS()), permissions_for=lambda me: NS(send_messages=True, embed_links=True))
    message = NS(content="Олег, скинь мем про игры", mentions=[], author=NS(id=1, bot=False),
                 channel=channel, reply=AsyncMock())
    good = entry("jokegame1", "game night", likes=12)
    good["post"]["embed"]["images"][0]["thumb"] = good_image
    posts = parse_feed({"feed": [entry("badimage1", "game night", likes=1000), good]}, now=NOW)
    cog.cache.sources["feed"] = (module.time.monotonic(), posts)

    async def run():
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        message.reply.assert_awaited_once()
        verdict = cog.cache.cached_verdict(IMAGE, module.time.monotonic())
        if permanent:
            assert verdict is False
            assert calls == [IMAGE, good_image]
            assert message.reply.await_args.kwargs["embed"].image.url == good_image
            vision.complete.assert_awaited_once()
        else:
            assert verdict is None
            assert calls == [IMAGE]
            assert "по теме" in message.reply.await_args.args[0]
            vision.complete.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["late_optout", "timeout", "missing_provider"])
def test_automatic_review_miss_or_withdrawn_permission_stays_silent(reason, monkeypatch, tmp_path, vision):
    import cogs.memes as module
    guild = NS(id=9, me=NS())
    channel = NS(id=4, guild=guild, send=AsyncMock(), permissions_for=lambda _me: NS(send_messages=True, embed_links=True))
    store = JsonStore(tmp_path / "oleg.json")
    opted_out = set()
    chat = NS(client=vision, store=store, opted_out=opted_out.__contains__, mode_for=lambda _ch: "chatty",
              is_quiet=lambda _id: False)
    cog = Memes(NS(get_cog=lambda name: chat))
    monkeypatch.setattr(module, "current_time", lambda: NOW)
    monkeypatch.setattr(module.random, "random", lambda: 0)
    monkeypatch.setattr(module, "REVIEW_SECONDS", 0.2)
    cog.cache.sources["feed"] = (module.time.monotonic(), parse_feed({"feed": [entry("photo1234", "game")]}, now=NOW))
    async def classify(*args, **kwargs):
        if reason == "late_optout":
            opted_out.add(7)
        if reason == "timeout":
            await asyncio.sleep(60)
        return NS(text=JOKE)
    vision.complete.side_effect = classify
    if reason == "missing_provider":
        vision.providers.clear()
    async def run():
        await cog.maybe_quiz_meme(channel, topic="games", answer="игры", winner_id=7)
        await asyncio.wait_for(asyncio.gather(*cog.pending), 1)
        channel.send.assert_not_awaited()
        assert vision.complete.await_count == int(reason != "missing_provider")
        assert not store.data.get("meme_history")
        assert not cog.reserved
    asyncio.run(run())
