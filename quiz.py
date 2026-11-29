"""Вопросы для смешанной викторины, выбор без повторов и проверка ответов."""
from __future__ import annotations

import io
import random
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from PIL import Image

QUESTION_KINDS = ("title", "spell", "portrait", "lore")
SPELL_KEYS = ("Q", "W", "E", "R")
TOPICS = {"science": "Наука", "games": "Игры", "culture": "Культура",
          "geography": "География", "lol": "League of Legends"}
HISTORY_LIMIT = 80


@dataclass
class Question:
    kind: str
    text: str
    answer: str
    champion_id: str
    hint: str = ""
    image: bytes | None = None
    aliases: tuple[str, ...] = ()

    @property
    def topic(self) -> str:
        return "lol" if self.champion_id else self.kind

    @property
    def history_key(self) -> str:
        return f"{self.topic}:{normalize(self.answer)}"

    def accepts(self, guess: str) -> bool:
        return is_correct(guess, self.answer, (*self.aliases, self.champion_id))


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text or "").casefold().replace("ё", "е")
    return re.sub(r"[^0-9a-zа-я]", "", folded)


def _distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


def is_correct(guess: str, answer: str, aliases: tuple[str, ...] = ()) -> bool:
    """Верно ли: регистр, пробелы и знаки не важны, одна опечатка в длинном имени прощается."""
    attempt = normalize(guess)
    if not attempt:
        return False
    for option in (answer, *aliases):
        target = normalize(option)
        if attempt == target:
            return True
        if len(target) >= 6 and abs(len(attempt) - len(target)) <= 1 and _distance(attempt, target) <= 1:
            return True
    return False


def least_recent(keys: Collection[str], history: Sequence[str]) -> str:
    """Случайный ещё не сыгранный вариант, а после полного круга — самый давний."""
    positions = {key: i for i, key in enumerate(history)}
    oldest = min(positions.get(key, -1) for key in keys)
    return random.choice([key for key in keys if positions.get(key, -1) == oldest])


def _card(topic: str, text: str, answer: str, clue: str, *aliases: str) -> Question:
    return Question(topic, text, answer, "", clue, aliases=aliases)


