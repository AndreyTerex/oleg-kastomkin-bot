import io
import sys
import unittest
import wave
from array import array

import foley_audio


class FoleyAudioTests(unittest.TestCase):
    def decode(self, cues, seed):
        with wave.open(io.BytesIO(foley_audio.render_scene(cues, seed)), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth()), (1, 2))
            duration = wav.getnframes() / wav.getframerate()
            self.assertGreaterEqual(duration, 2.7)
            self.assertLessEqual(duration, 3.3)
            samples = array("h", wav.readframes(wav.getnframes()))
            if sys.byteorder != "little":
                samples.byteswap()
            return samples

    def test_each_named_cue_produces_a_distinct_audible_sound_with_headroom(self):
        cues = ("click keyboard chair footsteps door keys glass drip pour cutlery "
                "paper fabric zipper cat bark wings bell alarm phone modem fan motor "
                "brakes thud crash squeak pop applause cricket thunder").split()
        renders = set()
        for cue in cues:
            with self.subTest(cue=cue):
                samples = self.decode((cue,), 42)
                peak = max(map(abs, samples))
                self.assertGreater(peak, 4000)
                self.assertLess(peak, 32000)
                renders.add(samples.tobytes())
        self.assertEqual(len(renders), len(cues))

    def test_seed_repeats_a_scene_and_changes_its_performance(self):
        cues = ("footsteps", "keys", "door")
        original = self.decode(cues, 123)
        self.assertEqual(original, self.decode(cues, 123))
        self.assertNotEqual(original, self.decode(cues, 124))
        self.assertNotEqual(original, self.decode(tuple(reversed(cues)), 123))

    def test_three_scene_beats_span_the_clip(self):
        samples = self.decode(("keyboard", "chair", "crash"), 88)
        third = len(samples) // 3
        for i in range(3):
            self.assertGreater(max(map(abs, samples[i * third:(i + 1) * third])), 3000)
