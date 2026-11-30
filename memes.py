"""Public meme feed, freshness checks, and local Russian topic matching."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import aiohttp

APPVIEW = "https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed"
FEEDS = (
    "at://did:plc:tvm6jr57guc6adgtl5ktjwwu/app.bsky.feed.generator/aaalt7iox6sq4",
    "at://did:plc:tvm6jr57guc6adgtl5ktjwwu/app.bsky.feed.generator/aaajx2wzy2v4q",
)
CACHE_TTL = 2 * 3600
MAX_POST_AGE = timedelta(days=7)
MIN_LIKES = 5
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
POST_URI = re.compile(r"at://(did:plc:[a-z2-7]{24})/app\.bsky\.feed\.post/([a-z0-9-]{8,81})")
CDN_IMAGE = re.compile(
    r"https://cdn\.bsky\.app/img/feed_(?:thumbnail|fullsize)/plain/"
    r"(did:plc:[a-z2-7]{24})/b[a-z2-7]{30,100}(?:@(?:jpeg|png|webp))?"
)
EXTERNAL_LINK = re.compile(r"https?://", re.IGNORECASE)
UNSUITABLE = re.compile(
    r"\b(?:nsfw|hentai|porn\w*|nudes?|fetish\w*|rape|gore|nazi\w*|suicid\w*|"
    r"расчлен\w*|порно\w*|хентай\w*|суицид\w*|изнасил\w*)\b", re.IGNORECASE,
)
TOPICS = {name: re.compile(r"\b(?:" + words + r")\b", re.IGNORECASE) for name, words in {
    "lol": (r"league of legends|leagueoflegends|riot games|summoner.s rift|aram|jungle diff|"
            r"mid lane|teemo|yasuo|ahri|лига легенд|лиг[ауеи] легенд|про лигу|арам\w*|"
            r"тимо|яcуо|ясуо|ари|кастомк\w*|трайхард\w*"),
    "games": (r"gam(?:e|es|ing|er|ers)|minecraft|steam deck|xbox|playstation|elden ring|"
              r"майнкрафт\w*|игр[ауыое]|играми|гейм\w*|катк\w*|киберспорт\w*|консол\w*"),
    "science": (r"science|physics|astronomy|space|chemistry|biology|dinosaur\w*|"
                r"наук\w*|физик\w*|хими\w*|астроном\w*|космос\w*|биолог\w*|динозавр\w*"),
    "culture": (r"cinema|music|books?|film\w*|theat(?:er|re)|anime|manga|poetry|"
                r"культур\w*|кино\w*|музык\w*|книг\w*|фильм\w*|теат\w*|аниме|манг\w*"),
    "geography": (r"geography|map|world map|continents?|capital cit(?:y|ies)|mountain ranges?|"
                  r"географ\w*|столиц\w*|континент\w*|материк\w*|карта мира"),
    "pets": (r"cats?|kittens?|dogs?|pupp(?:y|ies)|кот(?:а|у|ом|е|ы|ов|ам|ами|ах)?|котик\w*|"
             r"кот[её]нок|кот[её]нк\w*|котят\w*|кош(?:ка|ки|ке|ку|кой|кою|ек|кам|ками|ках)|"
             r"собак\w*|щен\w*"),
    "tech": (r"programming|programmer\w*|debug\w*|python|linux|windows update|software|"
             r"программ\w*|баг\w*|дебаг\w*|питон\w*|линукс\w*"),
    "work": (r"office|deadline\w*|meeting\w*|weekend|работ[ауые]|офис\w*|дедлайн\w*|созвон\w*"),
    "food": (r"pizzas?|coffee|cook(?:ing|ed)|пицц\w*|кофе|готовк\w*|обед\w*"),
}.items()}


def topic_matches(text: str) -> frozenset[str]:
    return frozenset(topic for topic, words in TOPICS.items() if words.search(text[:2000]))


@dataclass(frozen=True)
class Meme:
    url: str
    created_at: datetime
    likes: int
    topics: frozenset[str]
    image: str | None


def dictionary(value) -> dict:
    return value if isinstance(value, dict) else {}


def labeled(value) -> bool:
    if isinstance(value, dict):
        value = value.get("values")
    return isinstance(value, list) and any(isinstance(item, dict) and not item.get("neg") for item in value)


def timestamp(value) -> datetime | None:
    if isinstance(value, str):
        try:
            result = datetime.fromisoformat(value)
            return result.astimezone(UTC) if result.tzinfo is not None else None
        except (ValueError, OverflowError):
            pass
    return None


def parse_feed(payload, *, now: datetime) -> tuple[Meme, ...]:
    rows = dictionary(payload).get("feed")
    if not isinstance(rows, list):
        return ()
    found = {}
    for row in rows[:100]:
        post = dictionary(dictionary(row).get("post"))
        author, record = dictionary(post.get("author")), dictionary(post.get("record"))
        if labeled(post.get("labels")) or labeled(author.get("labels")) or labeled(record.get("labels")):
            continue
        uri = post.get("uri")
        match = POST_URI.fullmatch(uri) if isinstance(uri, str) else None
        likes = post.get("likeCount")
        if not match or match[1] != author.get("did") or type(likes) is not int or likes < MIN_LIKES:
            continue
        created_at = timestamp(record.get("createdAt"))
        indexed_at = timestamp(post.get("indexedAt"))
        if (created_at is None or indexed_at is None or created_at > now + timedelta(minutes=5)
                or indexed_at > now + timedelta(minutes=5) or min(created_at, indexed_at) < now - MAX_POST_AGE):
            continue
        text = record.get("text", "")
        if not isinstance(text, str) or record.get("reply") or EXTERNAL_LINK.search(text):
            continue
        # Only image posts and text-only posts. Do not follow or render third-party embeds.
        embed = dictionary(post.get("embed"))
        if ((post.get("embed") is not None and embed.get("$type") != "app.bsky.embed.images#view")
                or (record.get("embed") is not None
                    and dictionary(record["embed"]).get("$type") != "app.bsky.embed.images")):
            continue
        images = embed.get("images")
        image_url = None
        if isinstance(images, list):
            alt = [image["alt"][:512] for image in images[:4]
                   if isinstance(image, dict) and isinstance(image.get("alt"), str)]
            text = " ".join([text, *alt])
            for image in images[:4]:
                fields = dictionary(image)
                for name in ("thumb", "fullsize"):
                    url = fields.get(name)
                    candidate = CDN_IMAGE.fullmatch(url) if isinstance(url, str) else None
                    if candidate and candidate[1] == match[1]:
                        image_url = url
                        break
                if image_url:
                    break
        elif not text.strip():
            continue
        if UNSUITABLE.search(text):
            continue
        url = f"https://bsky.app/profile/{match[1]}/post/{match[2]}"
        found[url] = Meme(url, created_at, likes, topic_matches(text), image_url)
    return tuple(found.values())


class MemeCache:
    def __init__(self) -> None:
        self.sources: dict[str, tuple[float, tuple[Meme, ...]]] = {}

    async def refresh(self, session: aiohttp.ClientSession, source: str) -> bool:
        try:
            async with session.get(APPVIEW, params={"feed": source, "limit": 100}, allow_redirects=False) as response:
                if response.status != 200:
                    return False
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        return False
                payload = json.loads(body)
                if not isinstance(dictionary(payload).get("feed"), list):
                    return False
        except (aiohttp.ClientError, OSError, ValueError, RecursionError):
            return False
        self.sources[source] = time.monotonic(), parse_feed(payload, now=datetime.now(UTC))
        return True

    def choose(self, text: str, *, now: datetime, tick: float, topics: frozenset[str] = frozenset(),
               excluded: set[str] | frozenset[str] = frozenset(), any_topic: bool = False) -> Meme | None:
        context = topic_matches(text)
        wanted = topics or context
        if not wanted and not any_topic:
            return None
        fresh = {meme.url: meme for checked, entries in self.sources.values() if tick - checked <= CACHE_TTL
                 for meme in entries if meme.created_at >= now - MAX_POST_AGE and meme.url not in excluded}
        matching = [meme for meme in fresh.values() if not wanted or wanted & meme.topics]
        return max(matching, key=lambda meme: (len((wanted | context) & meme.topics), meme.likes, meme.created_at),
                   default=None)
