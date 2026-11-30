"""Мемы про сервер: Олежка придумывает подпись по чату, бот рисует картинку локально (Pillow).

Картинка — аватарка участника или сплэш-арт чемпиона. Форматы, понятные русскоязычной компании:
демотиватор, подпись сверху и снизу, «цитаты великих людей» и «ожидание / реальность».
Ничего не берём из чужих лент: мем всегда про тех, кто сидит в этом чате.
"""
from __future__ import annotations

import io
import json
import re
import textwrap
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont, ImageOps

FORMATS = ("demotivator", "macro", "quote", "versus")
MAX_TOP = 90
MAX_BOTTOM = 140

_FONT_DIRS = ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/", "/usr/share/fonts/TTF/",
              "C:/Windows/Fonts/")
_FONT_FILES = {
    "sans": ("DejaVuSans.ttf", "arial.ttf"),
    "bold": ("DejaVuSans-Bold.ttf", "arialbd.ttf"),
    "serif": ("DejaVuSerif.ttf", "times.ttf"),
    "serif_italic": ("DejaVuSerif-Italic.ttf", "DejaVuSerif.ttf", "timesi.ttf"),
}

SYSTEM = (
    "Ты делаешь мемы для дружеского Discord-сервера по League of Legends, где играют кастомки ради кайфа. "
    "Пишешь по-русски, коротко и смешно, как в пабликах с демотиваторами. Шутишь про конкретного человека "
    "и конкретный факт из данных, по-доброму или с лёгким подколом. Не пишешь от своего лица, не обращаешься "
    "к читателю, не задаёшь вопросов, не объясняешь шутку. Отвечаешь только JSON.\n"
    "Примеры ниже показывают только форму — их слова и шутки не повторяй, придумай своё по данным:\n"
    '{"hook": "Гера хвастается 12/1 на Ясуо в кастомке", "format": "demotivator", "picture": "Ясуо", '
    '"top": "Элитный киберспорт", "bottom": "Разнёс друзей в игре, где даже LP не дают"}\n'
    '{"hook": "Костяныч опять не нажал «Играю»", "format": "versus", "picture": "Костяныч", "picture2": "Тимо", '
    '"top": "Как я записался на кастомку", "bottom": "Как кнопка увидела мой палец"}\n'
    '{"hook": "у Андроеда винрейт 41%", "format": "quote", "picture": "Андроед", '
    '"top": "Я не проигрываю. Я даю другим шанс почувствовать себя Faker’ом"}'
)

PLAN_TASK = (
    "Сделай мем про этот чат. Выбери один формат:\n"
    "- demotivator — демотиватор: картинка в чёрной рамке, top — короткий заголовок (2–4 слова), "
    "bottom — ироничное пояснение одной фразой;\n"
    "- macro — классическая подпись: top над картинкой, bottom — панчлайн под ней;\n"
    "- quote — «цитаты великих людей»: top — смешная «мудрая» цитата в духе того, что этот человек пишет "
    "(сочинённая, узнаваемая по манере, не дословная), bottom пустой; picture — этот человек;\n"
    "- versus — «ожидание / реальность»: picture и top — ожидание, picture2 и bottom — реальность.\n"
    "picture и picture2 — ник участника из списка <people> (будет его аватарка) или имя чемпиона LoL "
    "по-русски (будет его арт). Выбирай то, что делает шутку понятнее.\n"
    "Шутка — про ОДНУ конкретную зацепку из <chat>, <memory> или <people>: что человек писал, его линии, "
    "статистика, потливость, недавний сбор. Одна зацепка — одна шутка: не склеивай две истории в одну картинку; "
    "нижняя строка — неожиданный поворот той же мысли, а не новая тема. Не выдумывай события. Не трогай внешность, семью, "
    "происхождение. Людей не из <people> не изображай. Подписи по-русски, коротко, без кавычек и эмодзи.\n"
    "Сначала в hook запиши одной фразой единственную зацепку, про которую мем (например: «Гера хвастается 12/1 "
    "на Ясуо в кастомке»). top и bottom — только про неё; в другую историю из чата не уходи.\n"
    "Ответ строго JSON: {\"hook\": \"...\", \"format\": \"...\", \"picture\": \"...\", \"picture2\": \"...\", "
    "\"top\": \"...\", \"bottom\": \"...\"}"
)


@dataclass(frozen=True)
class Plan:
    format: str
    picture: str
    top: str
    bottom: str = ""
    picture2: str = ""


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


def parse_plan(raw) -> Plan | None:
    """JSON модели → план мема. Сломанный или пустой план — None (попробуем другую модель)."""
    if isinstance(raw, str):
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None
        try:
            raw = json.loads(match.group(0))
        except ValueError:
            return None
    if not isinstance(raw, dict) or raw.get("format") not in FORMATS:
        return None
    top_limit = MAX_BOTTOM if raw["format"] == "quote" else MAX_TOP
    plan = Plan(raw["format"], _clean(raw.get("picture"), 60), _clean(raw.get("top"), top_limit),
                _clean(raw.get("bottom"), MAX_BOTTOM), _clean(raw.get("picture2"), 60))
    if not plan.picture or not plan.top:
        return None
    if plan.format == "versus" and not (plan.picture2 and plan.bottom):
        return None
    if plan.format in ("demotivator", "macro") and not plan.bottom:
        return None
    if any(_junk(text) for text in (plan.top, plan.bottom)):
        return None
    if any(text and _example_copy(text) for text in (plan.top, plan.bottom)):
        return None  # переписал пример из промпта вместо своей шутки
    return plan


