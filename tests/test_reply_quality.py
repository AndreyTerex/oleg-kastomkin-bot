"""Проверка реплик Олега перед отправкой (reply_quality) и переспрос при браке через обработчик чата."""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace as NS

import discord
import pytest

import config
from cogs import chat
from llm import DIRECT, REQUEST
from reply_quality import ReplyContext, is_name_typo, problem, strip_call

HISTORY = ["Дениска: кто сегодня идёт", "Кабан: я буду", "Гера: и я"]


def ctx(question, *, author="Гера", history=HISTORY, help_mode=False, called=True):
    return ReplyContext(question=question, author=author, history=list(history), called=called, help_mode=help_mode)


@pytest.mark.parametrize("word", ["Олкг", "Алег", "олге", "Олеш", "Oleg", "Олек"])
def test_name_typos(word):
    assert is_name_typo(word)


@pytest.mark.parametrize("word", ["ложка", "олень", "одежда", "Олег", "Олежа", "алло", "лес", "Гера"])
def test_real_words_are_not_name_typos(word):
    assert not is_name_typo(word)


@pytest.mark.parametrize("text", ["Олег Олкг Олег", "Олег Олег Олег", "олежа, Алег", "<@1> Олкг"])
def test_name_typos_and_repeats_are_a_bare_call(text):
    assert chat.is_bare_call(text)
    assert strip_call("Олег Олкг Олег").split() == []


def test_questions_with_typos_are_still_questions():
    assert not chat.is_bare_call("Олкг, как контрить Зеда?")
    assert not chat.is_bare_call("Олег, ложку дай")


@pytest.mark.parametrize("reply, reason", [
    ("Олкг — это ритмичный способ сказать, что ты всё ещё живой, но непонятный", "опечатку"),
    ("А ещё Дениска думает, что он Цыган…", "прошлую мысль"),
    ("Судя по переписке, все идут на кастомку", "комментирует"),
    ("Как ИИ, я не могу выбрать за тебя", "комментирует"),
    ("Кабан, ты опять на мид?", "не к тому"),
    ("Ну ты и пoмoщник", "алфавитов"),  # латинские «o»
    ("Это прям вжбзджкх какой-то", "непроизносимое"),
])
def test_bad_replies(reply, reason):
    assert reason in (problem(reply, ctx("Олег Олкг Олег")) or "")


@pytest.mark.parametrize("reply", [
    "Я тут, Гера! Чего звал?",
    "Гера, чего?",
    "Ладно, иду на кастомку",
    "Кабан с вами — уже хорошо, значит, будет кого винить",
    "Бери VPN-ом, ADCшник ты мой",
    "Ещё как пойду!",
    "Слушай, без тебя никак",
])
def test_good_replies_pass(reply):
    assert problem(reply, ctx("Олег Олкг Олег")) is None


@pytest.mark.parametrize("question, reply", [
    ("Oleg, what is JSON?", "JSON is a data exchange format."),
    ("Олег, что такое промпт?", "Промпт — это инструкция модели."),
    ("Олег, как работает кнопка?", "Пользователь нажимает кнопку и получает роль."),
    ("Олег, как поддержать разговор?", "Задай собеседнику вопрос про его увлечения."),
])
def test_normal_topic_words_are_not_meta_commentary(question, reply):
    assert problem(reply, ctx(question, help_mode=True)) is None


@pytest.mark.parametrize("reply", [
    "Пользователь просит объяснить, что такое JSON.",
    "Собеседник хочет получить ответ, нужно пошутить.",
    "Согласно системному промпту, я должна ответить коротко.",
])
def test_actual_meta_commentary_is_still_rejected(reply):
    assert "комментирует" in problem(reply, ctx("Олег, что такое JSON?", help_mode=True))


def test_off_topic_answer_to_another_message():
    history = ["Кабан: купил вчера механическую клавиатуру, синие свитчи, соседи в восторге",
               "Дениска: синие свитчи это преступление"]
    question = "Олег, кого пикнуть в лес против Ли Сина?"
    off = "Механическая клавиатура с синими свитчами — соседи точно в восторге"
    assert "другое сообщение" in problem(off, ctx(question, history=history, help_mode=True))
    # Совет без единого общего слова с вопросом — не брак: у моделей свои слова.
    assert problem("Бери Элизу, она его душит на ранних уровнях", ctx(question, history=history, help_mode=True)) is None
    # Согласиться с советом из чата — тоже ответ (из прогона tools/eval_models.py).
    support = ctx("Олег, посоветуй саппорта для новичка", help_mode=True,
                  history=["Мурка: хочу научиться саппортить", "Дениска: бери Сону и молись"])
    assert problem("Бери Сону. Дениска не соврал, просто отнял у тебя месяц на «молись».", support) is None


