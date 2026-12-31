from unittest import TestCase

from lite_mixer_onsets import mix_origin, summarize


def readings(rows):
    return [dict(stamp=t*1_000_000, sequence=i, inputs=dict(cap=a, mic=b))
            for i, (t, a, b) in enumerate(rows)]


class MixerOnsets(TestCase):
    def setUp(self):
        self.nodes = ("cap", "mic")
        self.ticks = readings([(1, 0, 0), (2, 0, 1), (3, 2, 1), (4, 3, 2)])

    def test_independent_signed_anchors_must_agree(self):
        names = ("system", "microphone")
        system = ("Private mix anchor system: -10 frames from first gap cycle\n"
                  "system gap cycles: 200 to 300, missing 127 input frames\n")
        mic = ("microphone gap cycles: 100 to 400, missing 128 input frames\n"
               "Private mix anchor microphone: 90 frames from first gap cycle\n")
        self.assertEqual(mix_origin(system+mic, names), 190)
        self.assertEqual(mix_origin(mic, names), 190)
        self.assertIsNone(mix_origin("", names))
        for bad in (system+mic.replace("90", "99"), system+system, system.splitlines()[0],
                    mic.splitlines()[0], mic.replace("90", "-100")):
            with self.assertRaisesRegex(ValueError, "anchor"):
                mix_origin(bad, names)

    def test_onsets_not_lengths_and_exact_boundary(self):
        result = summarize([(0, 2), (10, 30), (48, 87), (100, 170)], 48, self.ticks, self.nodes)
        self.assertEqual(result["runs"], 4)
        self.assertEqual(result["current"], {"FR": 2, "RF": 1, "RR": 1})
        self.assertEqual(result["previous"], {"outside": 2, "FR": 1, "RF": 1})
        self.assertEqual(result["next"], {"RF": 2, "RR": 1, "outside": 1})
        self.assertEqual((result["boundary"], result["sensitive"]), (2, 2))

    def test_repeated_endpoints_and_unobserved_sequence(self):
        ticks = readings([(1, 0, 0), (1, 1, 0), (2, 1, 2), (2, 2, 3), (3, 2, 3)])
        result = summarize([(0, 4)], 60, ticks, self.nodes)
        self.assertEqual(result["current"], {"PR": 1})
        self.assertEqual(result["next"], {"PP": 1})
        self.assertEqual(result["repeated"], 1)
        for tick in ticks[1:]:
            tick["sequence"] += 1
        result = summarize([(0, 4)], 60, ticks, self.nodes)
        self.assertEqual(result["current"], {"skipped": 1})
        self.assertEqual(result["next"], {"PP": 1})

    def test_outside_unknown_and_one_frame_sensitivity(self):
        result = summarize([(0, 1), (94, 95), (191, 195)], 1, self.ticks, self.nodes)
        self.assertEqual(result["current"], {"outside": 2, "FR": 1})
        self.assertEqual((result["boundary"], result["sensitive"]), (0, 1))
        self.assertEqual(summarize([(0, 1)], None, self.ticks, self.nodes)["next"], {"unanchored": 1})
        self.assertEqual(summarize([], None, self.ticks, self.nodes)["current"], {})

    def test_endpoint_roles_are_per_onset_but_deltas_are_disjoint(self):
        ticks = readings([(1, 0, 0), (1, 1, 0), (2, 1, 2), (2, 4, 3),
                          (3, 5, 3), (3, 5, 6), (4, 7, 7)])
        # Two starts share the first interval. The repeated group at 2 ms
        # is the right endpoint twice and the left endpoint once.
        result = summarize([(0, 1), (9, 11), (48, 60)], 48, ticks, self.nodes)
        self.assertEqual(result["regions"], {"LR/CR": 2, "LC/LR": 1})
        self.assertEqual(result["current"], {"PR": 2, "RP": 1})
        self.assertEqual(result["intervals"], 2)
        self.assertEqual(result["deltas"], dict(left=[1, 0], right=[0, 3], shared=[3, 1],
                                                between=[1, 2], other=[2, 1]))

    def test_skips_and_absent_anchor_never_allocate_counter_changes(self):
        ticks = readings([(1, 0, 0), (1, 2, 3), (2, 5, 7)])
        ticks[-1]["sequence"] += 1
        for origin, status in ((48, "skipped"), (None, "unanchored"), (96, "outside")):
            result = summarize([(0, 2)], origin, ticks, self.nodes)
            self.assertEqual(result["regions"], {status: 1})
            self.assertEqual(result["intervals"], 0)
            self.assertEqual(result["deltas"]["other"], [5, 7])

    def test_all_endpoint_combinations_preserve_candidate_labels(self):
        from itertools import product

        for a, b, c in product((0, 1), repeat=3):
            ticks = readings([(1, 0, 0), (1, a, 0), (2, a+b, 0), (2, a+b+c, 0)])
            result = summarize([(0, 1)], 48, ticks, self.nodes)
            regions = "".join(key for key, n in zip("LCR", (a, b, c)) if n) or "-"
            self.assertEqual(result["regions"], {regions+"/-": 1})
            label = "R" if b else "P" if a or c else "F"
            self.assertEqual(result["current"], {label+"F": 1})
            for name, n in zip(("left", "between", "right"), (a, b, c)):
                self.assertEqual(result["deltas"][name], [n, 0])

    def test_inconsistent_counters_or_ranges_fail(self):
        for rows in ([(1, 1, 0), (2, 0, 0)], [(2, 0, 0), (1, 0, 1)], [(1, 0, None), (2, 0, 1)]):
            with self.assertRaisesRegex(ValueError, "observations"):
                summarize([], 48, readings(rows), self.nodes)
        with self.assertRaisesRegex(ValueError, "runs"):
            summarize([(0, 1), (1, 2)], 48, self.ticks, self.nodes)