# Слабые модели иногда пишут мусор: странные буквы («хостЋ»), маски «█», обращения к заказчику и вопросы.
_ODD_CHARS = re.compile(r"[^\w\s.,!?…:;—–\-«»\"'’()%/+№#&=~*]|[ЂЃЉЊЋЌЎЏђѓљњћќўџ]")
_META = re.compile(r"что изобразить|спасибо за|оперативн|твои просьбы|как (?:ии|бот|модель)|не могу (?:сделать|нарисовать)|"
                   r"я начала с|вот (?:мем|ваш мем)|держи мем", re.IGNORECASE)


_EXAMPLE_WORDS = [set(re.findall(r"\w{4,}", line.casefold()))
                  for line in re.findall(r'"(?:top|bottom)": "([^"]+)"', SYSTEM)]


def _example_copy(text: str) -> bool:
    """Подпись почти целиком из слов одного примера («Элитный киберспорт», «Разнёс друзей… LP не дают»)."""
    words = set(re.findall(r"\w{4,}", text.casefold()))
    return any(len(words & example) >= max(2, len(example) * 2 // 3) for example in _EXAMPLE_WORDS)


def _junk(text: str) -> bool:
    return bool(text) and (bool(_ODD_CHARS.search(text)) or bool(_META.search(text)) or text.count("?") > 1)


# --- отрисовка ----------------------------------------------------------------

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
    """Картинка, обрезанная по центру до нужных пропорций. Нет картинки — серый прямоугольник."""
    if data:
        try:
            image = Image.open(io.BytesIO(data)).convert("RGB")
            return ImageOps.fit(image, size, Image.LANCZOS, centering=(0.5, 0.35))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    return Image.new("RGB", size, (60, 63, 68))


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


def _centered(draw, lines, font, y: int, width: int, fill, *, stroke=0, left: int = 0) -> int:
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font, stroke_width=stroke)
        draw.text((left + (width - (box[2] - box[0])) // 2, y), line, font=font, fill=fill,
                  stroke_width=stroke, stroke_fill="black")
        y += (box[3] - box[1]) + max(6, font.size // 5) if hasattr(font, "size") else 24
    return y


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def demotivator(picture: bytes | None, title: str, subtitle: str) -> bytes:
    width, pad, frame = 900, 70, 6
    inner = (width - 2 * pad, 520)
    canvas = Image.new("RGB", (width, 1200), "black")
    draw = ImageDraw.Draw(canvas)
    x0, y0 = pad, 50
    draw.rectangle((x0 - frame - 4, y0 - frame - 4, x0 + inner[0] + frame + 3, y0 + inner[1] + frame + 3),
                   outline="white", width=frame // 2)
    canvas.paste(_picture(picture, inner), (x0, y0))
    title_font, title_lines = _fit_text(draw, title.upper(), "serif", width - 80, 64, 2)
    y = _centered(draw, title_lines, title_font, y0 + inner[1] + 40, width, "white")
    sub_font, sub_lines = _fit_text(draw, subtitle, "sans", width - 120, 32, 3)
    y = _centered(draw, sub_lines, sub_font, y + 10, width, (225, 225, 225))
    return _png(canvas.crop((0, 0, width, min(1200, y + 45))))


def macro(picture: bytes | None, top: str, bottom: str) -> bytes:
    size = (900, 640)
    canvas = _picture(picture, size)
    draw = ImageDraw.Draw(canvas)
    font, lines = _fit_text(draw, top.upper(), "bold", size[0] - 50, 64, 2)
    _centered(draw, lines, font, 18, size[0], "white", stroke=4)
    font, lines = _fit_text(draw, bottom.upper(), "bold", size[0] - 50, 64, 3)
    height = sum(draw.textbbox((0, 0), line, font=font, stroke_width=4)[3] + 10 for line in lines)
    _centered(draw, lines, font, size[1] - height - 22, size[0], "white", stroke=4)
    return _png(canvas)


def quote(picture: bytes | None, text: str, author: str) -> bytes:
    width, height, side = 1000, 520, 360
    canvas = Image.new("RGB", (width, height), (18, 18, 20))
    portrait = ImageOps.grayscale(_picture(picture, (side, side))).convert("RGB")
    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
    canvas.paste(portrait, (40, (height - side) // 2), mask)
    draw = ImageDraw.Draw(canvas)
    left, area = side + 80, width - side - 120
    draw.text((left, 36), "ЦИТАТЫ ВЕЛИКИХ ЛЮДЕЙ", font=_font("bold", 26), fill=(150, 150, 155))
    font, lines = _fit_text(draw, f"«{text}»", "serif_italic", area, 46, 6)
    y = 100
    for line in lines:
        draw.text((left, y), line, font=font, fill="white")
        y += draw.textbbox((0, 0), line, font=font)[3] + 10
    draw.text((left, min(height - 70, y + 24)), f"— {author}", font=_font("serif", 32), fill=(200, 200, 205))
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
        font, lines = _fit_text(draw, caption, "sans", panel[0] - 10, 30, 4)
        bottom = max(bottom, _centered(draw, lines, font, header + panel[1] + 14, panel[0], "black", left=left))
    return _png(canvas.crop((0, 0, width, bottom + 24)))


def render(plan: Plan, first: bytes | None, second: bytes | None = None, *, author: str = "") -> bytes:
    if plan.format == "demotivator":
        return demotivator(first, plan.top, plan.bottom)
    if plan.format == "macro":
        return macro(first, plan.top, plan.bottom)
    if plan.format == "quote":
        return quote(first, plan.top, author or plan.picture)
    return versus(first, second, plan.top, plan.bottom)


def wrap_plain(text: str, width: int = 60) -> str:
    """Подпись к мему текстом, если картинку нарисовать не вышло."""
    return "\n".join(textwrap.wrap(text, width))