LOCAL_QUESTIONS = {
    "science": (
        _card("science", "У какого химического элемента символ Ag?", "Серебро", "Из него делали зеркала и монеты.", "Silver", "Аргентум", "Argentum"),
        _card("science", "Какой газ растения поглощают при фотосинтезе?", "Углекислый газ", "В молекуле один атом углерода и два атома кислорода.", "CO2", "Диоксид углерода"),
        _card("science", "Какой прибор записывает колебания земли при землетрясении?", "Сейсмограф", "На записи видны волны, прошедшие сквозь Землю.", "Сейсмометр"),
        _card("science", "Как называется переход вещества из твёрдого состояния сразу в газ?", "Сублимация", "Так исчезает кусочек сухого льда.", "Возгонка"),
        _card("science", "Какой элемент составляет большую часть массы Солнца?", "Водород", "Это первый элемент периодической таблицы.", "Hydrogen", "H"),
        _card("science", "Какие клетки крови переносят основную часть кислорода?", "Эритроциты", "Внутри них находится гемоглобин.", "Красные кровяные тельца", "Эритроцит"),
        _card("science", "На какой планете находится Большое красное пятно?", "Юпитер", "Это самая большая планета Солнечной системы.", "Юпитере", "Jupiter"),
        _card("science", "Как называется точка орбиты планеты, ближайшая к Солнцу?", "Перигелий", "Самая дальняя от Солнца точка называется афелием.", "Perihelion"),
    ),
    "games": (
        _card("games", "В какой игре из падающих фигур по четыре квадрата собирают горизонтальные линии?", "Тетрис", "Фигуры называются тетрамино.", "Tetris"),
        _card("games", "В какой серии игр Челл проходит испытания под присмотром GLaDOS?", "Portal", "Два связанных прохода можно открыть на стенах.", "Портал", "Portal 2", "Портал 2"),
        _card("games", "В какой игре для портала в Нижний мир обычно собирают обсидиановую рамку?", "Minecraft", "Рамку активируют огнивом.", "Майнкрафт"),
        _card("games", "Как зовут брата Марио, который носит зелёную кепку?", "Луиджи", "В собственной серии игр он охотится на привидений.", "Luigi", "Луиджи Марио"),
        _card("games", "Какая шахматная фигура может перепрыгивать через другие фигуры?", "Конь", "Её ход часто описывают буквой «Г».", "Конь шахматный", "Knight"),
        _card("games", "Какой настольной игре принадлежат точки 19×19 и чёрные и белые камни?", "Го", "Игроки окружают территорию, кладя камни на пересечения линий.", "Go", "Бадук", "Вэйци"),
        _card("games", "Как зовут героя серии The Legend of Zelda, которым игрок управляет в Ocarina of Time?", "Линк", "Его будит фея Нави.", "Link"),
        _card("games", "В какой серии игр учёный Гордон Фримен берёт в руки монтировку?", "Half-Life", "История начинается в исследовательском комплексе Black Mesa.", "Халф-Лайф", "Халф Лайф"),
    ),
    "culture": (
        _card("culture", "Какую картину Леонардо да Винчи также называют «Джокондой»?", "Мона Лиза", "Портрет с едва заметной улыбкой хранится в Лувре.", "Mona Lisa", "Мону Лизу"),
        _card("culture", "Кто написал балет «Щелкунчик»?", "Пётр Чайковский", "Он же написал музыку «Лебединого озера».", "Чайковский", "Пётр Ильич Чайковский"),
        _card("culture", "Кто написал повесть-сказку «Маленький принц»?", "Антуан де Сент-Экзюпери", "Французский писатель был лётчиком.", "Сент-Экзюпери", "Antoine de Saint-Exupéry"),
        _card("culture", "Как называется японское искусство складывать фигуры из бумаги?", "Оригами", "Одна из самых известных фигурок — журавлик.", "Origami"),
        _card("culture", "Кто написал «Звёздную ночь» с вихрями в небе и кипарисом на переднем плане?", "Винсент ван Гог", "Тому же художнику принадлежат «Подсолнухи».", "Ван Гог", "Van Gogh", "Vincent van Gogh"),
        _card("culture", "Какой детектив живёт на Бейкер-стрит вместе с доктором Ватсоном?", "Шерлок Холмс", "Его придумал Артур Конан Дойл.", "Холмс", "Шерлок", "Sherlock Holmes"),
        _card("culture", "Какой музыкальный инструмент звучит, когда музыкант водит руками возле антенн?", "Терменвокс", "Название связано с фамилией изобретателя Льва Термена.", "Theremin", "Теремин"),
        _card("culture", "Какой герой Сервантеса счёл ветряные мельницы великанами?", "Дон Кихот", "В пути его сопровождал Санчо Панса.", "Дон Кихот Ламанчский", "Don Quixote"),
    ),
    "geography": (
        _card("geography", "Какой пролив разделяет Аляску и Чукотку?", "Берингов пролив", "Через него проходит линия перемены дат.", "Берингов", "Bering Strait"),
        _card("geography", "Какая река проходит через Вену, Братиславу, Будапешт и Белград?", "Дунай", "Она впадает в Чёрное море.", "Danube", "Donau"),
        _card("geography", "Какой город является столицей Австралии?", "Канберра", "Его выбрали как компромисс между Сиднеем и Мельбурном.", "Canberra"),
        _card("geography", "Какой океан омывает восточный берег Африки?", "Индийский океан", "В нём находится Мадагаскар.", "Индийский", "Indian Ocean"),
        _card("geography", "В какой стране находится древний город Петра с высеченными в скале фасадами?", "Иордания", "Столица этой страны — Амман.", "Иордании", "Jordan"),
        _card("geography", "Какой самый большой по площади остров на Земле?", "Гренландия", "Большую часть его поверхности покрывает ледниковый щит.", "Greenland"),
        _card("geography", "На каком материке находится пустыня Атакама?", "Южная Америка", "Большая часть этой пустыни расположена в Чили.", "Южной Америке", "South America"),
        _card("geography", "Какое озеро считается самым глубоким в мире?", "Байкал", "Из него вытекает Ангара.", "Озеро Байкал", "Lake Baikal", "Baikal"),
    ),
    "lol": (
        _card("lol", "Как зовут чемпиона, чей спутник-голем носит имя Дейзи?", "Иверн", "Его называют Зелёным Отцом.", "Ivern"),
        _card("lol", "Кто из чемпионов призывает медведя Тибберса?", "Энни", "До призыва медвежонок помещается у неё в руках.", "Annie"),
        _card("lol", "У какого чемпиона четыре патрона в оружии «Шёпот»?", "Джин", "Этот ионийский стрелок одержим числом четыре.", "Jhin"),
        _card("lol", "Кто из чемпионов Фрельйорда носит пышные усы и защищает союзников огромным щитом?", "Браум", "Вместо щита ему служит волшебная дверь.", "Braum"),
        _card("lol", "Кого в League of Legends сопровождает ручной йети Виллумп?", "Нуну", "Этот мальчик из Фрельйорда играет на флейте.", "Nunu", "Нуну и Виллумп"),
        _card("lol", "Какая чемпионка играет на струнном инструменте этуаль?", "Сона", "Её абсолютное умение называется «Крещендо».", "Sona"),
    ),
}


