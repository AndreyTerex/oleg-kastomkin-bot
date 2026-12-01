"""Мемы про сервер: Олежка придумывает подписи по настоящим фактам, бот рисует картинку локально (Pillow).

Форматы, понятные русскоязычной LoL-компании: демотиватор, подпись сверху и снизу, «цитаты великих людей»
(настоящая реплика из чата), «ожидание / реальность», диалог «Я: … / Друг: …», «срочные новости кастомок»,
«нет / да» из двух артов чемпионов, карточка «стата не врёт» с настоящими цифрами и «скриншот переписки».
Ничего не берём из чужих лент: мем всегда про тех, кто сидит в этом чате.
"""
from __future__ import annotations

import io
import json
import re
import textwrap
from dataclasses import dataclass, replace

from PIL import Image, ImageDraw, ImageFont, ImageOps

FORMATS = ("demotivator", "macro", "quote", "versus", "dialog", "news", "drake", "statcard", "chat")
MAX_TOP = 90
MAX_BOTTOM = 140
MAX_LINE = 110
OLEG_NAME = "Олежка"

_FONT_DIRS = ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/", "/usr/share/fonts/TTF/",
              "C:/Windows/Fonts/")
_FONT_FILES = {
    "sans": ("DejaVuSans.ttf", "arial.ttf"),
    "bold": ("DejaVuSans-Bold.ttf", "arialbd.ttf"),
    "serif": ("DejaVuSerif.ttf", "times.ttf"),
    "serif_italic": ("DejaVuSerif-Italic.ttf", "DejaVuSerif.ttf", "timesi.ttf"),
}

# Без примеров подписей: модель переписывала их почти дословно («Элитный киберспорт» пять мемов подряд).
SYSTEM = (
    "Ты — Олежка, тренер дружеского Discord-сервера по League of Legends: друзья играют кастомки 5 на 5 ради "
    "кайфа, все друг друга знают. Ты придумываешь мемы про своих: всегда про одного конкретного человека и про "
    "один настоящий факт, который тебе дали, — его реплику из чата, его цифры в кастомках, запись на сбор, то, "
    "что ты о нём помнишь.\n"
    "Смешно, когда друг узнаёт себя: точная деталь из факта, преувеличение, неожиданный поворот в конце, его же "
    "слова против него, бытовое сравнение или сравнение с про-сценой. Подкол по-доброму, как свой человек в "
    "компании. Пиши по-русски, разговорно и коротко; можно сленг LoL (тильт, фид, ганк, инт, мейн, руинить). "
    "Не выдумывай событий, которых нет в фактах, и не меняй цифры. Не трогай внешность, семью, происхождение, "
    "здоровье. Не пиши от лица ИИ, не обращайся к заказчику, не задавай вопросов и не объясняй шутку. Избегай "
    "затёртых слов: «киберспорт», «элитный», «истинный фанат», «легенда». Отвечаешь только JSON."
)

