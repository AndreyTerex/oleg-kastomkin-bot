"""Параметрическая задача о двух линиях по правилу утилизатора Factorio."""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
from fractions import Fraction

import quiz


KIND = "factorio_recycling_flow"
_URL = re.compile(r"https://factorio\.com/blog/post/fff-[0-9]+")
_RETURN = re.compile(
    r"(?:more specifically, )?(?:for each crafted item, )?the recycler "
    r"(?:gives (?:you )?25\s*% of the original ingredients back|"
    r"returns 25\s*% of the original (?:recipe )?ingredients)\.?"
)
_CAP = re.compile(
    r"(?:this is (?:also )?why we created an overall machine limit on productivity to be|"
    r"the (?:overall )?machine productivity (?:bonus )?(?:cap|limit) is|"
    r"machine productivity is capped at) \+300\s*%"
    r"(?: \(modifiable by mods if needed\), so even when [^.]+ accidentally)?\.?"
)
_BONUSES = (50, 100, 150, 200, 250, 300)
_SHARES = (25, 50, 75)
_PARAMETERS = {"bonus_a", "bonus_b", "ship_a", "ship_b", "target", "scale"}

_AUTHOR = """Придумай один числовой вариант задачи для игроков в Factorio. На фабрике две линии
с разной производительностью. Каждая отгружает часть деталей и отправляет остаток на переработку.
Выбери бонус производства каждой линии в процентах, долю отгрузки каждой линии в процентах,
линию для вопроса об общей отгрузке и масштаб исходной партии. Используй допустимые значения
из входного JSON: оба бонуса из bonuses, обе доли из shipment_percentages, scale из scales,
а target из target. Два бонуса должны различаться. Верни только JSON с шестью полями:
bonus_a, bonus_b, ship_a, ship_b, target, scale. Все значения, кроме target, — целые числа."""
_SOLVER = """По игровому условию независимо восстанови схему фабрики для расчёта баланса сырья.
Верни один плоский JSON. Извлеки из текста следующие целые числа:
initial_a, initial_b — запасы сырья на каждой линии в начале;
new_input — дополнительное сырьё извне после начала;
recipe_input, recipe_output — расход сырья и выпуск деталей по базовому рецепту;
bonus_a, bonus_b — на сколько процентов вырос выпуск относительно базового при том же расходе;
ship_a, ship_b — какой процент готовых деталей каждая линия отгружает на склад;
return_pct — процент сырья по рецепту детали, возвращаемый при её утилизации.
Три поля содержат название линии латиницей: a_returns_to, b_returns_to — куда направляется сырьё
после утилизации остатков с соответствующей линии; target — чью отгрузку спрашивает игрок.
Ещё три поля — логические значения JSON: all_leftovers_recycled — идут ли все неотгруженные детали
в утилизатор, unlimited_passes — учитываются ли все проходы без ограничения их числа,
use_averages — считаем ли непрерывный поток по средним значениям без округления.
Если условие допускает разные схемы или величина не определена, верни {}."""
_HINT = "Проследите, какая доля сырья вернётся на первую линию после прохода через обе."
log = logging.getLogger("scrimbot.quiz")
_LINE_NAMES = {**dict.fromkeys("AaАа", "A"), **dict.fromkeys("BbБбВв", "B")}


def _reject(reason):
    log.info("Редактор викторины kind=%s reason=%s", KIND, reason)
    return None


def supports(topic, document) -> bool:
    from quiz_refill import _source_ok

    url = getattr(document, "url", None)
    if (topic != "games" or not isinstance(url, str) or not _URL.fullmatch(url)
            or not isinstance(getattr(document, "text", None), str)
            or not isinstance(getattr(document, "title", None), str) or not _source_ok(document)):
        return False
    has_return = has_cap = False
    for passage in re.split(r"\n+|(?<=[.!?])\s+", document.text):
        sentence = " ".join(passage.lower().split())
        has_return |= bool(_RETURN.fullmatch(sentence))
        has_cap |= bool(_CAP.fullmatch(sentence))
        # A conflicting rate in the same source invalidates the assumed mechanic.
        rates = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%", sentence)
        withdrawn = re.search(r"\b(?:no longer|removed|abolished|unlimited|does not|never|"
                              r"no (?:more )?(?:ingredients|cap|limit))\b", sentence)
        if ("recycler" in sentence and "ingredient" in sentence and (withdrawn or any(r != "25" for r in rates))
                or "productivity" in sentence and re.search(r"\b(cap|limit|capped)\b", sentence)
                and (withdrawn or any(r != "300" for r in rates))):
            return False
    return has_return and has_cap


