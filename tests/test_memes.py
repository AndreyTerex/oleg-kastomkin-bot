import asyncio
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest
from PIL import Image

import memes
from cogs import memes as cog_module
from cogs.memes import Memes


@pytest.mark.parametrize("raw,ok", [
    ({"format": "demotivator", "picture": "Гера", "top": "Потный", "bottom": "Винрейт 70%"}, True),
    ({"format": "macro", "picture": "Тимо", "top": "Когда", "bottom": "Тогда"}, True),
    ({"format": "quote", "picture": "Гера", "top": "Я не фидил"}, True),
    ({"format": "versus", "picture": "Ясуо", "picture2": "Тимо", "top": "Ожидал", "bottom": "Получил"}, True),
    ({"format": "versus", "picture": "Ясуо", "top": "Ожидал", "bottom": "Получил"}, False),
    ({"format": "demotivator", "picture": "Гера", "top": "Только заголовок"}, False),
    ({"format": "tiktok", "picture": "Гера", "top": "a", "bottom": "b"}, False),
    ({"format": "macro", "picture": "", "top": "a", "bottom": "b"}, False),
])
def test_plan_validation(raw, ok):
    assert (memes.parse_plan(json.dumps(raw, ensure_ascii=False)) is not None) is ok


def test_plan_strips_mass_mentions_and_quotes():
    plan = memes.parse_plan('```json\n{"format":"macro","picture":"Тимо","top":"«@everyone смотрите»",'
                            '"bottom":"<@123> опять фидит"}\n```')
    assert "@everyone" not in plan.top and "<@" not in plan.bottom and not plan.top.startswith("«")


@pytest.mark.parametrize("fmt", memes.FORMATS)
def test_every_format_renders_a_png_even_without_pictures(fmt):
    plan = memes.Plan(fmt, "Гера", "Очень длинный заголовок, который должен перенестись " * 2, "Подпись снизу",
                      "Тимо")
    image = Image.open(io.BytesIO(memes.render(plan, None, None, author="Гера")))
    assert image.format == "PNG" and image.width >= 800


class Member(NS):
    bot = False

    @property
    def mention(self):
        return f"<@{self.id}>"


def _setup(monkeypatch, *, reply_text=None, opted_out=(), raise_llm=False):
    hera = Member(id=5, name="hera", global_name=None, display_name="Гера")
    toks = Member(id=6, name="toks", global_name=None, display_name="Костяныч (Токс)")
    monkeypatch.setattr(cog_module.discord, "Member", Member)
    guild = NS(id=42, me=NS(), members=[hera, toks], get_member=lambda uid: {5: hera, 6: toks}.get(uid))
    channel = NS(id=7, guild=guild, typing=lambda: cog_module._null(), send=AsyncMock(),
                 permissions_for=lambda me: NS(send_messages=True, attach_files=True))
    prompts = []

    async def complete(system, prompt, **kwargs):
        prompts.append(prompt)
        if raise_llm:
            raise cog_module.LLMUnavailable("down")
        text = reply_text or json.dumps({"format": "demotivator", "picture": "Гера", "top": "Потный",
                                         "bottom": "Опять трайхардит в кастомке"}, ensure_ascii=False)
        assert kwargs["validate"](text)
        return NS(text=text, model="fixture")

    chat = NS(client=NS(enabled=True, complete=complete), opted_out=lambda uid: uid in opted_out,
              is_quiet=lambda cid: False, mode_for=lambda ch: "called",
              collect_history=AsyncMock(return_value=(["Гера: я опять 10/0 в кастомке"], {5: hera})),
              player_stats=lambda gid, uid: None, sweat_note=lambda uid, rec: "",
              memory=NS(about=lambda gid, uid: ["любит Ясуо"] if uid == 5 else []))
    bot = NS(get_cog=lambda name: chat if name == "Chat" else None)
    cog = Memes(bot)
    monkeypatch.setattr(cog_module, "_avatar", AsyncMock(return_value=None))
    monkeypatch.setattr(cog_module.POOL, "all", AsyncMock(return_value=[]))
    return cog, channel, hera, toks, prompts


def _message(channel, author, text, mentions=()):
    return NS(content=text, author=author, channel=channel, mentions=list(mentions), reply=AsyncMock())


def test_request_makes_a_meme_about_the_named_member(monkeypatch):
    cog, channel, hera, toks, prompts = _setup(monkeypatch)

    async def run():
        message = _message(channel, toks, "Олег, сделай мем про Геру")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        file = message.reply.await_args.kwargs["file"]
        assert Image.open(file.fp).format == "PNG"
        assert "Мем заказали про Гера" in prompts[0] and "любит Ясуо" in prompts[0]
        assert "я опять 10/0" in prompts[0]
        # Сразу второй запрос — кулдаун, но сообщение всё равно «наше»: Олег не отвечает текстом поверх.
        assert await cog.maybe_chat_meme(_message(channel, toks, "Олег, кинь мем"), called=True)
        assert len(prompts) == 1

    asyncio.run(run())