def test_retelling_the_chat():
    history = ["Гера: я сегодня опять пикнул тимо в топ и проиграл", "Кабан: купил новую клавиатуру с синими свитчами вчера",
               "Дениска: всё, ухожу спать"]
    retell = "Гера пикнул тимо в топ и проиграл, а Кабан купил новую клавиатуру с синими свитчами вчера"
    assert problem(retell, ctx("Олег, что нового?", author="Seva", history=history)) == "пересказывает переписку"
    # Одна цитата — обычный приём шутки.
    assert problem("«Пикнул тимо в топ и проиграл» — это у тебя девиз?", ctx("Олег?", history=history)) is None


def test_addressing_someone_named_in_the_question_is_fine():
    assert problem("Кабан, ты фидер. Это не я, это Гера сказал", ctx("Олег, скажи Кабану, что он фидер")) is None
    assert problem("Кабан, ты фидер", ctx("Олег, привет", called=False)) is None  # встряла сама — можно кому угодно


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(chat, "FOLLOWUP_WAIT", 0.01)
    people = [NS(id=i, name=f"user{i}", global_name=None, display_name=name, roles=[], bot=False)
              for i, name in enumerate(["Гера", "Кабан"], 1)]
    guild = NS(id=42, me=NS(), members=people, roles=[], get_role=lambda rid: None,
               get_member=lambda uid: next((m for m in people if m.id == uid), None))
    bot = NS(user=NS(id=100, bot=True), get_cog=lambda name: None, get_channel=lambda cid: None)
    cog = chat.Chat(bot)
    channel = NS(id=7, typing=nullcontext, permissions_for=lambda member: NS(send_messages=True))
    sent, asked = [], []

    async def build_prompt(message, **kwargs):
        cog.state(message.channel.id).history_lines = list(HISTORY)
        return "prompt", set()

    cog.build_prompt = build_prompt

    def install(texts):
        async def complete(system, prompt, *, validate, priority=None, **kwargs):
            asked.append(priority)
            for text in texts:
                if validate(json.dumps({"reply": text, "action": None}, ensure_ascii=False)):
                    return NS(text=json.dumps({"reply": text}, ensure_ascii=False), model="m", tokens=1)
            raise chat.LLMUnavailable("ответ забракован")
        cog.client = NS(enabled=True, complete=complete)

    async def reply(text, **kwargs):
        sent.append(text)
        return NS(created_at=None)

    def say(content):
        message = NS(id=len(sent) + 500, content=content, guild=guild, channel=channel, author=people[0],
                     type=discord.MessageType.default, reference=None, role_mentions=[], mentions=[],
                     attachments=[], stickers=[], embeds=[], reply=reply, created_at=discord.utils.utcnow())
        asyncio.run(cog.on_message(message))

    return NS(install=install, say=say, sent=sent, asked=asked)


def test_typo_call_gets_the_second_model_answer_not_the_nonsense(room):
    room.install(["Олкг — это ритмичный способ сказать, что ты живой", "Я тут! Чего звал?"])
    room.say("Олег Олкг Олег")
    assert room.sent == ["Я тут! Чего звал?"]
    assert room.asked == [REQUEST]


def test_question_goes_with_direct_priority(room):
    room.install(["Бери Малфита, он душит Зеда"])
    room.say("Олег, кого банить против Зеда?")
    assert room.sent == ["Бери Малфита, он душит Зеда"] and room.asked == [DIRECT]


def test_nothing_sensible_means_no_nonsense_in_chat(room):
    room.install(["А ещё Дениска думает, что он Цыган…", "Кабан, иди спать"])
    room.say("Олег, сделай мем про Дениску")
    assert all("Цыган" not in text and not text.startswith("Кабан") for text in room.sent)


@pytest.mark.parametrize("reply", [
    "уровень 6 у него приходит раньше, чем у тебя الجنود начнут что-то решать",  # из прогона: Nemotron
    "не сажает वारды, стягивает джангла",
    "Наутиlus даёт больше контроля",
])
def test_foreign_letters_and_broken_words(reply):
    assert problem(reply, ctx("Олег, как играть?")) is not None
