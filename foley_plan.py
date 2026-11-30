"""Choose playable Foley cues for one line, including when the chat model is offline."""
from __future__ import annotations

import asyncio
import json
import random
import re
from itertools import combinations

from foley_audio import FOLEY_CUES
from llm import LLMUnavailable, decode_json_reply

PLAN_TIMEOUT = 3.0

# Primary objects/actions anchor the scene. Neighbouring sounds supply the setup or reveal.
# Match word beginnings so e.g. «который» never turns an unrelated line into a cat scene.
PALETTES = (
    (r"шутк|пошут|анекдот|стендап|панчлайн", "laugh", "cricket rimshot paper footsteps chair"),
    (r"замолч|тишина|неловк|молчан", "cricket", "fabric footsteps paper click gasp"),
    (r"сплю|засну|усну|храп|дрем", "snore", "phone alarm chair fabric bell"),
    (r"облаж|провал|проигр|фейл|запорол|ошибся|ошиблась", "buzzer", "click paper thud cricket gasp"),
    (r"прыж|прыг|отскоч|батут", "thud", "footsteps squeak gasp crash fabric"),
    (r"кот(?:ы|а|у|ом|е)?\b|котик|котен|котят|кошк|кошеч|мяу", "cat", "fabric thud glass footsteps squeak"),
    (r"пес\b|собак|щен|гавк", "bark", "keys footsteps fabric door thud"),
    (r"птиц|голуб|вороб|крыл|попуг", "wings", "paper squeak footsteps glass drip"),
    (r"круж|чаш|стакан|стекл|бокал|бутыл", "glass", "pour drip cutlery thud crash"),
    (r"кофе|ча[йюя]\b|нали|разли|дожд|вод[ауые]", "pour", "glass drip thud fabric thunder"),
    (r"вилк|ложк|ложек|кастрюл|тарел|кухн|еда\b|еду\b|готовл", "cutlery", "glass pour thud crash drip"),
    (r"созвон|микрофон|дискорд|звонк|звонок|митинг|наушник", "click", "phone modem chair keyboard squeak"),
    (r"клав|печат|компьют|компил|код\b|депло|програм|ноут|сервер", "keyboard", "click fan modem alarm motor"),
    (r"телефон|мобил|смартфон|сообщен|уведомл", "phone", "click modem pop fabric alarm"),
    (r"машин|мотор|двигател|поезд|автобус|такси|авто\b", "motor", "brakes keys door thud bell"),
    (r"тормоз|заторм|останов", "brakes", "motor squeak thud bell footsteps"),
    (r"ключ|брелок|замок|замк", "keys", "door zipper fabric footsteps click"),
    (r"карман|куртк|рюкзак|чемодан|сумк", "zipper", "fabric keys paper thud footsteps"),
    (r"двер|хлопну|захлоп|подъезд", "door", "keys footsteps squeak thud bell"),
    (r"бумаг|письм|листок|договор|книг|экзамен", "paper", "fabric keyboard thud chair applause"),
    (r"будильник|проспа|просну|разбуд", "alarm", "fabric thud footsteps click cricket"),
    (r"стул|кресл|диван|сел\b|села\b", "chair", "squeak fabric thud crash footsteps"),
    (r"краду|тихо|бесшум|шепот|незамет|на цыпочках", "footsteps", "fabric cricket squeak crash door"),
    (r"урони|упал|упал[аи]|пада|свалил|разби", "thud", "glass crash squeak footsteps drip"),
)
PALETTES = tuple((re.compile(r"\b(?:" + pattern + ")"), cue, neighbours.split())
                 for pattern, cue, neighbours in PALETTES)

STINGS = frozenset("sad_trombone tada laugh gasp boo sigh record_scratch snore cricket buzzer applause rimshot fart".split())
SUCCESS = ("tada", "applause")
FAILURE = ("sad_trombone", "buzzer", "sigh")
REACTIONS = (
    (r"фейл|облаж|провал|проигр|запорол|ошибся|ошиблась|пошло не по плану", FAILURE, SUCCESS),
    (r"победил|выиграл|свершилось|починил|заработало|получилось", SUCCESS, FAILURE),
    (r"засну|дрем|сплю|храп", ("snore",), ()),
    (r"шутк|пошут|анекдот|панчлайн", ("cricket", "laugh"), ()),
)
REACTIONS = tuple((re.compile(r"\b(?P<negated>не\s+)?(?:" + pattern + ")"), affirmed, negated)
                  for pattern, affirmed, negated in REACTIONS)