async def _ask(stage, instructions, payload, complete):
    from quiz_refill import _read_object

    try:
        raw = await complete(instructions, json.dumps(payload, ensure_ascii=False))
    except Exception:
        _reject(stage + "_model_request_failed")
        raise  # The refill worker owns quota accounting and retries.
    return _read_object(raw, stage)


def _valid(parameters):
    if not isinstance(parameters, dict) or parameters.keys() != _PARAMETERS:
        return False
    if not all(type(parameters[k]) is int for k in _PARAMETERS - {"target"}):
        return False
    return (parameters["bonus_a"] in _BONUSES and parameters["bonus_b"] in _BONUSES
            and parameters["bonus_a"] != parameters["bonus_b"]
            and parameters["ship_a"] in _SHARES and parameters["ship_b"] in _SHARES
            and parameters["target"] in ("A", "B") and 2 <= parameters["scale"] <= 12)


def _digest(document):
    return hashlib.sha256(document.text.encode("utf-8")).hexdigest()


def _author_choices():
    return {"bonuses": random.sample(_BONUSES, 4), "shipment_percentages": random.sample(_SHARES, 2),
            "target": random.sample(("A", "B"), 2), "scales": random.sample(range(2, 13), 4)}


async def make_draft(document, complete) -> dict | None:
    if not supports("games", document):
        return _reject("unconfirmed_recycling_rules")
    choices = _author_choices()
    params = await _ask("flow_draft", _AUTHOR, choices, complete)
    target = params.get("target")
    if isinstance(target, str):
        params["target"] = _LINE_NAMES.get(target, target)
    if not _valid(params):
        return _reject("invalid_flow_parameters")
    if (params["bonus_a"] not in choices["bonuses"] or params["bonus_b"] not in choices["bonuses"]
            or params["ship_a"] not in choices["shipment_percentages"]
            or params["ship_b"] not in choices["shipment_percentages"] or params["scale"] not in choices["scales"]):
        return _reject("parameters_outside_offered_choices")
    return {"kind": KIND, "source_url": document.url, "source_sha256": _digest(document),
            "parameters": params}


