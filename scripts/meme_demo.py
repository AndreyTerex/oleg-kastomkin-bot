"""Демо мемов Олежки: ~15 мемов подряд на выдуманном сервере, картинки — в папку.

    python scripts/meme_demo.py out/              # настоящие модели (ключи из .env или окружения)
    python scripts/meme_demo.py out/ --offline    # без сети: заготовленные ответы, проверить картинки и ротацию
    python scripts/meme_demo.py out/ --env ../.env  # взять ключи нейросетей из другого .env (только их)

Discord не нужен: участники, чат, статистика, сбор и память — тестовые, код мемов — настоящий (cogs/memes.py).
Тихоня включил /oleg-ignore-me — его не должно быть ни на одном меме.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LLM_KEYS = ("GROQ_API_KEY", "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "HF_TOKEN", "TOKENHARBOR_API_KEY",
            "GEMINI_API_KEY", "ZAI_API_KEY", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "AI_GATEWAY_API_KEY",
            "GEMINI_MODELS", "LLM_ORDER")

CHAT = [
    ("Føxŷ", "го кастомку в 9, кто со мной"),
    ("Гера", "я сегодня не потею, чисто по кайфу на Ясуо"),
    ("Костяныч (Токс)", "ты это вчера говорил и закончил 14/1"),
    ("Гера", "вчера был другой патч"),
    ("Андроед", "я опять в запасе? я же первый нажал"),
    ("Føxŷ", "ты нажал «не смогу», я видел"),
    ("Андроед", "это был тактический мисклик"),
    ("Тихоня", "всем привет"),
    ("Костяныч (Токс)", "кто брал Тимо в прошлой, признавайтесь"),
    ("Гера", "Тихоня вчера опять ливнул"),
    ("Føxŷ", "я опоздаю минут на 15, начинайте без меня"),
    ("Костяныч (Токс)", "ульта была на кд, вы просто не видели"),
]
MEMORY = {
    1: ["мейнит Ясуо и уверяет, что это не пот"],
    3: ["всегда опаздывает на сбор на 15 минут"],
    4: ["в прошлый четверг сыграл всю катку без вардов"],
}
REQUESTS = ["Олег, кинь мем"] * 4 + ["Олег, сделай мем про Геру", "Олег, кинь мем", "Олег, про меня мем сделай",
                                     "Олег, кинь мем", "Олег, мем про Андроеда", "Олег, кинь мем",
                                     "Олег, сделай мем про самый низкий винрейт", "Олег, кинь мем", "Олег, кинь мем",
                                     "Олег, кинь мем", "Олег, кинь мем"]


class Member(NS):
    bot = False

    @property
    def mention(self):
        return f"<@{self.id}>"


def load_llm_keys(path: Path) -> None:
    """Только ключи нейросетей — без базы, VPN и токена Discord."""
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in LLM_KEYS and value.strip():
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def avatar(name: str, color) -> bytes:
    from PIL import Image, ImageDraw
    import memes
    image = Image.new("RGB", (512, 512), color)
    draw = ImageDraw.Draw(image)
    draw.ellipse((96, 60, 416, 380), fill=tuple(min(255, c + 70) for c in color))
    font = memes._font("bold", 200)
    letter = name[0].upper()
    box = draw.textbbox((0, 0), letter, font=font)
    draw.text((256 - (box[2] - box[0]) // 2 - box[0], 220 - (box[3] - box[1]) // 2 - box[1]), letter, font=font,
              fill="white")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def canned(prompt: str) -> str:
    """Ответ модели для --offline: три варианта по выбранному формату."""
    fmt = re.search(r'<format name="(\w+)">', prompt)[1]
    hero = re.search(r"<hero>(.+?)</hero>", prompt)[1]
    base = {
        "demotivator": {"picture": hero, "top": "Чисто по кайфу", "bottom": f"{hero} снова не потеет. Опять 14/1"},
        "macro": {"picture": hero, "top": "Сказал: не потею", "bottom": "Пикнул Ясуо и выключил чат"},
        "quote": {"quote": 0, "bottom": "философ кастомок"},
        "versus": {"picture": hero, "picture2": "Тимо", "top": "Пришёл расслабиться", "bottom": "Считает крипов вслух"},
        "dialog": {"lines": [["Я", "ты на сбор?"], [hero, "уже выхожу"], ["Лобби", "ждём 40 минут"]], "picture": "Амуму"},
        "news": {"top": f"{hero} снова в запасе", "bottom": "очевидцы: кнопку нажимали всем сервером"},
        "drake": {"picture": "Тимо", "picture2": "Ясуо", "top": "Играть по кайфу", "bottom": "Играть по кайфу, но 14/1"},
        "statcard": {"top": "Хронический трайхард", "bottom": "Цифры говорят: расслабься, LP тут не дают"},
        "chat": {"top": "Когда обещал не потеть", "bottom": "патч тут ни при чём"},
    }[fmt]
    return json.dumps({"variants": [base, base, base], "best": 0}, ensure_ascii=False)


async def main() -> None:
    import logging
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--env", type=Path)
    parser.add_argument("--count", type=int, default=15)
    parser.add_argument("--verbose", action="store_true", help="показывать забракованные ответы нейросети")
    args = parser.parse_args()
    if args.env:
        load_llm_keys(args.env)
    data_dir = tempfile.mkdtemp(prefix="meme-demo-")
    os.environ["DATA_DIR"] = data_dir
    os.environ.pop("DATABASE_URL", None)

    from cogs import memes as cog_module
    from cogs.memes import Memes
    from llm import LLMClient, build_providers
    from stats import Stats
    from storage import JsonStore

    args.out.mkdir(parents=True, exist_ok=True)
    colors = [(52, 120, 200), (200, 90, 60), (90, 160, 90), (150, 90, 180), (120, 120, 120)]
    names = ["Гера", "Костяныч (Токс)", "Føxŷ", "Андроед", "Тихоня"]
    members = {i + 1: Member(id=i + 1, name=f"user{i + 1}", global_name=None, display_name=name)
               for i, name in enumerate(names)}
    optout = {5}
    avatars = {m.id: avatar(m.display_name, colors[m.id - 1]) for m in members.values()}
    guild = NS(id=1, me=NS(), members=list(members.values()), get_member=members.get)
    channel = NS(id=10, guild=guild, typing=lambda: cog_module._null(), send=None,
                 permissions_for=lambda me: NS(send_messages=True, attach_files=True))
    cog_module.discord.Member = Member

    stats = Stats(Path(data_dir) / "stats.json")
    stats.load()
    # Гера потеет (серия побед), Андроед проигрывает подряд, Токс где-то посередине.
    for winners, losers in [([1, 2], [3, 4]), ([1, 3], [2, 4]), ([1, 4], [2, 3]), ([1, 2], [3, 4]),
                            ([2, 3], [1, 4]), ([1, 3], [2, 4]), ([1, 2], [3, 4]), ([1, 3], [2, 4]),
                            ([2, 3], [1, 4]), ([1, 2], [3, 4]), ([1, 3], [4, 2]), ([1, 2], [4, 3])]:
        await stats.record_game(1, winners, losers)
    lobby_record = {"guild_id": 1, "time": "21:00", "target": 10, "in": [1, 2, 3], "sub": [4], "out": []}

    if args.offline:
        async def complete(system, prompt, **kwargs):
            text = canned(prompt)
            assert kwargs["validate"](text)
            return NS(text=text, model="offline")
        client = NS(enabled=True, complete=complete, close=None)
    else:
        usage = JsonStore(Path(data_dir) / "llm_usage.json")
        client = LLMClient(build_providers(), usage)
        if not client.providers:
            sys.exit("Нет ключей нейросетей: задайте их в окружении или --env путь/к/.env")
        if args.verbose:
            real_complete = client.complete

            async def complete(system, prompt, **kwargs):
                check = kwargs["validate"]

                def validate(text):
                    ok = check(text)
                    if not ok:
                        print("   забраковано:", " ".join(text.split())[:400], flush=True)
                    return ok
                return await real_complete(system, prompt, **{**kwargs, "validate": validate})
            client.complete = complete

    lines = [f"{who}: {text}" for who, text in CHAT]
    store = NS(data={})

    async def save():
        return None

    chat = NS(client=client, opted_out=lambda uid: uid in optout, is_quiet=lambda cid: False,
              mode_for=lambda ch: "called",
              player_stats=lambda gid, uid: stats.player(gid, uid), sweat_note=lambda uid, rec: "",
              memory=NS(about=lambda gid, uid: MEMORY.get(uid, [])), store=store, save_reply_history=save)
    speakers = {m.id: m for m in members.values() if m.id not in optout}

    async def collect_history(message):
        return [*lines, f"{message.author.display_name}: {message.content}"], speakers
    chat.collect_history = collect_history
    bot = NS(get_cog=lambda name: {"Chat": chat, "Stats": NS(stats=stats),
                                   "Lobby": NS(latest_open_record=lambda g: ("1", lobby_record))}.get(name))
    cog = Memes(bot)

    async def fake_avatar(member):
        return avatars.get(member.id)
    cog_module._avatar = fake_avatar

    report = []
    authors = [members[i] for i in (2, 3, 1, 4)]
    for number in range(args.count):
        text = REQUESTS[number % len(REQUESTS)]
        author = authors[number % len(authors)]
        sent = {}

        async def reply(content=None, **kwargs):
            sent["text"], sent["file"] = content, kwargs.get("file")
        message = NS(content=text, author=author, channel=channel, mentions=[], reply=reply)
        started = time.monotonic()
        cog.last_sent.clear()
        await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        entry = store.data.get("meme_history", {}).get("1", [{}])[-1] if sent.get("file") else {}
        if sent.get("file") is not None:
            path = args.out / f"{number + 1:02d}_{entry.get('format')}.png"
            path.write_bytes(sent["file"].fp.getvalue())
            hero = members.get(entry.get("hero"))
            report.append(f"{number + 1:02d} [{text}] {entry.get('format'):11} {hero.display_name if hero else '?':16} "
                          f"{entry.get('kind'):7} {time.monotonic() - started:4.1f}s  {entry.get('top')}")
        else:
            report.append(f"{number + 1:02d} [{text}] без картинки: {sent.get('text')}")
        print(report[-1], flush=True)
    (args.out / "report.txt").write_text("\n".join(report), encoding="utf-8")
    await cog.cog_unload()
    if not args.offline:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
