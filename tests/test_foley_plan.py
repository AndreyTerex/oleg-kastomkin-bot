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