def hint(answer: str) -> str:
    """Подсказка: первая буква и длина, остальное — подчёркивания (пробелы и дефисы видны)."""
    letters = [char if not char.isalpha() else "_" for char in answer]
    if letters:
        letters[0] = answer[0]
    return " ".join(letters)


def mask_name(text: str, names: list[str]) -> str:
    """Убирает имя чемпиона из описания, чтобы не подсказывать ответ."""
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        text = re.sub(re.escape(name), "███", text, flags=re.IGNORECASE)
    return text


def crop_portrait(data: bytes, size: int = 44, scale: int = 5, rng: random.Random | None = None) -> bytes:
    """Случайный кусочек портрета, увеличенный, — угадать по нему чемпиона."""
    rng = rng or random
    image = Image.open(io.BytesIO(data)).convert("RGB")
    width, height = image.size
    size = min(size, width, height)
    left, top = rng.randint(0, width - size), rng.randint(0, height - size)
    piece = image.crop((left, top, left + size, top + size)).resize((size * scale, size * scale), Image.NEAREST)
    buffer = io.BytesIO()
    piece.save(buffer, "PNG")
    return buffer.getvalue()


def build_question(kind: str, champion: dict, details: dict | None = None, portrait: bytes | None = None,
                   rng: random.Random | None = None) -> Question | None:
    """Вопрос из данных Data Dragon. champion — запись из champion.json, details — из champion/<id>.json."""
    rng = rng or random
    name, champion_id = champion["name"], champion["id"]
    if kind == "title" and champion.get("title"):
        return Question(kind, f"Чей это титул: **«{champion['title']}»**?", name, champion_id, hint(name))
    if kind == "lore" and champion.get("blurb"):
        blurb = mask_name(champion["blurb"], [name, champion_id])
        blurb = blurb[:350].rsplit(" ", 1)[0] + "…" if len(blurb) > 350 else blurb
        return Question(kind, f"Кто это?\n> {blurb}", name, champion_id, hint(name))
    if kind == "spell" and details:
        spells = details.get("spells") or []
        options = [(key, spell.get("name")) for key, spell in zip(SPELL_KEYS, spells) if spell.get("name")]
        passive = (details.get("passive") or {}).get("name")
        if passive:
            options.append(("пассивка", passive))
        if options:
            key, spell = rng.choice(options)
            return Question(kind, f"Чьё это умение ({key}): **«{spell}»**?", name, champion_id, hint(name))
    if kind == "portrait" and portrait:
        return Question(kind, "Чей это кусочек портрета? 🔍", name, champion_id, hint(name),
                        image=crop_portrait(portrait, rng=rng))
    return None
