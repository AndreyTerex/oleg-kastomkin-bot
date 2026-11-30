"""Short, original Foley scenes synthesized directly into mono PCM."""

import io
import math
import random
import sys
import wave
from array import array


_RATE = 22050
_SECONDS = 3.0
FOLEY_CUES = frozenset(
    "click keyboard chair footsteps door keys glass drip pour cutlery paper fabric "
    "zipper cat bark wings bell alarm phone modem fan motor brakes thud crash squeak "
    "pop applause cricket thunder".split()
)


class _Beat:
    """Mix gestures in local seconds, with a shared pace and tuning per prop."""

    def __init__(self, mix, start, pace, rng):
        self.mix = mix
        self.start = start
        self.pace = pace
        self.rng = rng
        self.pitch = rng.uniform(.92, 1.09)

    def _window(self, at, duration):
        first = int((self.start + at * self.pace) * _RATE)
        size = max(1, int(duration * self.pace * _RATE))
        return first, min(len(self.mix) - first, size)

    def tone(self, at, duration, frequency, level, *, end=None, decay=3,
             attack=.004, vibrato=0, rate=8):
        first, size = self._window(at, duration)
        if size <= 0:
            return
        step = math.tau * frequency * self.pitch / _RATE
        end_step = step if end is None else math.tau * end * self.pitch / _RATE
        glide = (end_step - step) / size
        phase = 0.0
        lfo_step = math.tau * rate / _RATE
        rise = 1 / max(1, attack * self.pace * _RATE)
        release = 1 / max(1, min(size / 4, .014 * _RATE))
        fall = math.exp(-decay / size)
        level_now = level
        for i in range(size):
            phase += step + (vibrato * step * math.sin(i * lfo_step) if vibrato else 0)
            self.mix[first + i] += math.sin(phase) * level_now * min(1, i * rise, (size - i) * release)
            level_now *= fall
            step += glide

    def noise(self, at, duration, level, low, high, *, decay=3, attack=.003,
              flutter=0):
        """Band-limited friction or impact, with an optional repeating texture."""
        first, size = self._window(at, duration)
        if size <= 0:
            return
        lo = 1 - math.exp(-math.tau * low * self.pitch / _RATE)
        hi = 1 - math.exp(-math.tau * high * self.pitch / _RATE)
        smooth = bass = 0.0
        rise = 1 / max(1, attack * self.pace * _RATE)
        release = 1 / max(1, min(size / 4, .018 * _RATE))
        fall = math.exp(-decay / size)
        flutter_step = math.tau * flutter / _RATE
        draw = self.rng.random
        for i in range(size):
            smooth += hi * (draw() * 2 - 1 - smooth)
            bass += lo * (smooth - bass)
            texture = .61 + .39 * math.cos(i * flutter_step) if flutter else 1
            self.mix[first + i] += (smooth - bass) * level * texture * min(1, i * rise, (size - i) * release)
            level *= fall

    def ring(self, at, duration, base, level, modes):
        for ratio, weight in modes:
            self.tone(at, duration, base * ratio, level * weight, decay=3 + ratio * .3)

    def knock(self, at, weight, base):
        self.noise(at, .055, weight * .8, 180, 5200, decay=6, attack=.001)
        self.tone(at, .11, base * 1.4, weight, end=base, decay=6, attack=.001)

    def gesture(self, cue):
        tone, noise, ring, knock = self.tone, self.noise, self.ring, self.knock
        vary = self.rng.uniform
        if cue == "click":
            knock(0, .65, 1120)
            knock(vary(.06, .13), .31, 1580)
        elif cue == "keyboard":
            at = 0
            for _ in range(self.rng.randint(5, 8)):
                key = vary(380, 710)
                knock(at, vary(.4, .68), key)
                knock(at + .035, .15, key * 1.7)
                at += vary(.062, .115)
        elif cue == "chair":
            noise(0, .57, .8, 80, 2000, flutter=32, attack=.04, decay=.9)
            tone(.05, .45, 190, .33, end=315, vibrato=.13, rate=32)
            knock(.59, .6, 120)
        elif cue == "footsteps":
            for i, at in enumerate((0, vary(.22, .27), vary(.47, .54))):
                knock(at, .8 - i * .09, 85 + 14 * (i % 2))
                noise(at + .038, .12, .56, 190, 1650, attack=.018)
        elif cue == "door":
            knock(0, .4, 800)
            tone(.10, .38, 290, .24, end=470, vibrato=.12, rate=24)
            at = vary(.53, .65)
            knock(at, .95, 82)
            ring(at, .28, 112, .40, ((1, 1), (2.64, .37), (3.7, .18)))
            knock(at + .035, .26, 770)
        elif cue in ("keys", "cutlery"):
            keys = cue == "keys"
            at = 0
            for _ in range(self.rng.randint(5, 8) if keys else 3):
                base = vary(1800, 2700) if keys else vary(650, 970)
                ring(at, .12 if keys else .3, base, vary(.24, .53),
                     ((1, 1), (1.64, .52), (2.48, .20)))
                noise(at, .027, .4, 1400, 7600)
                at += vary(.03, .09) if keys else vary(.10, .24)
        elif cue == "glass":
            ring(0, .76, vary(1250, 1570), .66, ((1, 1), (2.67, .25), (4.19, .09)))
            noise(0, .025, .23, 1400, 6100)
        elif cue in ("drip", "pour"):
            if cue == "pour":
                noise(.02, .65, .48, 350, 4100, attack=.10, decay=.3, flutter=21)
                drops = [vary(.02, .65) for _ in range(20)]
            else:
                drops = [0, vary(.31, .47)]
            for at in drops:
                base = vary(640, 1150)
                tone(at, .073, base, .24 if cue == "pour" else .6, end=base * 1.7, decay=4.8)
        elif cue in ("paper", "fabric"):
            if cue == "paper":
                for _ in range(22):
                    noise(vary(0, .50), vary(.014, .068), vary(.38, .85), 950, 8400)
            else:
                for at in (0, vary(.24, .32)):
                    noise(at, .25, .85, 180, 2600, attack=.07, decay=1.8, flutter=15)
        elif cue == "zipper":
            noise(0, .43, .75, 350, 5800, attack=.04, decay=.7, flutter=99)
            tone(.01, .38, 110, .24, end=245, vibrato=.08, rate=40)
            knock(.45, .45, 1350)
        elif cue == "cat":
            for harmonic, gain in ((1, .48), (2, .31), (3, .18), (4, .08)):
                tone(0, .18, 390 * harmonic, gain, end=690 * harmonic,
                     attack=.05, decay=.15, vibrato=.02)
                tone(.163, .43, 690 * harmonic, gain, end=270 * harmonic,
                     attack=.016, decay=1.2, vibrato=.027)
        elif cue == "bark":
            for at, volume in ((0, 1), (vary(.24, .33), .74)):
                for ratio, weight in ((1, .32), (2, .55), (3, .31), (5, .11)):
                    tone(at, .16, 245 * ratio, volume * weight, end=105 * ratio,
                         attack=.013, vibrato=.09, rate=38)
                noise(at, .14, .68 * volume, 210, 1860, attack=.016)
        elif cue == "wings":
            for at in (0, .15, .29, .43):
                noise(at, .104, .8, 100, 2300, attack=.024)
                noise(at + .065, .049, .3, 660, 4200)
        elif cue == "bell":
            ring(0, .82, 640, .72, ((.5, .28), (1, 1), (1.20, .6), (2.41, .38), (3.04, .2)))
        elif cue == "alarm":
            for at in (0, .19, .38, .57):
                tone(at, .127, 1860, .5, decay=.1)
                tone(at, .127, 2790, .25, decay=.1)
        elif cue == "phone":
            for at in (0, .34):
                for frequency in (440, 480):
                    tone(at, .24, frequency, .42, decay=.3)
        elif cue == "modem":
            for at, f in ((0, 1080), (.10, 1780), (.16, 1260), (.23, 2050)):
                tone(at, .10, f, .48, decay=.2)
            noise(.34, .39, .56, 520, 4700, flutter=780, decay=.5)
            tone(.34, .32, 2100, .29, end=2490, vibrato=.14, rate=350)
        elif cue == "fan":
            noise(0, .77, .76, 100, 2600, attack=.14, decay=.4, flutter=37)
            for frequency, weight in ((72, .24), (144, .15)):
                tone(0, .77, frequency, weight, attack=.12, decay=.45)
        elif cue == "motor":
            for harmonic, gain in ((1, .52), (2, .27), (3, .17), (5, .1)):
                tone(0, .65, 66 * harmonic, gain, end=210 * harmonic, decay=.3,
                     attack=.08, vibrato=.017, rate=33)
            noise(.02, .62, .42, 70, 820, flutter=48)
        elif cue == "brakes":
            noise(0, .58, .58, 380, 4400, attack=.08, decay=.8)
            for frequency, gain in ((1950, .46), (2970, .2)):
                tone(.04, .55, frequency, gain, end=frequency * .47, attack=.09,
                     decay=.7, vibrato=.034, rate=29)
        elif cue == "thud":
            knock(0, 1, 65)
            tone(0, .31, 114, .7, end=44, decay=5)
            noise(0, .19, .57, 20, 650)
        elif cue == "crash":
            knock(0, .9, 100)
            noise(0, .29, 1.3, 95, 6500, decay=3.5)
            for at in sorted(vary(.018, .57) for _ in range(10)):
                ring(at, vary(.08, .21), vary(580, 2500), .42 * (1 - at),
                     ((1, 1), (1.54, .5), (2.72, .22)))
        elif cue == "squeak":
            for at, freq, end in ((0, 760, 1720), (.14, 1720, 1000)):
                tone(at, .16, freq, .49, end=end, vibrato=.043, rate=37, decay=.7)
                tone(at, .16, freq * 2, .12, end=end * 2, decay=.8)
        elif cue == "pop":
            tone(0, .083, 650, .85, end=80, decay=3.2, attack=.001)
            noise(0, .022, .7, 190, 4600, attack=.001)
        elif cue == "applause":
            for _ in range(4):
                at = vary(0, .14)
                while at < .72:
                    noise(at, .085, vary(.55, 1.05), 330, vary(1600, 3900), decay=5)
                    at += vary(.14, .25)
        elif cue == "cricket":
            for cluster in (0, vary(.29, .41)):
                for j in range(5):
                    tone(cluster + j * .022, .017, 4380, .39, end=4640, decay=.8)
        elif cue == "thunder":
            noise(0, .72, 1.05, 15, 270, decay=1.3, flutter=8)
            noise(0, .16, .78, 90, 3100, decay=5)
            for at in (0, .16, .35):
                tone(at, .39, vary(47, 70), .33 * (1 - at), end=34, decay=3.3)


def render_scene(cues: tuple[str, ...], seed: int) -> bytes:
    """Render the cues in order as a repeatable three-second 16-bit WAV."""
    unknown = set(cues) - FOLEY_CUES
    if unknown:
        raise ValueError(f"Unknown Foley cues: {sorted(unknown)}")
    rng = random.Random(seed)
    mix = [0.0] * round(_RATE * _SECONDS)
    # Leave room for the last prop to ring after the punch line.
    interval = 2.78 / max(1, len(cues))
    for index, cue in enumerate(cues):
        start = .065 + interval * (index + rng.uniform(.004, .065))
        beat = _Beat(mix, start, min(1.12, interval) * rng.uniform(.88, 1.03), rng)
        beat.gesture(cue)
    # Normalize once across the whole scene to preserve soft and loud gestures.
    peak = max(map(abs, mix))
    scale = 27900 / peak if peak > 0 else 0
    pcm = array("h", (round(sample * scale) for sample in mix))
    if sys.byteorder != "little":
        pcm.byteswap()
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, _RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    return output.getvalue()