# Что модель пишет для каждого формата. Поля без примеров текста — только смысл.
FORMAT_SPECS = {
    "demotivator": (
        "Демотиватор: картинка в чёрной рамке, под ней крупный заголовок и строка пояснения.",
        '"picture": ник из <people> или чемпион LoL по-русски, "top": заголовок 1–4 слова, '
        '"bottom": одна фраза-пояснение с поворотом, до 12 слов',
    ),
    "macro": (
        "Классический мем: белая подпись капсом сверху и снизу картинки — завязка и панчлайн одной мысли.",
        '"picture": ник из <people> или чемпион LoL, "top": завязка до 8 слов, "bottom": панчлайн до 8 слов',
    ),
    "quote": (
        "«Цитаты великих людей»: настоящая реплика героя из <quotes> в рамке рядом с его ч/б портретом. "
        "Выбери реплику, которая вне контекста звучит смешнее всего, а под именем — пафосный титул автора по фактам.",
        '"quote": номер реплики из <quotes>, "bottom": титул автора 2–7 слов (без его ника)',
    ),
    "versus": (
        "«Ожидание / реальность»: две картинки рядом. picture и top — ожидание, picture2 и bottom — реальность.",
        '"picture": ник из <people> или чемпион LoL, "picture2": другой ник или чемпион, "top": ожидание до 8 слов, '
        '"bottom": реальность до 10 слов',
    ),
    "dialog": (
        "Переписка-шутка «Я: … / Друг: …» текстом, под ней картинка-реакция. Последняя реплика — панчлайн.",
        '"lines": 2–4 реплики [кто, текст], кто — «Я», ник из <people> или «Олежка», текст до 12 слов; '
        '"picture": реакция — чемпион LoL по-русски или ник из <people>',
    ),
    "news": (
        "«Срочные новости кастомок»: картинка героя как в телеэфире, красная плашка «СРОЧНО», заголовок и бегущая строка.",
        '"top": заголовок новости 4–10 слов, серьёзным тоном теленовостей про смешной факт, '
        '"bottom": бегущая строка — абсурдное уточнение до 12 слов',
    ),
    "drake": (
        "«Нет / да»: два арта чемпионов друг под другом; от верхнего герой отказывается, нижний выбирает.",
        '"picture": чемпион LoL по-русски (отвергнутый вариант), "picture2": другой чемпион (выбранный), '
        '"top": от чего герой отказывается, до 8 слов, "bottom": что выбирает вместо этого, до 8 слов',
    ),
    "statcard": (
        "Карточка «Стата не врёт»: аватарка героя и его настоящие цифры из <rows> (их нарисуем сами).",
        '"top": диагноз по цифрам 2–5 слов, "bottom": вывод Олежки по этим цифрам одной фразой с подколом, до 14 слов',
    ),
    "chat": (
        "«Скриншот переписки»: настоящий кусок чата из <window> нарисуем как скриншот Discord.",
        '"top": подпись над скриншотом 3–10 слов, "bottom": короткий ответ Олежки в конце переписки до 12 слов '
        'или пустая строка',
    ),
}

PLAN_TASK = (
    "Придумай три РАЗНЫХ варианта мема про <fact> в формате <format>: каждый вариант — своим приёмом "
    "(преувеличение, неожиданная концовка, его же слова против него, бытовое сравнение, сравнение с про-сценой). "
    "Шутка только про этот факт: другие истории из чата не склеивай. Людей не из <people> не изображай. "
    "Подписи без кавычек, эмодзи и хэштегов. Потом выбери самый смешной вариант.\n"
    'Ответ строго JSON: {{"variants": [{{{fields}}}, ещё два таких же], "best": номер лучшего варианта с нуля}}'
)


@dataclass(frozen=True)
class Plan:
    format: str
    picture: str
    top: str
    bottom: str = ""
    picture2: str = ""
    lines: tuple[tuple[str, str], ...] = ()
    rows: tuple[tuple[str, str], ...] = ()

    @property
    def caption(self) -> str:
        return " / ".join(part for part in (self.top, self.bottom, *(t for _w, t in self.lines)) if part)


def plan_prompt(fmt: str) -> str:
    description, fields = FORMAT_SPECS[fmt]
    return (f'<format name="{fmt}">{description}</format>\n\n<task>' + PLAN_TASK.format(fields=fields) + "</task>")