def test_opted_out_member_is_never_drawn(monkeypatch):
    cog, channel, hera, toks, prompts = _setup(monkeypatch, opted_out={5})

    async def run():
        message = _message(channel, toks, "Олег, сделай мем про Геру")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert message.reply.await_args.args[0] == cog_module.OPTED_OUT_LINE and not prompts

    asyncio.run(run())


def test_model_down_tells_the_requester(monkeypatch):
    cog, channel, hera, toks, prompts = _setup(monkeypatch, raise_llm=True)

    async def run():
        message = _message(channel, hera, "олег кинь мем")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert message.reply.await_args.args[0] == cog_module.NO_MODEL_LINE

    asyncio.run(run())


@pytest.mark.parametrize("text,called", [("Олег, не надо мемов", True), ("кинь мем", False),
                                         ("Олег, как тебе этот мем вчерашний был, норм?", True)])
def test_not_a_request(monkeypatch, text, called):
    cog, channel, hera, toks, prompts = _setup(monkeypatch)
    monkeypatch.setattr(cog_module, "CHAT_CHANCE", 0)
    assert not asyncio.run(cog.maybe_chat_meme(_message(channel, hera, text), called=called))
    assert not cog.pending


def test_long_captions_are_cut_on_a_word_boundary():
    plan = memes.parse_plan(json.dumps({"format": "macro", "picture": "Тимо", "top": "слово " * 40,
                                        "bottom": "ок"}, ensure_ascii=False))
    assert plan.top.endswith("слово…") and len(plan.top) <= memes.MAX_TOP + 1
    quote = memes.parse_plan(json.dumps({"format": "quote", "picture": "Гера", "top": "мысль " * 30},
                                        ensure_ascii=False))
    assert len(quote.top) > memes.MAX_TOP and quote.top.endswith("мысль…")


@pytest.mark.parametrize("top", ["Я — хостЋ ФØxŷ, твои просьбы для меня как якорь", "Что изобразить? Спасибо за оперативность!",
                                 "Гера █ опять"])
def test_junk_captions_are_rejected(top):
    assert memes.parse_plan(json.dumps({"format": "quote", "picture": "Гера", "top": top}, ensure_ascii=False)) is None


@pytest.mark.parametrize("text", ["олег про меня мем сделай", "Олег, мем про Костю", "олег сделай мем про банан и костю",
                                  "Олег сделай мем про человека у которого самый низкий винрейт в кастомках"])
def test_requests_find_the_right_person(monkeypatch, text):
    cog, channel, hera, toks, prompts = _setup(monkeypatch)
    chat = cog.bot.get_cog("Chat")
    records = {5: NS(games=24, winrate=0.71, describe=lambda: "24 игры, 71%"),
               6: NS(games=30, winrate=0.43, describe=lambda: "30 игр, 43%")}
    chat.player_stats = lambda gid, uid: records.get(uid)

    async def run():
        message = _message(channel, toks, text)
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert "Мем заказали про Костяныч (Токс)" in prompts[0]

    asyncio.run(run())


def test_unknown_picture_falls_back_to_the_requested_person(monkeypatch):
    plan = json.dumps({"format": "versus", "picture": "трон топа", "picture2": "тапок",
                       "top": "Мечтает о троне топа", "bottom": "Играет на тапке"}, ensure_ascii=False)
    cog, channel, hera, toks, prompts = _setup(monkeypatch, reply_text=plan)
    avatars = []

    async def avatar(member):
        avatars.append(member.id)
        return None
    monkeypatch.setattr(cog_module, "_avatar", avatar)
    monkeypatch.setattr(cog, "_random_champion", AsyncMock(return_value=(None, "")))
    monkeypatch.setattr(cog_module.POOL, "all", AsyncMock(return_value=[]))

    async def run():
        message = _message(channel, hera, "Олег, сделай мем про Костяныча")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert avatars[0] == 6

    asyncio.run(run())


def test_busy_request_gets_an_answer_instead_of_silence(monkeypatch):
    cog, channel, hera, toks, prompts = _setup(monkeypatch)
    cog.busy.add(channel.id)
    message = _message(channel, hera, "Олег, кинь мем")
    assert asyncio.run(cog.maybe_chat_meme(message, called=True))
    assert message.reply.await_args.args[0] == cog_module.BUSY_LINE


@pytest.mark.parametrize("top,bottom,copied", [
    ("Элитный киберспорт", "Новое", True),
    ("Элитный мейн", "Разнёс друзей, даже LP не дают", True),
    ("Гера и его 71%", "Кастомка — не Worlds, а он не в курсе", False),
])
def test_copied_prompt_examples_are_rejected(top, bottom, copied):
    plan = {"format": "demotivator", "picture": "Ясуо", "top": top, "bottom": bottom}
    assert (memes.parse_plan(json.dumps(plan, ensure_ascii=False)) is None) is copied
