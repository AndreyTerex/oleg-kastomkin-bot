import asyncio
import io
import json
import random
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image

import meme_mix
import memes
from cogs import memes as cog_module
from cogs.memes import Memes
from stats import Record


@pytest.mark.parametrize("raw,ok", [
    ({"format": "demotivator", "picture": "Гера", "top": "Потный", "bottom": "Винрейт 70%"}, True),
    ({"format": "macro", "picture": "Тимо", "top": "Когда", "bottom": "Тогда"}, True),
    ({"format": "quote", "picture": "Гера", "top": "Я не фидил"}, True),
    ({"format": "versus", "picture": "Ясуо", "picture2": "Тимо", "top": "Ожидал", "bottom": "Получил"}, True),
    ({"format": "versus", "picture": "Ясуо", "top": "Ожидал", "bottom": "Получил"}, False),
    ({"format": "demotivator", "picture": "Гера", "top": "Только заголовок"}, False),
    ({"format": "tiktok", "picture": "Гера", "top": "a", "bottom": "b"}, False),
    ({"format": "macro", "picture": "", "top": "a", "bottom": "b"}, False),
    ({"format": "dialog", "lines": [["Я", "го кастомку"], ["Гера", "только без пота"]]}, True),
    ({"format": "dialog", "lines": [["Я", "го кастомку"]]}, False),
    ({"format": "news", "top": "Гера снова первым в лобби", "bottom": "остальные ещё грузятся"}, True),
    ({"format": "drake", "picture": "Ясуо", "picture2": "Тимо", "top": "Играть спокойно", "bottom": "Ульта в пятерых"}, True),
    ({"format": "drake", "picture": "Ясуо", "top": "Играть спокойно", "bottom": "Ульта в пятерых"}, False),
    ({"format": "statcard", "top": "Пот на пределе", "bottom": "Цифры просят отдохнуть"}, True),
    ({"format": "chat", "top": "Когда обещал не потеть", "bottom": ""}, True),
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


def test_new_formats_draw_real_lines_and_numbers():
    rows = (("Каток", "24"), ("Винрейт", "71%"), ("Серия", "5 побед подряд"))
    card = memes.with_facts(memes.Plan("statcard", "", "Хронический трайхард", "Отдохни, герой"), rows=rows)
    assert card.rows == rows
    window = (("Гера", "я сегодня не тильтую 🙏"), ("Токс", "ты вчера так же говорил"))
    shot = memes.with_facts(memes.Plan("chat", "", "Когда пообещал не тильтовать", "держись"), window=window)
    assert shot.lines == window
    for plan in (card, shot, memes.Plan("drake", "Ясуо", "Играть от команды", "Сплит-пуш", "Тимо"),
                 memes.Plan("news", "", "Гера проиграл пять каток подряд", "Эксперты называют это разминкой"),
                 memes.Plan("dialog", "", "", lines=(("Я", "ты на сбор?"), ("Гера", "уже в лобби")))):
        image = Image.open(io.BytesIO(memes.render(plan, None, None, author="Гера")))
        assert image.height > 300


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


@pytest.mark.parametrize("top,bottom,copied", [
    ("Элитный киберспорт", "Новое", True),
    ("Элитный мейн", "Разнёс друзей, даже LP не дают", True),
    ("Истинный фанат киберспорта", "Гера снова в лобби", True),
    ("Гера и его 71%", "Кастомка — не Worlds, а он не в курсе", False),
])
def test_cliche_captions_are_rejected(top, bottom, copied):
    plan = {"format": "demotivator", "picture": "Ясуо", "top": top, "bottom": bottom}
    assert (memes.parse_plan(json.dumps(plan, ensure_ascii=False)) is None) is copied


def test_prompt_has_no_caption_examples_to_copy():
    text = memes.SYSTEM + memes.plan_prompt("demotivator")
    assert "Элитный" not in text and '"top": "' not in text


# --- три варианта и выбор лучшего ---------------------------------------------------

QUOTES = ("ну я же говорил что ульта была на кд", "я сегодня не тильтую обещаю")


def test_quote_must_be_a_real_line_from_chat():
    raw = json.dumps({"variants": [
        {"quote": 1, "bottom": "мыслитель лобби"},
        {"top": "Я великий стратег всех кастомок", "bottom": "выдумано"},  # сочинённая цитата — брак
        {"quote": "ну я же говорил что ульта была на кд", "bottom": "философ"},
    ], "best": 2}, ensure_ascii=False)
    plans, best = memes.parse_variants(raw, "quote", quotes=QUOTES)
    assert [plan.top for plan in plans] == [QUOTES[1], QUOTES[0]]
    assert best == 1


def test_variants_with_opted_out_people_are_dropped():
    raw = json.dumps({"variants": [
        {"top": "Новость про Тихоню", "bottom": "Тихоня опять в лобби"},
        {"top": "Гера снова первым в лобби", "bottom": "остальные ещё грузятся"},
    ], "best": 0}, ensure_ascii=False)
    plans, best = memes.parse_variants(raw, "news", banned=("Тихоня",))
    assert len(plans) == 1 and "Тихон" not in plans[0].caption and best is None


def test_single_plan_answer_is_still_accepted():
    raw = '{"format": "macro", "picture": "Тимо", "top": "Сказал расслабится", "bottom": "Взял Ясуо"}'
    plans, _best = memes.parse_variants(raw, "macro")
    assert len(plans) == 1


def test_best_variant_prefers_the_fact_and_avoids_repeats_and_cliches():
    fact = meme_mix.Fact("stats", 5, "Гера", "Гера в кастомках: 24 катки, 17 побед (71%), Elo 1184")
    on_fact = memes.Plan("demotivator", "Гера", "71% в кастомке", "Гера потеет там, где LP не дают")
    vague = memes.Plan("demotivator", "Гера", "Легенда", "Когда ты просто лучший")
    repeat = memes.Plan("demotivator", "Гера", "Снова первый", "Гера снова первым в лобби")
    best = meme_mix.pick_best([vague, repeat, on_fact], 0, fact, ["Снова первый / Гера снова первым в лобби"])
    assert best is on_fact
    # При равных — голос модели решает.
    twin = memes.Plan("demotivator", "Гера", "Ничего", "Обычная подпись")
    other = memes.Plan("demotivator", "Гера", "Другое", "Тоже обычная")
    assert meme_mix.pick_best([twin, other], 1, fact, []) is other


# --- факты и ротация -----------------------------------------------------------------

def _persons():
    hera = meme_mix.Person(5, "Гера", said=["я опять 10/0 в кастомке", "Олег, кинь мем"],
                           record=Record(17, 7, 1184.0, 2), results=[True] * 5, today=(4, 5),
                           sweat="Выжимать можно", memory=["любит Ясуо"], nemesis="Токс (1:4)")
    toks = meme_mix.Person(6, "Токс", said=["ну я же говорил что ульта была на кд"],
                           record=Record(13, 17, 960.0), results=[False] * 4, lobby="записан в запас на сбор на 21:00",
                           chill=True)
    fox = meme_mix.Person(7, "Føxŷ", said=["го кастомку в 9 кто со мной"], memory=["вечно опаздывает на сбор"])
    chat = [("Føxŷ", "го кастомку в 9 кто со мной"), ("Гера", "я опять 10/0 в кастомке"),
            ("Токс", "ну я же говорил что ульта была на кд"), ("Гера", "Олег, кинь мем")]
    return [hera, toks, fox], chat


def test_facts_are_real_and_requests_to_oleg_are_not_quotes():
    persons, chat = _persons()
    facts = meme_mix.build_facts(persons, chat)
    kinds = {(f.hero, f.kind) for f in facts}
    assert {("Гера", "chat"), ("Гера", "stats"), ("Гера", "series"), ("Гера", "sweat"), ("Гера", "memory"),
            ("Токс", "lobby"), ("Токс", "sweat"), ("Føxŷ", "memory")} <= kinds
    hera_chat = next(f for f in facts if f.hero == "Гера" and f.kind == "chat")
    assert hera_chat.quotes == ("я опять 10/0 в кастомке",) and len(hera_chat.window) >= 2
    assert all("Олег" not in text for _who, text in hera_chat.window)
    stats = next(f for f in facts if f.hero == "Гера" and f.kind == "stats")
    assert ("Винрейт", "71%") in stats.rows and ("Серия", "5 побед подряд") in stats.rows
    assert "quote" in hera_chat.formats() and "statcard" in stats.formats()
    no_quotes = meme_mix.Fact("chat", 1, "А", "А в чате: ...")
    assert "quote" not in no_quotes.formats() and "chat" not in no_quotes.formats()


def test_fifteen_memes_in_a_row_rotate_hero_hook_and_format():
    persons, chat = _persons()
    facts = meme_mix.build_facts(persons, chat)
    history, rng = [], random.Random(3)
    picked = []
    for _ in range(15):
        fact, fmt = meme_mix.choose(facts, history, rng=rng)
        assert fmt in fact.formats()
        meme_mix.remember(history, fact, fmt, f"{fact.kind} {fmt}")
        picked.append((fact.hero_id, fact.kind, fmt))
    for (hero_a, kind_a, fmt_a), (hero_b, kind_b, fmt_b) in zip(picked, picked[1:]):
        assert hero_a != hero_b and fmt_a != fmt_b
    assert len({fmt for _h, _k, fmt in picked}) >= 7
    assert len({kind for _h, kind, _f in picked}) >= 5
    assert len(history) == meme_mix.HISTORY_SIZE


def test_ordered_hero_stays_but_hook_and_format_rotate():
    persons, chat = _persons()
    facts = meme_mix.build_facts(persons, chat)
    history, rng = [], random.Random(1)
    picked = []
    for _ in range(6):
        fact, fmt = meme_mix.choose(facts, history, hero_id=5, rng=rng)
        meme_mix.remember(history, fact, fmt, "")
        picked.append((fact.hero_id, fact.kind, fmt))
    assert {hero for hero, _k, _f in picked} == {5}
    assert all(a[1] != b[1] and a[2] != b[2] for a, b in zip(picked, picked[1:]))


# --- ког --------------------------------------------------------------------------------

class Member(NS):
    bot = False

    @property
    def mention(self):
        return f"<@{self.id}>"


GOOD = {
    "demotivator": {"picture": "Гера", "top": "Потный", "bottom": "Опять трайхардит в кастомке"},
    "macro": {"picture": "Гера", "top": "Сказал что расслабится", "bottom": "Взял Ясуо и 10/0"},
    "quote": {"quote": 0, "bottom": "мыслитель лобби"},
    "versus": {"picture": "Гера", "picture2": "Тимо", "top": "Пришёл расслабиться", "bottom": "Потеет в лобби"},
    "dialog": {"lines": [["Я", "го кастомку"], ["Гера", "только без пота"]], "picture": "Тимо"},
    "news": {"picture": "", "top": "Гера снова первым в лобби", "bottom": "остальные ещё грузятся"},
    "drake": {"picture": "Ясуо", "picture2": "Тимо", "top": "Играть спокойно", "bottom": "Ульта в пятерых"},
    "statcard": {"top": "Пот на пределе", "bottom": "Цифры просят отдохнуть"},
    "chat": {"top": "Когда обещал не потеть", "bottom": "я всё видела"},
}


def _variants_for(prompt, pictures=None):
    fmt = re.search(r'<format name="(\w+)">', prompt)[1]
    plan = dict(GOOD[fmt])
    if pictures and "picture" in plan:
        plan["picture"], plan["picture2"] = pictures
    second = dict(plan, bottom=(plan.get("bottom") or "") + " снова")
    return json.dumps({"variants": [plan, second, {"top": ""}], "best": 0}, ensure_ascii=False)


def _setup(monkeypatch, *, opted_out=(), raise_llm=False, pictures=None, lines=None):
    hera = Member(id=5, name="hera", global_name=None, display_name="Гера")
    toks = Member(id=6, name="toks", global_name=None, display_name="Костяныч (Токс)")
    quiet = Member(id=8, name="quiet", global_name=None, display_name="Тихоня")
    monkeypatch.setattr(cog_module.discord, "Member", Member)
    members = {5: hera, 6: toks, 8: quiet}
    guild = NS(id=42, me=NS(), members=list(members.values()), get_member=members.get)
    channel = NS(id=7, guild=guild, typing=lambda: cog_module._null(), send=AsyncMock(),
                 permissions_for=lambda me: NS(send_messages=True, attach_files=True))
    prompts, calls = [], []

    async def complete(system, prompt, **kwargs):
        prompts.append(prompt)
        calls.append(kwargs)
        if raise_llm:
            raise cog_module.LLMUnavailable("down")
        text = _variants_for(prompt, pictures)
        assert kwargs["validate"](text)
        return NS(text=text, model="fixture")

    history = lines or ["Гера: я опять 10/0 в кастомке", "Костяныч (Токс): ну я же говорил что ульта была на кд",
                        "Гера: Тихоня сегодня опять не придёт"]
    speakers = {5: hera, 6: toks}
    records = {5: Record(17, 7, 1184.0, 2), 6: Record(13, 17, 960.0)}
    store = NS(data={})
    chat = NS(client=NS(enabled=True, complete=complete), opted_out=lambda uid: uid in opted_out,
              is_quiet=lambda cid: False, mode_for=lambda ch: "called",
              collect_history=AsyncMock(return_value=(history, speakers)),
              player_stats=lambda gid, uid: records.get(uid), sweat_note=lambda uid, rec: "",
              memory=NS(about=lambda gid, uid: ["любит Ясуо"] if uid == 5 else []),
              store=store, save_reply_history=AsyncMock())
    bot = NS(get_cog=lambda name: chat if name == "Chat" else None)
    cog = Memes(bot)
    monkeypatch.setattr(cog_module, "_avatar", AsyncMock(return_value=None))
    monkeypatch.setattr(cog_module.POOL, "all", AsyncMock(return_value=[]))
    return cog, channel, hera, toks, prompts, calls


def _message(channel, author, text, mentions=()):
    return NS(content=text, author=author, channel=channel, mentions=list(mentions), reply=AsyncMock())


async def _request(cog, channel, author, text):
    cog.last_sent.clear()
    message = _message(channel, author, text)
    assert await cog.maybe_chat_meme(message, called=True)
    await asyncio.gather(*cog.pending)
    return message


def test_request_makes_a_meme_about_the_named_member(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)

    async def run():
        message = _message(channel, toks, "Олег, сделай мем про Геру")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        file = message.reply.await_args.kwargs["file"]
        assert Image.open(file.fp).format == "PNG"
        assert "Мем заказали про Гера" in prompts[0] and "<hero>Гера</hero>" in prompts[0]
        assert "я опять 10/0" in prompts[0] and "variants" in prompts[0]
        assert calls[0]["economy"] is False  # заказанный мем может взять сильные модели
        # Сразу второй запрос — кулдаун, но сообщение всё равно «наше»: Олег не отвечает текстом поверх.
        assert await cog.maybe_chat_meme(_message(channel, toks, "Олег, кинь мем"), called=True)
        assert len(prompts) == 1

    asyncio.run(run())


def test_plain_request_uses_strong_models_and_spontaneous_does_not(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)
    monkeypatch.setattr(cog_module, "CHAT_CHANCE", 1.0)
    cog.bot.get_cog("Chat").mode_for = lambda ch: "chatty"

    async def run():
        await _request(cog, channel, hera, "Олег, кинь мем")
        cog.last_sent.clear()
        assert await cog.maybe_chat_meme(_message(channel, hera, "ну что, го играть?"), called=False)
        await asyncio.gather(*cog.pending)

    asyncio.run(run())
    assert [call["economy"] for call in calls] == [False, True]


def test_fifteen_requests_rotate_formats_and_heroes(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)

    async def run():
        for _ in range(15):
            message = await _request(cog, channel, hera, "Олег, кинь мем")
            assert "file" in message.reply.await_args.kwargs

    asyncio.run(run())
    history = cog.bot.get_cog("Chat").store.data[cog_module.HISTORY_KEY]["42"]
    assert len(history) == meme_mix.HISTORY_SIZE
    formats = [re.search(r'<format name="(\w+)">', prompt)[1] for prompt in prompts]
    heroes = [re.search(r"<hero>(.+?)</hero>", prompt)[1] for prompt in prompts]
    assert all(a != b for a, b in zip(formats, formats[1:]))
    assert all(a != b for a, b in zip(heroes, heroes[1:]))
    assert len(set(formats)) >= 6


def test_opted_out_member_is_never_drawn(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch, opted_out={5})

    async def run():
        message = _message(channel, toks, "Олег, сделай мем про Геру")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert message.reply.await_args.args[0] == cog_module.OPTED_OUT_LINE and not prompts

    asyncio.run(run())


def test_opted_out_member_is_not_in_facts_or_screenshots(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch, opted_out={8})

    async def run():
        for _ in range(8):
            await _request(cog, channel, toks, "Олег, кинь мем")

    asyncio.run(run())
    assert prompts and all("Тихон" not in prompt for prompt in prompts)


def test_model_down_tells_the_requester(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch, raise_llm=True)

    async def run():
        message = _message(channel, hera, "олег кинь мем")
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert message.reply.await_args.args[0] == cog_module.NO_MODEL_LINE

    asyncio.run(run())


@pytest.mark.parametrize("text,called", [("Олег, не надо мемов", True), ("кинь мем", False),
                                         ("Олег, как тебе этот мем вчерашний был, норм?", True)])
def test_not_a_request(monkeypatch, text, called):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)
    monkeypatch.setattr(cog_module, "CHAT_CHANCE", 0)
    assert not asyncio.run(cog.maybe_chat_meme(_message(channel, hera, text), called=called))
    assert not cog.pending


@pytest.mark.parametrize("text", ["олег про меня мем сделай", "Олег, мем про Костю", "олег сделай мем про банан и костю",
                                  "Олег сделай мем про человека у которого самый низкий винрейт в кастомках"])
def test_requests_find_the_right_person(monkeypatch, text):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)

    async def run():
        message = _message(channel, toks, text)
        assert await cog.maybe_chat_meme(message, called=True)
        await asyncio.gather(*cog.pending)
        assert "Мем заказали про Костяныч (Токс)" in prompts[0]
        assert "<hero>Костяныч (Токс)</hero>" in prompts[0]

    asyncio.run(run())