def _solve(document, params):
    a, b = params["bonus_a"], params["bonus_b"]
    x, y = params["ship_a"], params["ship_b"]
    target = params["target"]
    output_a, output_b = 1 + Fraction(a, 100), 1 + Fraction(b, 100)
    ship_a, ship_b = Fraction(x, 100), Fraction(y, 100)
    to_b = output_a * (1 - ship_a) / 4
    to_a = output_b * (1 - ship_b) / 4
    ratio = to_b * to_a
    if target == "A":
        first_per_unit = output_a * ship_a
        terms = f"{output_a} × {ship_a}"
    else:
        first_per_unit = to_b * output_b * ship_b
        terms = f"{to_b} × {output_b} × {ship_b}"
    total_per_unit = first_per_unit / (1 - ratio)
    # Multiples of this denominator yield an integer total. Keep it out of the public inputs.
    scale = params["scale"] + 19 // total_per_unit.numerator
    while total_per_unit.numerator * scale in (a, b, x, y, 25):
        scale += 1
    stock = total_per_unit.denominator * scale
    answer = total_per_unit.numerator * scale
    first = stock * first_per_unit
    text = (f"На условной фабрике Factorio на 1 деталь по рецепту нужна 1 ед. сырья. При том же расходе "
            f"линия A выпускает на {a}% больше деталей, B — на {b}%. Линия A отгружает {x}% своих деталей, "
            f"B — {y}%. Остальные утилизируют. С каждой детали возвращается в среднем 25% сырья по рецепту. "
            f"Весь возврат идёт только на другую линию. В начале на A есть {stock} ед. сырья, на B пусто. "
            f"Нового сырья нет. Считайте по средним значениям без округления. "
            f"Сколько деталей отгрузит линия {target} за все проходы?")
    explanation = (f"Из единицы сырья A передаёт на B {output_a} × {1 - ship_a} × 1/4 = {to_b} ед. "
                   f"Линия B возвращает на A {output_b} × {1 - ship_b} × 1/4 = {to_a} ед. "
                   f"на единицу своего сырья. За круг на A возвращается доля {to_b} × {to_a} = {ratio}. "
                   f"Первая отгрузка линии {target} равна {stock} × {terms} = {first}. "
                   f"Каждая следующая составляет {ratio} от предыдущей. Сумма за все круги равна "
                   f"{first} / (1 − {ratio}) = {answer}.")
    word = "деталей"
    if answer % 100 not in (11, 12, 13, 14):
        if answer % 10 == 1:
            word = "деталь"
        elif answer % 10 in (2, 3, 4):
            word = "детали"
    card = quiz.Question("games", text, str(answer), _HINT, explanation, (document.title, document.url),
                         (f"{answer} {word}", f"{answer} шт."))
    return card, stock


def _balance_total(scheme):
    """Solve for the two lifetime production totals using material conservation on each line."""
    recipe = Fraction(scheme["recipe_input"], scheme["recipe_output"])
    cost_a = recipe / (1 + Fraction(scheme["bonus_a"], 100))
    cost_b = recipe / (1 + Fraction(scheme["bonus_b"], 100))
    shipped_a, shipped_b = Fraction(scheme["ship_a"], 100), Fraction(scheme["ship_b"], 100)
    recycled = recipe * Fraction(scheme["return_pct"], 100)
    back_a = (1 - shipped_a) * recycled
    back_b = (1 - shipped_b) * recycled
    # cost_a * made_a - back_b * made_b = initial_a, and conversely on B.
    determinant = cost_a * cost_b - back_a * back_b
    initial_a, initial_b = scheme["initial_a"], scheme["initial_b"]
    if scheme["target"] == "A":
        return shipped_a * (initial_a * cost_b + initial_b * back_b) / determinant
    return shipped_b * (initial_b * cost_a + initial_a * back_a) / determinant


async def review_draft(document, draft, complete) -> quiz.Question | None:
    if not supports("games", document):
        return _reject("unconfirmed_recycling_rules")
    if (not isinstance(draft, dict) or draft.get("kind") != KIND
            or not _valid(draft.get("parameters"))):
        return _reject("invalid_saved_flow")
    if draft.get("source_url") != document.url or draft.get("source_sha256") != _digest(document):
        return _reject("flow_source_changed")
    params = draft["parameters"]
    card, stock = _solve(document, params)
    scheme = await _ask("flow_review", _SOLVER, {"question": card.text}, complete)
    expected = {key: params[key] for key in ("bonus_a", "bonus_b", "ship_a", "ship_b", "target")}
    expected.update(initial_a=stock, initial_b=0, new_input=0, recipe_input=1, recipe_output=1,
                    return_pct=25, a_returns_to="B", b_returns_to="A", all_leftovers_recycled=True,
                    unlimited_passes=True, use_averages=True)
    if scheme.keys() != expected.keys():
        return _reject("incomplete_independent_scheme")
    for key, wanted in expected.items():
        value = scheme[key]
        if type(value) is str and type(wanted) is str:
            scheme[key] = value = _LINE_NAMES.get(value, value)
        if type(value) is not type(wanted) or value != wanted:
            return _reject("independent_scheme_disagrees_" + key)
    if _balance_total(scheme) != int(card.answer):
        return _reject("independent_total_disagrees")
    return card
