"""Просьбы про сбор в чате: «Олег, переведи катаза в основной состав», «запиши меня в запас».

Как и роли, это решает код, а не нейросеть: модель только шутит, а менять состав должен тот,
у кого есть на это право. Других двигает организатор сбора, себя — кто угодно.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import discord

STATUS_IN = "in"
STATUS_SUB = "sub"
REMOVE = "remove"

VERB = re.compile(
    r"(?<!\w)(переведи|перекинь|переставь|перенеси|поставь|добавь|запиши|верни|отправь|засунь|кинь|"
    r"убери|выкинь|удали|вычеркни|выпиши)(?!\w)",
    re.IGNORECASE,
)
REMOVE_VERB = re.compile(r"(?<!\w)(убери|выкинь|удали|вычеркни|выпиши)(?!\w)", re.IGNORECASE)
# Без слова про сбор это не про состав: «Олег, добавь огонька» — просто болтовня.
CONTEXT = re.compile(r"состав|запас|сбор|кастомк|скрим|играющ|основн|старт|лобби|список", re.IGNORECASE)
# Куда: «в запас(ные)», «в (основной) состав», «в игру», «в старт».
TO_SUB = re.compile(r"(?<!\w)(в|во)\s+(\w+\s+)?запас", re.IGNORECASE)
# «в составе» — это вопрос «кто в составе?», а не просьба; поэтому «состав» без «е» на конце.
TO_IN = re.compile(r"(?<!\w)в\s+(основ|состав(?!е)|игр|старт|играющ)", re.IGNORECASE)
FROM_LOBBY = re.compile(r"(?<!\w)из\s+(сбора|кастомк\w*|скрима|списка|лобби|состава)", re.IGNORECASE)
SELF = re.compile(r"(?<!\w)(меня|себя|мне|себе)(?!\w)", re.IGNORECASE)
MENTION = re.compile(r"<@[!&]?\d+>")

# Несколько упоминаний — один список только при обычном перечислении.
TAGGED_LIST = re.compile(r"<@!?\d+>(?:(?:\s*,\s*(?:и\s+)?|\s+(?:и\s+)?)<@!?\d+>)*", re.IGNORECASE)
ADDRESS = re.compile(r"^\s*(?:(?:олег|олеж|олежа|олежка|кастомкин|пожалуйста|плиз)\b[\s,!:—-]*)+", re.I)
LIST_SEPARATOR = re.compile(r"\s*,\s*(?:и\s+)?|\s+и\s+", re.I)
# При одном теге остальной текст может быть комментарием («он овощ, кнопку нажать не может»), но не
# должен менять смысл просьбы: «меня вместо @A», «не переводи @A», второй глагол или второе направление.
CONFLICT = re.compile(r"(?<!\w)(меня|себя|мне|себе|вместо|кроме|никого)(?!\w)", re.IGNORECASE)
NEGATED_VERB = re.compile(r"(?<!\w)не\s+(?:\w+\s+)?" + VERB.pattern, re.IGNORECASE)
# Ответ на «Кого именно?»: только теги и слова-связки.
FILLER = re.compile(r"(?:вот|его|ее|её|их|это|этого|эту|этих|он|она|они|олег\w*|кастомкин|пожалуйста|плиз|пж|"
                    r"да|ну|ок|окей)", re.IGNORECASE)
GROUP = "\x00"
JOINED_LIST = re.compile(r"\x00\s*(?:,\s*(?:и\s+)?|и\s+)\w|\w\s*(?:,\s*(?:и\s+)?|\s+и\s+)\x00", re.IGNORECASE)
LOBBY_WORD = re.compile(
    r"(?:пожалуйста|плиз|в|во|из|на|место|основн\w*|"
    r"запас\w*|состав\w*|сбор\w*|кастомк\w*|скрим\w*|игр(?:у|е|ы|ающих|ающие)|старт\w*|лобби|спис\w*)",
    re.IGNORECASE,
)


def explicit_mentions(
    message: discord.Message, bot_id: int, candidates: list[discord.Member],
) -> list[discord.Member] | None:
    """Только теги из текста. Неизвестный тег или тег другого бота требует уточнения."""
    ids = {int(value) for value in re.findall(r"<@!?(\d+)>", getattr(message, "content", ""))} - {bot_id}
    if not ids:
        return []
    cached = {m.id: m for m in candidates if m.id in ids and not m.bot}
    targets = []
    for mention in message.mentions:
        if mention.id not in ids or mention.bot:
            continue
        member = cached.get(mention.id)
        if member is None and isinstance(mention, discord.Member) and mention.guild == message.guild:
            member = mention
        if member is not None:
            targets.append(member)
    return targets if {m.id for m in targets} == ids else None


def without_recipient_list(content: str, bot_id: int, members: list[discord.Member], *,
                           marker: str = " ") -> str | None:
    """Убираем единый список адресатов. Раздельные упоминания могут относиться к разным просьбам."""
    content = content.replace(f"<@{bot_id}>", " ").replace(f"<@!{bot_id}>", " ")
    groups = list(TAGGED_LIST.finditer(content))
    if len(groups) != 1:
        return None
    group = groups[0]
    ids = {int(value) for value in re.findall(r"<@!?(\d+)>", group[0])}
    if ids != {member.id for member in members}:
        return None
    return content[:group.start()] + marker + content[group.end():]


TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
})
# Латинские буквы, которые по-русски пишут иначе: kataz → «катаз», x → «кс».
LATIN_SOUNDS = str.maketrans({"x": "ks", "w": "v", "q": "k", "j": "zh"})
# Падежные окончания: «катаза», «катазу», «катазом», «анорию» (у Anoria окончание съедает «а»).
MAX_ENDING = 3
VOWELS = "aeiouy"


@dataclass
class LobbyRequest:
    status: str  # STATUS_IN, STATUS_SUB или REMOVE
    targets: list[discord.Member] = field(default_factory=list)
    ambiguous: bool = False


def normalize(text: str) -> str:
    """Имя к латинице без знаков: «Катаз» и «kataz» дают одно и то же."""
    text = text.casefold().translate(TRANSLIT).translate(LATIN_SOUNDS)
    return re.sub(r"[^a-z0-9]", "", text)


def name_keys(member: discord.Member) -> set[str]:
    keys = set()
    for name in (member.display_name, member.name, getattr(member, "global_name", None) or ""):
        key = normalize(name)
        if len(key) >= 3:
            keys.add(key)
        # Длинные ники с пробелами («Кексик Шмексик (ИТАЛЯ)») зовут по первому слову.
        first = normalize((name.split() or [""])[0])
        if len(first) >= 3:
            keys.add(first)
    return keys


def matches(word: str, member: discord.Member) -> bool:
    key = normalize(word)
    if len(key) < 3:
        return False
    for name in name_keys(member):
        if key == name or (key.startswith(name) and len(key) - len(name) <= MAX_ENDING):
            return True
        # Ник на гласную склоняется со сменой окончания: Anoria → «Анорию», «Анории».
        stem = name.rstrip(VOWELS)
        if len(stem) >= 3 and stem != name and key.startswith(stem) and len(key) - len(stem) <= MAX_ENDING:
            return True
        # «кат» → «kataz»: короткое прозвище в начале ника тоже годится, если не меньше 4 букв.
        if len(key) >= 4 and name.startswith(key):
            return True
    return False


def matching_members(name: str, candidates: list[discord.Member]) -> list[discord.Member]:
    key = name.casefold().strip(" @")
    if not key:
        return []
    exact = [m for m in candidates if key in {m.display_name.casefold(), m.name.casefold(),
                                               (getattr(m, "global_name", None) or "").casefold()}]
    return exact or [m for m in candidates if matches(key, m)]


def named_targets(
    text: str, candidates: list[discord.Member], author: discord.Member, *, has_verb: bool,
) -> tuple[list[discord.Member], bool]:
    command = ADDRESS.sub("", text)
    # В перечислении каждое слово на месте адресата — имя, даже если оно похоже на «Олег» или «игра».
    # Разбираем простой порядок «переведи А и Б в запас». Для более сложного просим теги.
    if LIST_SEPARATOR.search(command):
        verb = VERB.match(command)
        body = command[verb.end():].strip() if verb else command.strip()
        destination = re.search(r"\b(?:в|во|из)\s+", body, re.I)
        if destination is None:
            return [], True
        tail = body[destination.start():]
        words = LIST_SEPARATOR.split(body[:destination.start()].strip())
        if (len(words) < 2 or LIST_SEPARATOR.search(tail)
                or any(not LOBBY_WORD.fullmatch(w) for w in re.findall(r"\w+", tail))
                or any(not re.fullmatch(r"\w+(?:\.\w+)*", w) for w in words)):
            return [], True
    else:
        words = [word for word in re.findall(r"\w+(?:\.\w+)*", command)
                 if not (LOBBY_WORD.fullmatch(word) or VERB.fullmatch(word))]
    found = []
    unknown = False
    for word in words:
        options = [author] if SELF.fullmatch(word) else matching_members(word, candidates)
        if len(options) > 1:
            return [], True
        if not options:
            unknown = True
        elif options[0] not in found:
            found.append(options[0])
    if unknown and (has_verb or found):
        return [], True
    return found, False


def clear_command(command: str) -> bool:
    """Одна просьба с глаголом и одним направлением; лишние слова — комментарий, а не уточнение."""
    return (len(VERB.findall(command)) == 1 and not NEGATED_VERB.search(command) and not CONFLICT.search(command)
            and not (TO_SUB.search(command) and TO_IN.search(command)))


def only_mentions(message: discord.Message, bot_id: int) -> bool:
    """Сообщение — только теги (ответ на «Кого именно?»), без новой просьбы."""
    content = getattr(message, "content", "") or ""
    if not re.search(r"<@!?(\d+)>", content.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "")):
        return False
    words = re.findall(r"\w+", MENTION.sub(" ", content))
    return all(FILLER.fullmatch(word) or LIST_SEPARATOR.fullmatch(f" {word} ") for word in words)


def parse(
    message: discord.Message, bot_user: discord.abc.User, candidates: list[discord.Member]
) -> LobbyRequest | None:
    """None — это не просьба про состав сбора."""
    text = MENTION.sub(" ", message.content)
    has_verb = bool(VERB.search(text))
    if not CONTEXT.search(text):
        return None
    # Без глагола («Олег, Anoria в запас») — только если сказано, куда, и это не вопрос.
    if not has_verb and ("?" in text or not (TO_SUB.search(text) or TO_IN.search(text))):
        return None

    # Сначала «куда»: «убери из состава в запас» — это перевод в запас, а не удаление.
    if TO_SUB.search(text):
        status = STATUS_SUB
    elif TO_IN.search(text):
        status = STATUS_IN
    elif REMOVE_VERB.search(text) or FROM_LOBBY.search(text):
        status = REMOVE
    else:
        return None
    request = LobbyRequest(status)

    tagged = explicit_mentions(message, bot_user.id, candidates)
    if tagged is None:
        request.ambiguous = True
        return request
    request.targets = tagged
    if request.targets:
        remaining = without_recipient_list(message.content, bot_user.id, request.targets, marker=f" {GROUP} ")
        marked = ADDRESS.sub("", remaining) if remaining is not None else None
        # «<@3> и Seva», «Олега, <@4>»: к тегам пристёгнут адресат без тега — это надо уточнить.
        joined = marked is not None and JOINED_LIST.search(marked)
        command = marked.replace(GROUP, " ") if marked is not None and not joined else None
        strict = command is None or not has_verb
        if (command is None or (strict and (LIST_SEPARATOR.search(command)
                or any(not (LOBBY_WORD.fullmatch(word) or VERB.fullmatch(word))
                       for word in re.findall(r"\w+", command))))
                or (not strict and not clear_command(command))):
            request.ambiguous = True
            request.targets = []
            return request
    else:
        request.targets, request.ambiguous = named_targets(text, candidates, message.author, has_verb=has_verb)
        if request.ambiguous:
            return request
    if not request.targets and message.reference is not None:
        replied = getattr(message.reference.resolved, "author", None)
        if isinstance(replied, discord.Member) and not replied.bot:
            request.targets = [replied]
    # Без глагола и без понятно кого — скорее всего, это обычная реплика, пусть ответит Олег.
    if not has_verb and not request.targets:
        return None
    return request
