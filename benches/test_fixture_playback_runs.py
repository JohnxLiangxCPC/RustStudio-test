from unittest import TestCase

from fixture_playback_runs import runs
from lite_paired_schedule import Timeline
from pipewire_cycles import cycle_reference_ns


def example(indices=(3, 4), steps=range(7), delta=1):
    inner = [(cycle_reference_ns(s*128),) for s in steps]
    events = [dict(index=i, delta=dict(playback=delta), kind="stereo" if i == 4 else "labelled")
              for i in indices]
    timeline = Timeline([(n, n, (0, 3000000*int(n >= 7000000), 0), (0, 0, 0))
                         for n in range(0, 30000000, 100000)])
    return runs(dict(playback=dict(events=events), xruns=dict(playback=len(indices)*delta)), inner, timeline)


class PlaybackRuns(TestCase):
    def test_equal_length_controls_around_both_rises(self):
        row, = example()
        self.assertEqual((row["observations"], row["increases"], row["status"]), (2, 2, "matched"))
        self.assertEqual(row["kinds"], ["labelled", "stereo"])
        self.assertEqual(row["center"]["pair"], "short_short")
        self.assertEqual(row["change"], dict(server="higher", capture="equal"))

    def test_multiple_increments_are_not_extra_periods(self):
        row, = example(delta=2)
        self.assertEqual((row["observations"], row["increases"]), (2, 4))
        self.assertEqual(example(indices=()), [])

    def test_short_or_contaminated_control(self):
        first, second = example(indices=(3, 4, 6))
        self.assertEqual(first["status"], "other_rise")
        self.assertEqual(second["status"], "boundary")
        self.assertNotIn("change", first)
        self.assertEqual(first["center"]["server"][0], 3000000)

    def test_repeated_or_skipped_ticks_do_not_split_sequences(self):
        row, = example(steps=(0, 1, 2, 3, 3, 5, 6))
        self.assertEqual(row["status"], "irregular")
        self.assertNotIn("center", row)
        self.assertEqual(example(steps=(0, 1, 2, 3, 4, 5, 7))[0]["status"], "irregular_control")

    def test_unordered_observations(self):
        for indices in ((3, 3), (4, 3), (0,), (7,)):
            with self.assertRaises(ValueError):
                example(indices=indices)
