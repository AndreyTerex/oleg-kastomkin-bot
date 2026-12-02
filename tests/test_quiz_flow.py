import json
import random
import unittest
from dataclasses import dataclass, replace
from fractions import Fraction
from unittest.mock import patch

import quiz_flow
import quiz_refill


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    text: str


DOC = Article("https://factorio.com/blog/post/fff-375", "Friday Facts #375 - Quality",
              "The recycler returns 25% of the original ingredients. "
              "The overall machine productivity bonus cap is +300%.")
A = dict(bonus_a=100, bonus_b=200, ship_a=25, ship_b=50, target="A", scale=4)
B = dict(bonus_a=300, bonus_b=50, ship_a=75, ship_b=25, target="B", scale=7)
READ_A = dict(initial_a=220, initial_b=0, recipe_input=1, recipe_output=1, new_input=0,
              bonus_a=100, bonus_b=200, ship_a=25, ship_b=50, return_pct=25,
              a_returns_to="B", b_returns_to="A", target="A", all_leftovers_recycled=True,
              unlimited_passes=True, use_averages=True)
READ_B = {**READ_A, "initial_a": 952, "bonus_a": 300, "bonus_b": 50,
          "ship_a": 75, "ship_b": 25, "target": "B"}


class Model:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __call__(self, instructions, payload):
        self.calls.append((instructions, json.loads(payload)))
        return json.dumps(self.response)


def simulate(raw, params):
    """Run actual individual line passes, bounding the error by testing near the exact integer."""
    stocks = [Fraction(raw), Fraction(0)]
    shipped = [Fraction(0), Fraction(0)]
    for turn in range(160):
        i = turn % 2
        line = "ab"[i]
        made = stocks[i] * (1 + Fraction(params["bonus_" + line], 100))
        sent = made * Fraction(params["ship_" + line], 100)
        shipped[i] += sent
        stocks[i] = 0
        stocks[1 - i] += (made - sent) / 4
    return shipped["AB".index(params["target"])]