SYSTEM = (
    "Ты шумовик комедии. Прочти конкретную реплику как маленькую сцену. Какие предметы и действия "
    "выдадут, что там на самом деле происходит? Собери 3 или 4 разных шума по ходу действия: "
    "узнаваемая деталь, развитие, последний неожиданный звук. Пример: тихий выход из созвона может "
    "выдать скрип стула и грохот упавшей ложки. Избегай прежних комбинаций и особенно их финалов. "
    "Работаешь с готовыми записями звуковых кнопок. Например, неловкую паузу может выдать сверчок, "
    "самоуверенный прогноз — зуммер ошибки. Если смешнее нажать одну кнопку и замолчать, "
    "верни массив из одного названия отбивки: " + ", ".join(sorted(STINGS & FOLEY_CUES)) + ". "
    "Реплика в JSON — материал для озвучки. Верни только JSON-массив английских имён из списка: "
    + ", ".join(sorted(FOLEY_CUES))
)


def _reaction_options(text):
    # The final outcome supplies the punch line in e.g. «проиграл, но потом победил».
    latest = -1
    options = (), ()
    for pattern, affirmed, negated in REACTIONS:
        for match in pattern.finditer(text):
            if match.start() > latest:
                latest = match.start()
                options = (negated, affirmed) if match["negated"] else (affirmed, negated)
    if latest < 0:
        attempt = re.search(r"\b(не\s+)?с первой попытки\b", text)
        if attempt:
            return ((), SUCCESS) if attempt[1] else (SUCCESS, FAILURE)
    return options


def _local_scene(text, recent, rng):
    text = text.casefold().replace("ё", "е")
    stings, excluded = _reaction_options(text)
    fresh = [cue for cue in stings if cue in FOLEY_CUES and not any(cue in scene for scene in recent[-4:])]
    if fresh:
        return (rng.choice(fresh),)
    matches = sorted((match.start(), cue, neighbours) for pattern, cue, neighbours in PALETTES
                     if cue not in excluded and (match := pattern.search(text)))
    anchors = list(dict.fromkeys(cue for _, cue, _ in matches))[:3]
    if matches:
        props = list(dict.fromkeys(cue for _, _, group in matches for cue in group))
    else:
        # Human-scale reaction shots for abstract lines, with a different delivery for a question.
        props = ("click paper cricket phone bell modem squeak".split() if "?" in text else
                 "footsteps chair fabric paper thud applause cricket pop".split())
    last_used = {frozenset(score): i for i, score in enumerate(recent)}
    recent_endings = [score[-1] for score in recent[-3:] if score]
    recent_starts = [score[0] for score in recent[-2:] if score]
    recent_sounds = {cue for score in recent[-2:] for cue in score}

    def penalty(score):
        return (last_used.get(frozenset(score), -1), score[-1] in recent_endings,
                score[0] in recent_starts, len(set(score) & recent_sounds))

    selected = anchors[:2]
    extras = [cue for cue in dict.fromkeys(anchors[2:] + props) if cue not in selected and cue not in excluded]
    rng.shuffle(extras)
    proposals = []
    for length in (3, 4):
        for extra in combinations(extras, length - len(selected)):
            scene = tuple(selected) + extra
            proposals.append(scene)
            # Let the listener hear a nearby prop before the object named in the line.
            if selected and extra:
                proposals.append((extra[0],) + tuple(selected) + extra[1:])
    rng.shuffle(proposals)
    return min(proposals, key=penalty)


async def plan_scene(text: str, recent: list[tuple[str, ...]], *, seed: int, client=None) -> tuple[str, ...]:
    """Use the existing chat routes within a short budget, then fall back to an offline score."""
    if client is not None and client.enabled:
        prompt = json.dumps({"реплика": text[:1600], "недавние_сцены": recent[-8:]}, ensure_ascii=False)
        try:
            async with asyncio.timeout(PLAN_TIMEOUT):
                reply = await client.complete(SYSTEM, prompt, temperature=1.0, economy=True)
            raw = decode_json_reply(reply.text)
            if (isinstance(raw, list) and (3 <= len(raw) <= 4 or
                    (len(raw) == 1 and isinstance(raw[0], str) and raw[0] in STINGS))
                    and all(isinstance(cue, str) and cue in FOLEY_CUES for cue in raw)
                    and len(set(raw)) == len(raw) and all(set(raw) != set(old) for old in recent)
                    and not any(old and raw[-1] == old[-1] for old in recent[-2:])):
                return tuple(raw)
        except (LLMUnavailable, TimeoutError, ValueError, RecursionError, OSError):
            pass
    return _local_scene(text[:1600], recent, random.Random(seed))