def test_unknown_picture_falls_back_to_the_requested_person(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch, pictures=("трон топа", "тапок"))
    avatars = []

    async def avatar(member):
        avatars.append(member.id)
        return None
    monkeypatch.setattr(cog_module, "_avatar", avatar)
    monkeypatch.setattr(cog, "_random_champion", AsyncMock(return_value=(None, "")))

    async def run():
        for _ in range(4):
            avatars.clear()
            await _request(cog, channel, hera, "Олег, сделай мем про Костяныча")
            assert avatars[0] == 6

    asyncio.run(run())


def test_busy_request_gets_an_answer_instead_of_silence(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)
    cog.busy.add(channel.id)
    message = _message(channel, hera, "Олег, кинь мем")
    assert asyncio.run(cog.maybe_chat_meme(message, called=True))
    assert message.reply.await_args.args[0] == cog_module.BUSY_LINE


def test_champion_art_is_downloaded_whole_not_just_the_first_chunk():
    body = b"\xff\xd8" + b"x" * 200_000

    class Content:
        async def read(self, n=-1):  # так читала старая версия: только первый кусок
            return body[:16384]

        async def iter_chunked(self, size):
            for start in range(0, len(body), 16384):
                yield body[start:start + 16384]

    class Response:
        status, content = 200, Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    cog = Memes(NS(get_cog=lambda name: None))
    cog._session = NS(closed=False, get=lambda url: Response())
    assert asyncio.run(cog._download("https://example.test/splash.jpg")) == body


def test_quiz_winner_gets_a_meme_about_the_answer(monkeypatch):
    cog, channel, hera, toks, prompts, calls = _setup(monkeypatch)
    monkeypatch.setattr(cog_module, "QUIZ_CHANCE", 1.0)
    cog.bot.get_cog("Chat").mode_for = lambda ch: "chatty"

    async def run():
        await cog.maybe_quiz_meme(channel, topic="lol", answer="Тимо", winner_id=5)
        await asyncio.gather(*cog.pending)

    asyncio.run(run())
    assert "<hero>Гера</hero>" in prompts[0] and "«Тимо»" in prompts[0]
    assert channel.send.await_args.kwargs["file"]
