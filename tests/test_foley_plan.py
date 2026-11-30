import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from foley_plan import plan_scene


@pytest.mark.parametrize(("phrase", "anchors"), [
    ("Кот спихнул кружку со стола", {"cat", "glass"}),
    ("Я бесшумно покинул созвон", {"click", "chair", "modem", "phone"}),
    ("В машине опять отказывают тормоза", {"motor", "brakes"}),
    ("Спрятала ключи в карман", {"keys", "zipper", "fabric"}),
])
def test_offline_scores_stay_grounded_and_change_the_actual_sounds(phrase, anchors):
    recent = []
    for seed in range(8):
        score = asyncio.run(plan_scene(phrase, recent, seed=seed))
        assert anchors.intersection(score)
        assert len(set(score)) == len(score)
        assert all(set(score) != set(other) for other in recent)
        recent.append(score)
    assert len({score[0] for score in recent}) >= 3


def test_model_can_invent_scene_for_unfamiliar_phrase():
    client = NS(enabled=True, complete=AsyncMock(return_value=NS(text='["paper","motor","applause"]')))
    score = asyncio.run(plan_scene("Моя диссертация теперь летает первым классом", [], seed=3, client=client))
    assert score == ("paper", "motor", "applause")
    assert "диссертация" in client.complete.await_args.args[1]


@pytest.mark.parametrize("answer", ['["cat","glass","crash"]', '["crash","glass","cat"]',
                                    '["file:///secret","crash","keys"]', '{"sounds":[]}'])
def test_stale_or_malformed_model_score_gets_local_rewrite(answer):
    client = NS(enabled=True, complete=AsyncMock(return_value=NS(text=answer)))
    old = ("cat", "glass", "crash")
    score = asyncio.run(plan_scene("Кот смахнул кружку", [old], seed=7, client=client))
    assert set(score) != set(old)
    assert set(score).intersection({"cat", "glass"})
    assert not any("/" in cue for cue in score)


def test_timeout_falls_back_and_cancels_model(monkeypatch):
    import foley_plan

    async def stuck(*args, **kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(foley_plan, "PLAN_TIMEOUT", .01)
    score = asyncio.run(asyncio.wait_for(plan_scene("Будильник разбудил соседей", [], seed=9,
                            client=NS(enabled=True, complete=stuck)), timeout=.3))
    assert "alarm" in score


@pytest.mark.parametrize(("phrase", "comedic"), [
    ("Рассказал шутку, весь чат замолчал", {"cricket", "laugh"}),
    ("Я сплю на совещании с открытыми глазами", {"snore"}),
])
def test_offline_soundboard_picks_a_reaction_to_the_line(phrase, comedic):
    score = asyncio.run(plan_scene(phrase, [], seed=7))
    assert set(score) & comedic


@pytest.mark.parametrize(("phrase", "wrong"), [
    ("Не победил", {"tada", "applause"}),
    ("Так и не заработало", {"tada", "applause"}),
    ("Всё-таки не проиграл", {"buzzer", "sad_trombone"}),
    ("Сначала проиграл, но в итоге победил", {"buzzer", "sad_trombone"}),
    ("Сначала победил, а в финале проиграл", {"tada", "applause"}),
    ("Я не сплю", {"snore"}),
])
def test_offline_reaction_respects_negation_and_final_outcome(phrase, wrong):
    history = []
    for seed in range(7):
        score = asyncio.run(plan_scene(phrase, history, seed=seed))
        assert not wrong.intersection(score)
        history.append(score)


def test_overlapping_actions_keep_only_one_of_each_sound():
    for seed in range(5):
        score = asyncio.run(plan_scene("Прыгнул и упал", [], seed=seed))
        assert score.count("thud") == 1
        assert 3 <= len(score) == len(set(score)) <= 4


def test_self_contained_punchline_can_play_on_its_own_but_not_twice_in_a_row():
    client = NS(enabled=True, complete=AsyncMock(return_value=NS(text='```json\n["sad_trombone"]\n```')))
    text = "Три часа репетировал речь, а микрофон был выключен."
    first = asyncio.run(plan_scene(text, [], seed=1, client=client))
    assert first == ("sad_trombone",)
    second = asyncio.run(plan_scene(text, [first], seed=2, client=client))
    assert second != first