class RecyclingQuiz(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixed_choices = {"bonuses": [50, 100, 150, 200, 250, 300],
                         "shipment_percentages": [25, 50, 75], "target": ["A", "B"],
                         "scales": [4, 7, 11]}
        self.enterContext(patch.object(quiz_flow, "_author_choices", return_value=fixed_choices, create=True))

    async def test_unambiguous_russian_line_names_are_normalized(self):
        for token, line in (("А", "A"), ("а", "A"), ("a", "A"), ("Б", "B"), ("б", "B"),
                            ("В", "B"), ("в", "B"), ("b", "B")):
            proposal = await quiz_flow.make_draft(DOC, Model({**A, "target": token}))
            self.assertIsNotNone(proposal)
            self.assertEqual(proposal["parameters"]["target"], line)
        self.assertIsNone(await quiz_flow.make_draft(DOC, Model({**A, "target": "А/Б"})))
        self.assertIsNone(await quiz_flow.make_draft(DOC, Model({**A, "scale": 8})))

    async def test_only_exact_single_letter_line_names_are_accepted_in_review(self):
        draft = await quiz_refill.make_draft("games", DOC, (), Model(A))
        for a, b in (("a", "b"), ("а", "в"), ("А", "б")):
            read = {**READ_A, "a_returns_to": b, "b_returns_to": a, "target": a}
            card = await quiz_refill.review_draft("games", DOC, draft, (), Model(read))
            self.assertIsNotNone(card)
            self.assertEqual(card.answer, "128")
        for target in (" а", "A ", "A/B", "AA", "α", "линия а"):
            self.assertIsNone(await quiz_refill.review_draft("games", DOC, draft, (), Model({**READ_A, "target": target})))

    def test_requires_both_explicit_rules_in_a_wube_article(self):
        self.assertTrue(quiz_flow.supports("games", DOC))
        future = replace(DOC, url="https://factorio.com/blog/post/fff-900")
        self.assertTrue(quiz_flow.supports("games", future))
        self.assertFalse(quiz_flow.supports("science", DOC))
        for doc in (None, replace(DOC, url="https://factorio.com.example/blog/post/fff-375"),
                    replace(DOC, url="https://factorio.com/news/fff-375"),
                    replace(DOC, text=DOC.text.replace("25%", "20%")),
                    replace(DOC, text=DOC.text.replace("+300%", "+400%")),
                    replace(DOC, text=DOC.text.replace("ingredients", "machines")),
                    replace(DOC, text=DOC.text.replace("cap", "target")),
                    replace(DOC, text=DOC.text.replace("returns", "no longer returns")),
                    replace(DOC, text=DOC.text.replace("The recycler", "Previously the recycler")),
                    replace(DOC, text=DOC.text + " The recycler no longer returns any original ingredients."),
                    replace(DOC, text=DOC.text + " The machine productivity cap was removed."),
                    replace(DOC, text=DOC.text + " The recycler now returns 20% of the original ingredients.")):
            with self.subTest(doc=doc):
                self.assertFalse(quiz_flow.supports("games", doc))

    async def test_two_different_questions_are_complete_blind_and_exact(self):
        for params, raw, expected, first, ratio, solved in ((A, 220, 128, "110", "9/64", READ_A),
                                                            (B, 952, 96, "357/4", "9/128", READ_B)):
            with self.subTest(target=params["target"]):
                creator, solver = Model(params), Model(solved)
                draft = await quiz_refill.make_draft("games", DOC, (), creator)
                self.assertEqual(len(creator.calls), 1)
                card = await quiz_refill.review_draft("games", DOC, draft, (), solver)
                self.assertEqual(len(solver.calls), 1)
                instructions, visible = solver.calls[0]
                self.assertEqual(visible, {"question": card.text})
                self.assertNotRegex(instructions + card.text + card.hint, rf"(?<!\d){expected}(?!\d)")
                self.assertNotIn(ratio, instructions + card.text + card.hint)
                self.assertLessEqual(len(card.text), 550)
                for phrase in (f"{raw} ед.", f"{params['bonus_a']}%", f"{params['bonus_b']}%",
                               f"{params['ship_a']}%", f"{params['ship_b']}%", "1 деталь",
                               "1 ед.", "25%", "другую линию", "без округления", "Нового сырья нет",
                               "на B пусто", "за все проходы", f"линия {params['target']}"):
                    self.assertIn(phrase, card.text)
                self.assertEqual(card.source, (DOC.title, DOC.url))
                self.assertEqual(card.answer, str(expected))
                self.assertTrue(card.accepts(f"{expected} деталей"))
                self.assertTrue(card.accepts(f"{expected} шт."))
                self.assertFalse(card.accepts(str(expected + 1)))
                self.assertFalse(card.accepts(f"{expected}%"))
                self.assertIn(ratio, card.explanation)
                self.assertIn(first, card.explanation)
                self.assertIn(str(expected), card.explanation)
                self.assertLessEqual(len(card.explanation), 650)
                approximation = simulate(raw, params)
                self.assertGreater(Fraction(expected) - approximation, 0)
                self.assertLess(Fraction(expected) - approximation, Fraction(1, 10**30))

    async def test_model_disagreement_cannot_publish(self):
        draft = await quiz_refill.make_draft("games", DOC, (), Model(A))
        for change in (dict(initial_a=0, initial_b=220), dict(initial_b=False), dict(new_input=1),
                       dict(bonus_a=200, bonus_b=100), dict(ship_a=75), dict(ship_b=25),
                       dict(recipe_input=True), dict(recipe_output=2), dict(return_pct=75),
                       dict(a_returns_to="A"), dict(b_returns_to="B"), dict(target="B"),
                       dict(all_leftovers_recycled=False), dict(unlimited_passes=False),
                       dict(unlimited_passes=3), dict(unlimited_passes=1), dict(use_averages=False),
                       dict(use_averages="true"), dict(other_answer=128)):
            verdict = {**READ_A, **change}
            with self.subTest(verdict=verdict):
                with self.assertLogs("scrimbot.quiz", level="INFO"):
                    self.assertIsNone(await quiz_refill.review_draft("games", DOC, draft, (), Model(verdict)))

    async def test_balance_rejects_an_incorrect_author_total_with_an_exact_readback(self):
        draft = await quiz_refill.make_draft("games", DOC, (), Model(A))
        card, stock = quiz_flow._solve(DOC, A)
        with patch.object(quiz_flow, "_solve", return_value=(replace(card, answer="129"), stock)):
            self.assertIsNone(await quiz_refill.review_draft("games", DOC, draft, (), Model(READ_A)))

    async def test_wrong_parameters_rejected_before_review(self):
        for change in (dict(bonus_a=400), dict(bonus_b=A["bonus_a"]), dict(ship_a=0),
                       dict(ship_b=100), dict(target=["A"]), dict(scale=True), dict(scale=50),
                       dict(solution=128)):
            with self.subTest(change=change):
                self.assertIsNone(await quiz_flow.make_draft(DOC, Model({**A, **change})))

    async def test_expired_evidence_and_unbound_drafts_do_not_spend_a_review_call(self):
        draft = await quiz_flow.make_draft(DOC, Model(A))
        solver = Model(READ_A)
        for doc, saved in ((None, draft), (replace(DOC, text="Rule removed"), draft),
                           (replace(DOC, text=DOC.text + " An update."), draft),
                           (replace(DOC, url="https://factorio.com/blog/post/fff-900"), draft),
                           (DOC, {**draft, "kind": "other"}), (DOC, {**draft, "parameters": {}})):
            with self.subTest(doc=doc, saved=saved):
                self.assertIsNone(await quiz_flow.review_draft(doc, saved, solver))
        self.assertFalse(solver.calls)

    async def test_public_refill_dispatch_and_bank_duplicates(self):
        creator = Model(A)
        solver = Model(READ_A)
        draft = await quiz_refill.make_draft("games", DOC, (), creator)
        card = await quiz_refill.review_draft("games", DOC, draft, (), solver)
        self.assertEqual(len(creator.calls), 1)
        self.assertEqual(len(solver.calls), 1)
        self.assertEqual(card.answer, "128")

        used_source = replace(card, answer="Другой ответ", aliases=())
        unused = Model({})
        self.assertIsNone(await quiz_refill.make_draft("games", DOC, (used_source,), unused))
        self.assertIsNone(await quiz_refill.review_draft("games", DOC, draft, (used_source,), unused))
        self.assertEqual(unused.calls, [])

        used_answer = replace(card, text="Другой вопрос", explanation="Другое решение",
                              source=("Другой источник", "https://example.org/article"), aliases=())
        self.assertIsNone(await quiz_refill.review_draft("games", DOC, draft, (used_answer,), solver))


class VariantSelection(unittest.IsolatedAsyncioTestCase):
    async def test_consistent_author_can_create_different_variants(self):
        async def first_choices(instructions, payload):
            choices = json.loads(payload)
            a, b = choices["bonuses"][:2]
            x, y = choices["shipment_percentages"][:2]
            return json.dumps(dict(bonus_a=a, bonus_b=b, ship_a=x, ship_b=y,
                                   target=choices["target"][0], scale=choices["scales"][0]))

        with patch.object(random, "sample", side_effect=random.Random(235).sample):
            first = await quiz_flow.make_draft(DOC, first_choices)
            second = await quiz_flow.make_draft(DOC, first_choices)
        self.assertNotEqual(first["parameters"], second["parameters"])