def _clean(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split()).strip().strip("«»\"“”")
    text = re.sub(r"<@[!&]?\d+>|@(everyone|here)", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:—- ") + "…"
    if text.count("«") > text.count("»"):
        text += "»"  # «Нажал «Играю» — модель часто теряет закрывающую кавычку
    return text


# Обязательные поля формата. picture у «своих» форматов (новости, стата, цитата, переписка) — аватарка героя.
REQUIRED = {
    "demotivator": ("picture", "top", "bottom"),
    "macro": ("picture", "top", "bottom"),
    "quote": ("top",),
    "versus": ("picture", "picture2", "top", "bottom"),
    "dialog": ("lines",),
    "news": ("top", "bottom"),
    "drake": ("picture", "picture2", "top", "bottom"),
    "statcard": ("bottom",),
    "chat": ("top",),
}


def _lines(value) -> tuple[tuple[str, str], ...]:
    """[["Я", "текст"], …] или [{"who": …, "text": …}] → пары; мусорные реплики выкидываем."""
    if not isinstance(value, list):
        return ()
    pairs = []
    for item in value[:4]:
        if isinstance(item, dict):
            item = [item.get("who") or item.get("name"), item.get("text")]
        if isinstance(item, (list, tuple)) and len(item) == 2:
            who, text = _clean(item[0], 24).rstrip(":"), _clean(item[1], MAX_LINE)
            if who and text:
                pairs.append((who, text))
    return tuple(pairs) if len(pairs) >= 2 else ()


def parse_plan(raw, fmt: str | None = None, *, quotes: tuple[str, ...] = (), banned=()) -> Plan | None:
    """JSON модели → план мема. Сломанный или пустой план — None (попробуем другой вариант или модель).

    fmt — формат, который выбрал код (поле format модели тогда не важно); quotes — настоящие реплики героя
    для «цитаты»: цитату модель только выбирает по номеру, сочинять её нельзя; banned — ники тех, кого
    на мемах быть не должно.
    """
    if isinstance(raw, str):
        raw = _json(raw)
    if not isinstance(raw, dict):
        return None
    fmt = fmt or raw.get("format")
    if fmt not in FORMATS:
        return None
    top = raw.get("top")
    if fmt == "quote" and quotes:
        top = _pick_quote(raw.get("quote", top), quotes)
    top_limit = MAX_BOTTOM if fmt == "quote" else MAX_TOP
    plan = Plan(fmt, _clean(raw.get("picture"), 60), _clean(top, top_limit), _clean(raw.get("bottom"), MAX_BOTTOM),
                _clean(raw.get("picture2"), 60), _lines(raw.get("lines")))
    if any(not getattr(plan, name) for name in REQUIRED[fmt]):
        return None
    texts = [plan.top, plan.bottom, *(text for _who, text in plan.lines), *(who for who, _text in plan.lines)]
    if any(_junk(text) for text in texts):
        return None
    if any(text and _example_copy(text) for text in texts):
        return None  # затёртый штамп вместо своей шутки
    lowered = " ".join([*texts, plan.picture, plan.picture2]).casefold()
    if any(name and name.casefold() in lowered for name in banned):
        return None
    return plan


def parse_variants(raw: str, fmt: str, *, quotes: tuple[str, ...] = (), banned=()) -> tuple[list[Plan], int | None]:
    """Три варианта модели → годные планы и номер того, который модель считает лучшим (среди годных)."""
    data = _json(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return [], None
    variants = data.get("variants")
    if not isinstance(variants, list):
        variants = [data]  # модель ответила одним планом — тоже годится
    plans, best = [], None
    wanted = data.get("best")
    for index, variant in enumerate(variants[:5]):
        plan = parse_plan(variant, fmt, quotes=quotes, banned=banned) if isinstance(variant, dict) else None
        if plan is None or plan in plans:
            continue
        if isinstance(wanted, int) and wanted == index:
            best = len(plans)
        plans.append(plan)
    return plans, best


def _json(text: str):
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except ValueError:
        return None


def _pick_quote(value, quotes: tuple[str, ...]) -> str:
    """Номер реплики (или её текст) → сама реплика; выдуманная цитата — пусто."""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, int) and not isinstance(value, bool):
        for index in (value, value - 1):  # модели нумеруют и с нуля, и с единицы
            if 0 <= index < len(quotes):
                return quotes[index]
        return ""
    if isinstance(value, str):
        key = _norm(value)
        for quote in quotes:
            if key and (key == _norm(quote) or (len(key) >= 12 and key in _norm(quote))):
                return quote
    return ""


def _norm(text: str) -> str:
    return re.sub(r"[^\w]", "", text.casefold().replace("ё", "е"))


# Слабые модели иногда пишут мусор: странные буквы («хостЋ»), маски «█», обращения к заказчику и вопросы.
_ODD_CHARS = re.compile(r"[^\w\s.,!?…:;—–\-«»\"'’()%/+№#&=~*]|[ЂЃЉЊЋЌЎЏђѓљњћќўџ]")
_META = re.compile(r"что изобразить|спасибо за|оперативн|твои просьбы|как (?:ии|бот|модель)|не могу (?:сделать|нарисовать)|"
                   r"я начала с|вот (?:мем|ваш мем)|держи мем|вариант \d|<(?:fact|people|chat|format)", re.IGNORECASE)

# Штампы, которые модели повторяли из мема в мем, — подпись почти целиком из них бракуем.
CLICHE_CAPTIONS = (
    "Элитный киберспорт",
    "Разнёс друзей в игре, где даже LP не дают",
    "Киберспорт в кастомках ради кайфа",
    "Истинный фанат киберспорта",
    "Заказной контент",
    "Срочные новости кастомок",
)
_EXAMPLE_WORDS = [set(re.findall(r"\w{4,}", line.casefold())) for line in CLICHE_CAPTIONS]


def _example_copy(text: str) -> bool:
    """Подпись почти целиком из слов одного штампа («Элитный киберспорт», «Разнёс друзей… LP не дают»)."""
    words = set(re.findall(r"\w{4,}", text.casefold()))
    return any(len(words & example) >= max(2, len(example) * 2 // 3) for example in _EXAMPLE_WORDS)


def _junk(text: str) -> bool:
    return bool(text) and (bool(_ODD_CHARS.search(text)) or bool(_META.search(text)) or text.count("?") > 1)


# --- отрисовка ----------------------------------------------------------------

_EMOJI = re.compile(r"<a?:\w+:\d+>|[\U00010000-\U0010FFFF\uFE0F\u200D\u20E3]")


def _safe(text: str) -> str:
    """Эмодзи шрифт не умеет — вместо квадратиков их просто нет."""
    return " ".join(_EMOJI.sub("", text or "").split())


def _font(kind: str, size: int):
    for directory in _FONT_DIRS:
        for name in _FONT_FILES[kind]:
            try:
                return ImageFont.truetype(directory + name, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _picture(data: bytes | None, size: tuple[int, int]) -> Image.Image:
    """Картинка, обрезанная по центру до нужных пропорций. Нет картинки — тёмный градиент."""
    if data:
        try:
            image = Image.open(io.BytesIO(data)).convert("RGB")
            return ImageOps.fit(image, size, Image.LANCZOS, centering=(0.5, 0.35))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    gradient = Image.linear_gradient("L").resize(size)
    return ImageOps.colorize(gradient, (34, 38, 52), (78, 66, 110))


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> list[str]:
    """Строки, которые помещаются в ширину. Слишком длинное слово режется."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        words, line = paragraph.split(), ""
        for word in words:
            candidate = f"{line} {word}".strip()
            if draw.textlength(candidate, font=font) <= width:
                line = candidate
                continue
            if line:
                lines.append(line)
            while draw.textlength(word, font=font) > width and len(word) > 1:
                cut = max(1, int(len(word) * width / draw.textlength(word, font=font)) - 1)
                lines.append(word[:cut])
                word = word[cut:]
            line = word
        if line:
            lines.append(line)
    return lines or [""]


def _fit_text(draw, text: str, kind: str, width: int, start: int, max_lines: int):
    """Самый крупный шрифт, при котором текст влезает в max_lines строк."""
    size = start
    while True:
        font = _font(kind, size)
        lines = _wrap(draw, text, font, width)
        if len(lines) <= max_lines or size <= 14:
            return font, lines[:max_lines]
        size -= 3


def _line_height(font) -> int:
    size = getattr(font, "size", 20)
    return int(size * 1.22)


def _centered(draw, lines, font, y: int, width: int, fill, *, stroke=0, left: int = 0) -> int:
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font, stroke_width=stroke)
        draw.text((left + (width - (box[2] - box[0])) // 2, y), line, font=font, fill=fill,
                  stroke_width=stroke, stroke_fill="black")
        y += (box[3] - box[1]) + max(6, font.size // 5) if hasattr(font, "size") else 24
    return y


def _left(draw, lines, font, x: int, y: int, fill) -> int:
    for line in lines:
        draw.text((x, y), line, font=font, fill=fill)
        y += _line_height(font)
    return y


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def _circle(image: Image.Image, side: int) -> tuple[Image.Image, Image.Image]:
    scale = 4  # гладкий край: маска рисуется крупнее и уменьшается
    mask = Image.new("L", (side * scale, side * scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, side * scale - 1, side * scale - 1), fill=255)
    return image.resize((side, side), Image.LANCZOS), mask.resize((side, side), Image.LANCZOS)


_NICK_COLORS = ((241, 196, 15), (46, 204, 113), (52, 152, 219), (230, 126, 34), (155, 89, 182), (26, 188, 156),
                (233, 30, 99), (88, 101, 242))


def demotivator(picture: bytes | None, title: str, subtitle: str) -> bytes:
    width, pad, frame = 900, 70, 6
    inner = (width - 2 * pad, 520)
    canvas = Image.new("RGB", (width, 1200), "black")
    draw = ImageDraw.Draw(canvas)
    x0, y0 = pad, 50
    draw.rectangle((x0 - frame - 4, y0 - frame - 4, x0 + inner[0] + frame + 3, y0 + inner[1] + frame + 3),
                   outline="white", width=frame // 2)
    canvas.paste(_picture(picture, inner), (x0, y0))
    title_font, title_lines = _fit_text(draw, _safe(title).upper(), "serif", width - 80, 64, 2)
    y = _centered(draw, title_lines, title_font, y0 + inner[1] + 40, width, "white")
    sub_font, sub_lines = _fit_text(draw, _safe(subtitle), "sans", width - 120, 32, 3)
    y = _centered(draw, sub_lines, sub_font, y + 10, width, (225, 225, 225))
    return _png(canvas.crop((0, 0, width, min(1200, y + 45))))


def macro(picture: bytes | None, top: str, bottom: str) -> bytes:
    size = (900, 640)
    canvas = _picture(picture, size)
    draw = ImageDraw.Draw(canvas)
    font, lines = _fit_text(draw, _safe(top).upper(), "bold", size[0] - 50, 64, 2)
    _centered(draw, lines, font, 18, size[0], "white", stroke=4)
    font, lines = _fit_text(draw, _safe(bottom).upper(), "bold", size[0] - 50, 64, 3)
    height = sum(draw.textbbox((0, 0), line, font=font, stroke_width=4)[3] + 10 for line in lines)
    _centered(draw, lines, font, size[1] - height - 22, size[0], "white", stroke=4)
    return _png(canvas)


def quote(picture: bytes | None, text: str, author: str, title: str = "") -> bytes:
    width, height, side = 1000, 540, 360
    canvas = Image.new("RGB", (width, height), (18, 18, 20))
    portrait = ImageOps.grayscale(_picture(picture, (side, side))).convert("RGB")
    portrait, mask = _circle(portrait, side)
    canvas.paste(portrait, (40, (height - side) // 2), mask)
    draw = ImageDraw.Draw(canvas)
    left, area = side + 80, width - side - 120
    draw.text((left, 36), "ЦИТАТЫ ВЕЛИКИХ ЛЮДЕЙ", font=_font("bold", 26), fill=(150, 150, 155))
    text = _safe(text)
    font, lines = _fit_text(draw, f"«{text[:1].upper()}{text[1:]}»", "serif_italic", area, 46, 6)
    small, title_lines = _fit_text(draw, _safe(title), "serif_italic", area, 24, 2) if title else (None, [])
    # Короткая цитата — посередине, а не прилипшей к заголовку с пустотой снизу.
    block = len(lines) * _line_height(font) + 24 + 44 + len(title_lines) * _line_height(small or font)
    y = _left(draw, lines, font, left, max(100, (height - block) // 2 + 20), "white")
    y = min(height - 110, y + 24)
    draw.text((left, y), f"— {_safe(author)}", font=_font("serif", 32), fill=(200, 200, 205))
    if title_lines:
        _left(draw, title_lines, small, left + 30, y + 44, (140, 140, 148))
    return _png(canvas)


def versus(first: bytes | None, second: bytes | None, expectation: str, reality: str) -> bytes:
    panel, gap, header = (440, 440), 20, 70
    width = panel[0] * 2 + gap * 3
    canvas = Image.new("RGB", (width, header + panel[1] + 200), "white")
    draw = ImageDraw.Draw(canvas)
    bottom = header + panel[1]
    for index, (label, data, caption) in enumerate((("ОЖИДАНИЕ", first, expectation),
                                                    ("РЕАЛЬНОСТЬ", second, reality))):
        left = gap + index * (panel[0] + gap)
        _centered(draw, [label], _font("bold", 40), 14, panel[0], "black", left=left)
        canvas.paste(_picture(data, panel), (left, header))
        font, lines = _fit_text(draw, _safe(caption), "sans", panel[0] - 10, 30, 4)
        bottom = max(bottom, _centered(draw, lines, font, header + panel[1] + 14, panel[0], "black", left=left))
    return _png(canvas.crop((0, 0, width, bottom + 24)))


def dialog(picture: bytes | None, lines: tuple[tuple[str, str], ...]) -> bytes:
    """«Я: … / Друг: …» чёрным по белому, под переписку — картинка-реакция."""
    width, pad = 900, 44
    canvas = Image.new("RGB", (width, 2000), "white")
    draw = ImageDraw.Draw(canvas)
    size = 38 if sum(len(text) for _w, text in lines) < 160 else 32
    bold, regular = _font("bold", size), _font("sans", size)
    y = pad
    for who, text in lines:
        label = f"{_safe(who)}:"
        indent = int(draw.textlength(label + " ", font=bold))
        if indent > width // 3:  # длинный ник — текст с новой строки
            draw.text((pad, y), label, font=bold, fill="black")
            y += _line_height(bold)
            indent = 0
        else:
            draw.text((pad, y), label, font=bold, fill="black")
        wrapped = _wrap(draw, _safe(text), regular, width - 2 * pad - indent)
        y = _left(draw, wrapped, regular, pad + indent, y, (20, 20, 20)) + size // 2
    y += 10
    image_size = (width - 2 * pad, 470)
    canvas.paste(_picture(picture, image_size), (pad, y))
    return _png(canvas.crop((0, 0, width, y + image_size[1] + pad)))


def news(picture: bytes | None, headline: str, ticker: str) -> bytes:
    """«Срочные новости кастомок»: кадр эфира, красная плашка, заголовок и бегущая строка."""
    width, height = 960, 640
    canvas = _picture(picture, (width, height))
    shade = Image.linear_gradient("L").resize((width, height)).point(lambda v: max(0, v - 90) * 2)
    canvas = Image.composite(Image.new("RGB", (width, height), "black"), canvas, shade)
    draw = ImageDraw.Draw(canvas)
    red, navy = (206, 17, 38), (16, 28, 64)
    logo = _font("bold", 26)
    logo_w = int(draw.textlength("КАСТОМКИ 24", font=logo))
    draw.rectangle((26, 26, 26 + logo_w + 28, 72), fill=red)
    draw.text((40, 33), "КАСТОМКИ 24", font=logo, fill="white")
    live = _font("bold", 20)
    live_x = 26 + logo_w + 40
    draw.rectangle((live_x, 26, live_x + int(draw.textlength("ПРЯМОЙ ЭФИР", font=live)) + 44, 72), fill=(0, 0, 0))
    draw.ellipse((live_x + 12, 42, live_x + 26, 56), fill=red)
    draw.text((live_x + 34, 37), "ПРЯМОЙ ЭФИР", font=live, fill="white")

    head_font, head_lines = _fit_text(draw, _safe(headline).upper(), "bold", width - 60, 40, 2)
    tick_font, tick_lines = _fit_text(draw, _safe(ticker), "sans", width - 230, 26, 1)
    head_h = len(head_lines) * _line_height(head_font) + 26
    tick_h = 50
    head_top = height - tick_h - head_h
    draw.rectangle((0, head_top - 44, 190, head_top), fill=red)
    draw.text((22, head_top - 39), "СРОЧНО", font=_font("bold", 30), fill="white")
    draw.rectangle((0, head_top, width, head_top + head_h), fill="white")
    _left(draw, head_lines, head_font, 30, head_top + 13, (10, 10, 10))
    draw.rectangle((0, height - tick_h, width, height), fill=navy)
    draw.rectangle((0, height - tick_h, 180, height), fill=(250, 204, 21))
    draw.text((16, height - tick_h + 12), "КАСТОМКИ", font=_font("bold", 22), fill=navy)
    draw.text((200, height - tick_h + 10), tick_lines[0], font=tick_font, fill="white")
    return _png(canvas)


def drake(rejected: bytes | None, chosen: bytes | None, no: str, yes: str) -> bytes:
    """«Нет / да»: верхний арт тусклый с красным крестиком, нижний — с зелёной галочкой."""
    side, width = 420, 920
    canvas = Image.new("RGB", (width, side * 2), (250, 248, 243))
    draw = ImageDraw.Draw(canvas)
    first = _picture(rejected, (side, side))
    first = Image.blend(first, ImageOps.grayscale(first).convert("RGB"), 0.65)
    canvas.paste(first, (0, 0))
    canvas.paste(_picture(chosen, (side, side)), (0, side))
    for row, (text, good) in enumerate(((no, False), (yes, True))):
        top = row * side
        cx, cy, r = side - 50, top + side - 50, 32
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(46, 160, 67) if good else (210, 40, 40),
                     outline="white", width=4)
        if good:
            draw.line((cx - 15, cy + 1, cx - 4, cy + 13, cx + 17, cy - 12), fill="white", width=8, joint="curve")
        else:
            draw.line((cx - 13, cy - 13, cx + 13, cy + 13), fill="white", width=8)
            draw.line((cx - 13, cy + 13, cx + 13, cy - 13), fill="white", width=8)
        area = width - side - 60
        font, lines = _fit_text(draw, _safe(text), "bold", area, 46, 5)
        block = len(lines) * _line_height(font)
        _left(draw, lines, font, side + 30, top + (side - block) // 2, (25, 25, 25) if good else (110, 110, 110))
    draw.line((0, side, width, side), fill=(200, 196, 188), width=3)
    return _png(canvas)


def statcard(picture: bytes | None, name: str, rows: tuple[tuple[str, str], ...], title: str, verdict: str) -> bytes:
    """«Стата не врёт»: аватарка, настоящие цифры плитками и вывод Олежки."""
    width = 960
    canvas = Image.new("RGB", (width, 1100), (20, 22, 30))
    draw = ImageDraw.Draw(canvas)
    gold, muted, tile = (240, 197, 65), (150, 156, 175), (37, 41, 56)
    draw.rectangle((0, 0, width, 64), fill=(30, 33, 45))
    draw.text((36, 14), "СТАТА НЕ ВРЁТ", font=_font("bold", 32), fill=gold)
    note = _font("sans", 20)
    draw.text((width - 36 - draw.textlength("кастомки сервера", font=note), 24), "кастомки сервера", font=note,
              fill=muted)
    side = 190
    avatar, mask = _circle(_picture(picture, (side, side)), side)
    draw.ellipse((36, 92, 36 + side + 12, 92 + side + 12), fill=gold)
    canvas.paste(avatar, (42, 98), mask)
    text_x = 36 + side + 44
    name_font, name_lines = _fit_text(draw, _safe(name), "bold", width - text_x - 36, 54, 1)
    draw.text((text_x, 118), name_lines[0], font=name_font, fill="white")
    if title:
        diag_font, diag_lines = _fit_text(draw, "Диагноз: " + _safe(title), "sans", width - text_x - 36, 32, 2)
        _left(draw, diag_lines, diag_font, text_x, 196, (255, 120, 120))
    y = 92 + side + 40
    columns, gap = 3, 18
    tile_w = (width - 72 - gap * (columns - 1)) // columns
    shown = rows or (("Каток", "—"),)
    for index, (label, value) in enumerate(shown[:6]):
        col, row = index % columns, index // columns
        x0, y0 = 36 + col * (tile_w + gap), y + row * (118 + gap)
        draw.rounded_rectangle((x0, y0, x0 + tile_w, y0 + 118), radius=16, fill=tile)
        draw.text((x0 + 20, y0 + 16), _safe(label), font=_font("sans", 21), fill=muted)
        value_font, value_lines = _fit_text(draw, _safe(value), "bold", tile_w - 40, 42, 1)
        draw.text((x0 + 20, y0 + 54), value_lines[0], font=value_font, fill="white")
    rows_count = (len(shown[:6]) + columns - 1) // columns
    y += rows_count * (118 + gap) + 12
    verdict_font, verdict_lines = _fit_text(draw, _safe(verdict), "sans", width - 120, 32, 3)
    block = len(verdict_lines) * _line_height(verdict_font) + 36
    draw.rounded_rectangle((36, y, width - 36, y + block), radius=14, fill=(44, 38, 30))
    draw.rectangle((36, y, 44, y + block), fill=gold)
    _left(draw, verdict_lines, verdict_font, 68, y + 18, (250, 240, 220))
    y += block + 26
    draw.text((36, y), f"— {OLEG_NAME}, проверила по таблице каток", font=_font("sans", 20), fill=muted)
    return _png(canvas.crop((0, 0, width, y + 50)))


def chat_screenshot(lines: tuple[tuple[str, str], ...], caption: str, reply: str = "") -> bytes:
    """Подпись сверху и настоящий кусок переписки в стиле тёмного Discord."""
    width, pad = 900, 30
    canvas = Image.new("RGB", (width, 2400), (49, 51, 56))
    draw = ImageDraw.Draw(canvas)
    cap_font, cap_lines = _fit_text(draw, _safe(caption), "bold", width - 2 * pad, 42, 3)
    cap_h = len(cap_lines) * _line_height(cap_font) + 2 * pad
    draw.rectangle((0, 0, width, cap_h), fill="white")
    _left(draw, cap_lines, cap_font, pad, pad, "black")
    y = cap_h + 22
    name_font, text_font, time_font = _font("bold", 26), _font("sans", 26), _font("sans", 18)
    messages = list(lines) + ([(OLEG_NAME, reply)] if reply else [])
    previous, colors = None, {}
    for who, text in messages:
        who, text = _safe(who) or "?", _safe(text)
        oleg = who == OLEG_NAME
        color = (255, 115, 170) if oleg else colors.setdefault(who, _NICK_COLORS[len(colors) % len(_NICK_COLORS)])
        if who != previous:
            y += 14
            draw.ellipse((pad, y, pad + 56, y + 56), fill=color)
            initial = who[0].upper()
            initial_font = _font("bold", 28)
            box = draw.textbbox((0, 0), initial, font=initial_font)
            draw.text((pad + 28 - (box[2] - box[0]) // 2 - box[0], y + 28 - (box[3] - box[1]) // 2 - box[1]),
                      initial, font=initial_font, fill="white")
            x = pad + 76
            draw.text((x, y), who, font=name_font, fill=color)
            x += int(draw.textlength(who, font=name_font)) + 10
            if oleg:
                draw.rounded_rectangle((x, y + 4, x + 54, y + 28), radius=5, fill=(88, 101, 242))
                draw.text((x + 8, y + 5), "БОТ", font=_font("bold", 16), fill="white")
                x += 64
            draw.text((x, y + 6), "сегодня", font=time_font, fill=(148, 155, 164))
            y += 36
        wrapped = _wrap(draw, text, text_font, width - pad - 76 - pad)
        y = _left(draw, wrapped, text_font, pad + 76, y, (219, 222, 225)) + 4
        previous = who
    return _png(canvas.crop((0, 0, width, min(2400, y + 30))))


def render(plan: Plan, first: bytes | None, second: bytes | None = None, *, author: str = "") -> bytes:
    author = author or plan.picture
    if plan.format == "demotivator":
        return demotivator(first, plan.top, plan.bottom)
    if plan.format == "macro":
        return macro(first, plan.top, plan.bottom)
    if plan.format == "quote":
        return quote(first, plan.top, author, plan.bottom)
    if plan.format == "dialog":
        return dialog(first, plan.lines or (("Я", plan.top), (author or "Друг", plan.bottom or "…")))
    if plan.format == "news":
        return news(first, plan.top, plan.bottom)
    if plan.format == "drake":
        return drake(first, second, plan.top, plan.bottom)
    if plan.format == "statcard":
        return statcard(first, author, plan.rows, plan.top, plan.bottom)
    if plan.format == "chat":
        return chat_screenshot(plan.lines or ((author or "?", plan.bottom or "…"),), plan.top,
                               plan.bottom if plan.lines else "")
    return versus(first, second, plan.top, plan.bottom)


def with_facts(plan: Plan, *, window=(), rows=()) -> Plan:
    """Настоящие данные в план: кусок переписки для «скриншота», цифры для «статы»."""
    if plan.format == "chat" and window:
        return replace(plan, lines=tuple(window))
    if plan.format == "statcard" and rows:
        return replace(plan, rows=tuple(rows))
    return plan


def wrap_plain(text: str, width: int = 60) -> str:
    """Подпись к мему текстом, если картинку нарисовать не вышло."""
    return "\n".join(textwrap.wrap(text, width))
