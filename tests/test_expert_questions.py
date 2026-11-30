from collections import Counter
from fractions import Fraction
from functools import cache, cmp_to_key
from itertools import combinations, permutations, product

import pytest

import quiz


CARDS = {q.history_key: q for topic in quiz.EXPERT_QUESTIONS.values() for q in topic}


@pytest.mark.parametrize("question", CARDS.values(), ids=CARDS)
def test_each_card_has_a_local_ruling_and_responses_to_specific_errors(question):
    assert question.text and question.hint and question.explanation
    assert len(question.traps) >= 2 and question.aliases
    for valid in (question.answer, *question.aliases):
        assert question.accepts(valid.upper() + "!")
        assert question.wrong_reaction(valid) is None
    for errors, line in question.traps:
        assert errors and line
        for mistake in errors:
            assert not question.accepts(mistake)
            assert question.wrong_reaction(mistake.upper() + "!") == line
    for stray in ("", "не знаю", question.answer + " или другое", "не " + question.answer):
        assert not question.accepts(stray)
        assert question.wrong_reaction(stray) is None


def test_conversational_interjection_is_not_the_latin_answer():
    assert not CARDS["culture:signs"].accepts("а?")
    assert CARDS["culture:signs"].accepts("В первой, потому что только так верны две надписи.")
    assert not CARDS["culture:signs"].accepts("Не в первой, потому что я так решил.")


def test_mixed_rotates_through_every_card_then_reuses_oldest_in_each_topic():
    assert set(quiz.EXPERT_QUESTIONS) == set(quiz.TOPICS)
    counts = {topic: len(cards) for topic, cards in quiz.EXPERT_QUESTIONS.items()}
    assert min(counts.values()) >= 6
    assert sum(counts.values()) == len(CARDS)
    history = []
    for _ in range(min(counts.values())):
        topics = []
        for _ in quiz.TOPICS:
            q = quiz.expert_question(history)
            assert q.history_key not in history
            history.append(q.history_key)
            topics.append(q.topic)
        assert set(topics) == set(quiz.TOPICS)
    for topic in quiz.TOPICS:
        filtered = [key for key in history if key.startswith(topic + ":")]
        while len(filtered) < counts[topic]:
            new = quiz.expert_question(filtered, topic=topic)
            assert new.history_key not in filtered
            filtered.append(new.history_key)
        assert quiz.expert_question(["science:углекислыйгаз", *filtered], topic=topic).history_key == filtered[0]


@pytest.mark.parametrize(("key", "valid", "invalid"), (
    ("science:screening", ("0,6", "18/30", "60.00 %"), ("60", "6%", "0.06", "−60%", "3/0", "0,6 или 0,7")),
    ("games:deck", ("40 / 200", "0.20", "20,0 процентов"), ("12", "1.5", "0,2%", "20%%")),
    ("games:minimax", ("¼", "25,00%", ".25"), ("14", "0.025", "четыре", "75/100")),
    ("lol:trade", ("−30", "-30.0", "−30,00", "Минус тридцать!"), ("+30", "30", "−3", "минус 300")),
    ("geography:brine", ("12 кг/м³",), ("1²", "1,2", "-12", "12%")),
    ("games:nim", ("3 − 2", "Взять две из трёх"), ("32", "2-3", "3 минус 1 или 2")),
    ("culture:alphabet", ("B D A C", "b < d < a < c"), ("badc", "BDACC")),
    ("science:causality", ("от X к Y", "X->Y"), ("Y->X", "XY", "X=Y")),
    ("geography:date", ("Пт, 10:25",), ("суббота, 10:25", "пятница, 1:025", "10:25")),
))
def test_paraphrases_preserve_units_signs_and_order(key, valid, invalid):
    card = CARDS[key]
    assert all(card.accepts(attempt) for attempt in valid)
    assert not any(card.accepts(attempt) for attempt in invalid)


