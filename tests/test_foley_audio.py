import io
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

import foley_audio


def save_take(folder, name, reference):
    source = Path(folder) / name
    wire = reference[:]
    if sys.byteorder != "little":
        wire.byteswap()
    with wave.open(str(source), "wb") as take:
        take.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        take.writeframes(wire.tobytes())
    return source


class FoleyAudioTests(unittest.TestCase):
    def decode(self, cues, seed):
        with wave.open(io.BytesIO(foley_audio.render_scene(cues, seed)), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth()), (1, 2))
            if len(cues) != 1:
                duration = wav.getnframes() / wav.getframerate()
                self.assertGreaterEqual(duration, 2.7)
                self.assertLessEqual(duration, 3.3)
            samples = array("h", wav.readframes(wav.getnframes()))
            if sys.byteorder != "little":
                samples.byteswap()
            return samples

    def test_single_soundboard_button_keeps_its_complete_recording_and_ending(self):
        with tempfile.TemporaryDirectory() as folder:
            for frame_count in (6000, 114660):
                with self.subTest(frame_count=frame_count):
                    reference = array("h", (n % 7891 - 3945 for n in range(frame_count)))
                    source = save_take(folder, "cat-1234.wav", reference)
                    with patch.object(foley_audio, "_TAKES", {"cat": (source,)}):
                        samples = self.decode(("cat",), 71)
                    self.assertEqual(len(samples), len(reference))
                    self.assertEqual(samples, reference)

    def test_missing_recording_cannot_be_replaced_by_a_generated_sound(self):
        with patch.object(foley_audio, "_TAKES", {}):
            with self.assertRaises(ValueError):
                foley_audio.render_scene(("cat",), 71)

    def test_busy_scene_keeps_half_a_second_of_each_long_take_in_order(self):
        with tempfile.TemporaryDirectory() as folder:
            cues = ("chair", "footsteps", "thunder", "cat")
            takes = {cue: (save_take(folder, f"{cue}-{i}.wav", array("h", [4000 * i]) * 33075),)
                     for i, cue in enumerate(cues, 1)}
            with patch.object(foley_audio, "_TAKES", takes):
                samples = self.decode(cues, 31)
            cursor = 0
            for i in range(1, 5):
                start = samples.index(i * 4000, cursor)
                self.assertGreater(start, cursor)
                self.assertEqual(samples[start:start + 11025], array("h", [4000 * i]) * 11025)
                cursor = start + 11025

    def test_multiple_takes_are_selected_across_seeds(self):
        with tempfile.TemporaryDirectory() as folder:
            takes = [save_take(folder, f"cat-{i}.wav", array("h", [i * 3000]) * 5000) for i in (1, 2)]
            with patch.object(foley_audio, "_TAKES", {"cat": takes}):
                peaks = {max(self.decode(("cat",), seed)) for seed in range(8)}
            self.assertEqual(peaks, {3000, 6000})

    def test_each_named_cue_produces_a_distinct_audible_sound_with_headroom(self):
        cues = ("click keyboard chair footsteps door keys glass drip pour cutlery "
                "paper fabric zipper cat bark wings bell alarm phone modem fan motor "
                "brakes thud crash squeak pop applause cricket thunder boo buzzer fart "
                "gasp laugh record_scratch rimshot sad_trombone sigh snore steam_whistle tada").split()
        self.assertFalse(set(cues) - foley_audio.FOLEY_CUES,
                         f"Missing bundled recordings: {sorted(set(cues) - foley_audio.FOLEY_CUES)}")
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
