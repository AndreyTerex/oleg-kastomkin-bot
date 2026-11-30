"""Arrange bundled soundboard recordings into short, offline Discord clips."""

import io
import random
import sys
import wave
from array import array
from pathlib import Path


_RATE = 22050
_FRAMES = _RATE * 3
_HEADROOM = 29900


def _index_takes(directory):
    by_cue = {}
    for path in sorted(directory.glob("*.wav")):
        cue, _, recording_id = path.stem.rpartition("-")
        if cue and recording_id.isascii() and recording_id.isdecimal():
            by_cue.setdefault(cue, []).append(path)
    return by_cue


_TAKES = _index_takes(Path(__file__).resolve().parent / "assets" / "foley")
FOLEY_CUES = frozenset(_TAKES)


def _read_take(path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, _RATE):
            raise ValueError(f"Unsupported recording format in {path.name}")
        samples = array("h", wav.readframes(wav.getnframes()))
        if not samples or len(samples) != wav.getnframes():
            raise ValueError(f"Empty or truncated recording in {path.name}")
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _fit_lengths(takes, budget):
    """Keep short impacts whole. Share the remaining time among longer takes."""
    lengths = [len(take) for take in takes]
    for i, index in enumerate(sorted(range(len(takes)), key=lengths.__getitem__)):
        lengths[index] = min(lengths[index], budget // (len(takes) - i))
        budget -= lengths[index]
    return lengths


def render_scene(cues: tuple[str, ...], seed: int) -> bytes:
    """Play a complete one-shot, or arrange a three-second scene with seeded pauses."""
    rng = random.Random(seed)
    unknown = set(cues).difference(_TAKES)
    if unknown:
        raise ValueError(f"No bundled recordings for {sorted(unknown)}")
    takes = [_read_take(rng.choice(_TAKES[cue])) for cue in cues]
    scene = takes[0] if len(takes) == 1 else array("h", [0]) * _FRAMES
    if len(takes) > 1:
        start = rng.randrange(_RATE // 30, _RATE // 9)
        tail = rng.randrange(_RATE // 16, _RATE // 6)
        available = _FRAMES - start - tail
        # Leave more anticipation before the punch line. A busy scene keeps
        # only these small pauses; a short scene distributes its spare time.
        gaps = [rng.randrange(_RATE // 30, _RATE // 12) for _ in takes[1:]]
        if gaps:
            gaps[-1] += _RATE // 12
        # Typical scores have three or four cues. Keep arbitrary longer scores
        # bounded to the same duration while preserving their order.
        gap_scale = min(1.0, available * .22 / max(1, sum(gaps)))
        gaps = [int(gap * gap_scale) for gap in gaps]
        lengths = _fit_lengths(takes, available - sum(gaps))
        spare = available - sum(lengths) - sum(gaps)
        weights = [rng.uniform(.9, 1.1) for _ in gaps]
        if weights:
            weights[-1] *= 1.18
        total_weight = sum(weights)
        for i, (take, length) in enumerate(zip(takes, lengths)):
            if length < len(take):
                # Fade the cut tail only. Keep original transients and timing.
                take = take[:length]
                fade = min(length, _RATE // 35)
                for j in range(fade):
                    take[length - fade + j] = round(take[length - fade + j] * (fade - 1 - j) / fade)
            scene[start:start + length] = take
            start += length
            if i < len(gaps):
                start += gaps[i] + int(spare * weights[i] / total_weight)
    peak = max(map(abs, scene))
    if peak > _HEADROOM:
        scene = array("h", (round(value * _HEADROOM / peak) for value in scene))
    if sys.byteorder != "little":
        scene.byteswap()
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, _RATE, 0, "NONE", "not compressed"))
        wav.writeframes(scene.tobytes())
    return output.getvalue()