def test_probabilities_and_geographic_quantities_from_source_conditions():
    marked_smurf = Fraction(800, 4) * Fraction(9, 10)
    marked_regular = (800 - Fraction(800, 4)) * Fraction(1, 5)
    hands = [hand for hand in combinations(("fire1", "fire2", "water1", "water2"), 2)
             if any(card.startswith("fire") for card in hand)]
    deck = Fraction(sum(all(card.startswith("fire") for card in hand) for hand in hands), len(hands))
    stream_one = 40 * 20 * Fraction(1, 2)
    stream_two = 60 * 10 * Fraction(1, 4)
    expected = {
        "science:screening": marked_smurf / (marked_smurf + marked_regular),
        "games:deck": deck,
        "games:reroll": sum(max(face, Fraction(7, 2) - 1) for face in range(1, 7)) / 6,
        "geography:runoff": stream_one / (stream_one + stream_two),
        "geography:brine": Fraction(300 * 4 + 100 * 24, 400 * Fraction(3, 4)),
        "geography:dateline": Fraction((180 - 170 + 180 - 160) * 55, 25),
        "geography:mercator": Fraction(2, Fraction(1, 2) ** 2),
    }
    for key, result in expected.items():
        assert CARDS[key].accepts(str(result))


def test_logic_puzzles_have_a_unique_solution_under_the_given_rules():
    winners = []
    for box in "ABCD":
        signs = {"A": box == "C", "B": box != "D", "C": box in "BD", "D": box in "AC"}
        if sum(signs.values()) == 2 and not signs[box]:
            winners.append(box)
    assert winners == [CARDS["culture:signs"].answer]
    # Two toggles of the same group cancel, so all subsets of switches suffice.
    switches = [sum(1 << ((start + i) % 6) for i in range(3)) for start in range(6)]
    states = {0}
    for switch in switches:
        states |= {state ^ switch for state in states}
    pairs = [f"1 и {other}" for other in (2, 3, 4) if (1 | (1 << (other - 1))) in states]
    assert pairs == [CARDS["science:parity"].answer]
    words = ["baa", "abcd", "abca", "cab", "cad"]

    def compare(left, right, order):
        for a, b in zip(left, right):
            if a != b:
                return order.index(a) - order.index(b)
        return len(left) - len(right)

    alphabets = ["".join(order) for order in permutations("abcd")
                 if sorted(words, key=cmp_to_key(lambda a, b: compare(a, b, order))) == words]
    assert alphabets == [CARDS["culture:alphabet"].answer]
    spellings = Counter("".join(letters) for size in range(1, 6) for letters in product(("0", "01", "10"), repeat=size))
    assert CARDS["culture:prefix"].accepts(str(spellings["01010"]))
    route_times = {"Синий": 9 + 5 + 6 + 5 + 8, "Красный": 7 + 5 + 6 + 5 + 4}
    assert [name for name, duration in route_times.items() if duration <= 30] == [CARDS["lol:jungle"].answer]


def test_game_solutions_against_exhaustive_optimal_play():
    @cache
    def wins(piles):
        return any(not wins(piles[:i] + (after,) + piles[i+1:])
                   for i, before in enumerate(piles) for after in range(before))

    piles = (3, 4, 5)
    moves = [f"{before} минус {before - after}" for i, before in enumerate(piles) for after in range(before)
             if not wins(piles[:i] + (after,) + piles[i+1:])]
    assert moves == [CARDS["games:nim"].answer]

    def score(row):
        if not row:
            return 0
        return sum(row) - min(score(row[1:]), score(row[:-1]))

    assert CARDS["games:ends"].accepts(str(score((8, 15, 3, 7))))
    base = {"A": 2, "B": 1, "C": 4}
    durations = {"".join(order): sum(Fraction(base[name], 2 ** i) for i, name in enumerate(order))
                 for order in permutations(base)}
    assert [order for order, duration in durations.items() if duration == max(durations.values())] == [CARDS["lol:control"].answer]
    hp = {tick: 1800 - 140 * tick for tick in range(14)}
    assert CARDS["lol:execute"].accepts(str(min(tick for tick, value in hp.items() if 800 < value <= 1060)))
    minions = ((24, (0,)), (40, (1,)), (60, (2, 3)), (45, (3, 4)), (21, (4, 5)))
    schedules = [sum(gold for gold, _ in chosen) for size in range(1, 4) for chosen in combinations(minions, size)
                 for times in product(*(window for _, window in chosen))
                 if all(end - start >= 2 for start, end in zip(times, times[1:]))]
    assert CARDS["lol:wave"].accepts(str(max(schedules)))
