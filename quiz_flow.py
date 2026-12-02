"""Параметрическая задача о двух линиях по правилу утилизатора Factorio."""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import operator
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
_SOLVER = """Независимо реши игровую задачу по условию. На каждой линии отдельно определи,
сколько готовых деталей отгружают на склад, сколько поступает в утилизатор и сколько именно сырья
получит противоположная линия. Проследи проходы по порядку и самостоятельно выбери множители
на каждом шаге. В общей отгрузке учти все будущие проходы только запрошенной линии до
исчерпания исходного сырья. Запиши свои вычисления как JSON с тремя полями:
first_shipment — сколько деталей отгрузила запрошенная линия при первом её проходе,
return_fraction — какая доля сырья линии A вернулась на неё после одного полного круга,
total — полное арифметическое выражение для суммарной отгрузки запрошенной линии.
Значения — строки, содержащие только числа, пробелы, операции + - * / и круглые скобки.
Для точных десятичных дробей используй точку.
Оставляй произведения и дроби невычисленными, особенно в total. Так сохраняется точность.
Вместо переменных подставляй свои числовые выражения. Если данных недостаточно, верни {}."""
_HINT = "Проследите, какая доля сырья вернётся на первую линию после прохода через обе."
log = logging.getLogger("scrimbot.quiz")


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
        params["target"] = {"А": "A", "Б": "B", "В": "B"}.get(target, target)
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
    return card, first, ratio


_OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def _number(expression, *, require_operation=False) -> Fraction:
    if (not isinstance(expression, str) or not 1 <= len(expression) <= 200
            or expression.count("(") > 16 or not re.fullmatch(r"[0-9. ()+*/-]+", expression)):
        raise ValueError("Invalid arithmetic expression")
    expression = expression.strip()
    root = ast.parse(expression, mode="eval").body
    if require_operation and not isinstance(root, ast.BinOp):
        raise ValueError("Expected a calculation")

    def value(node, depth):
        if depth > 16:
            raise ValueError("Expression too deep")
        if isinstance(node, ast.Constant):
            # AST offsets refer to this single ASCII line. Read decimal digits before binary rounding.
            literal = expression[node.col_offset:node.end_col_offset]
            if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", literal):
                raise ValueError("Invalid numeric literal")
            result = Fraction(literal)
        elif isinstance(node, ast.BinOp) and type(node.op) in _OPERATIONS:
            result = _OPERATIONS[type(node.op)](value(node.left, depth + 1), value(node.right, depth + 1))
        else:
            raise ValueError("Invalid arithmetic operation")
        if max(result.numerator.bit_length(), result.denominator.bit_length()) > 64:
            raise ValueError("Intermediate value too large")
        return result

    return value(root, 0)


async def review_draft(document, draft, complete) -> quiz.Question | None:
    if not supports("games", document):
        return _reject("unconfirmed_recycling_rules")
    if (not isinstance(draft, dict) or draft.get("kind") != KIND
            or not _valid(draft.get("parameters"))):
        return _reject("invalid_saved_flow")
    if draft.get("source_url") != document.url or draft.get("source_sha256") != _digest(document):
        return _reject("flow_source_changed")
    card, first, ratio = _solve(document, draft["parameters"])
    result = await _ask("flow_review", _SOLVER, {"question": card.text}, complete)
    if result.keys() != {"first_shipment", "return_fraction", "total"}:
        return _reject("missing_independent_calculation")
    try:
        first_answer = _number(result["first_shipment"])
        ratio_answer = _number(result["return_fraction"])
        total_answer = _number(result["total"], require_operation=True)
    except (ValueError, SyntaxError, ZeroDivisionError):
        return _reject("invalid_independent_expression")
    if (first_answer, ratio_answer) != (first, ratio):
        return _reject("independent_first_or_return_disagrees")
    if total_answer != int(card.answer):
        return _reject("independent_total_disagrees")
    return card
