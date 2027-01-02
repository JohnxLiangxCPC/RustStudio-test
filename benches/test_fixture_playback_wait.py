from unittest import TestCase

from fixture_playback import attach
from fixture_playback_wait import compare
from lite_paired_schedule import Timeline
from test_fixture_playback import counters, profile, TEXT, SIZES


def sample(steps=(0, 1, 2, 3), extra=False):
    raw = profile(steps)
    players = [row for row in raw if row.get("name") == "pw-play"]
    if extra:
        players[-1]["xrun_count"] += 1
    inner = counters(raw)
    worker = dict(xruns=dict(playback=1+int(extra)))
    attach(worker, inner, raw, TEXT, SIZES)
    return worker, inner


def timeline():
    # The first driver stamp is zero. Supply an actual outer reading at
    # that endpoint, unlike a read that straddles it by one nanosecond.
    return Timeline([(n, n+int(n > 0), (n, 3000000*int(n >= 4000000), 0), (n, 0, 0))
                     for n in range(0, 9000000, 100000)])


class PlaybackWait(TestCase):
    def test_same_length_strict_contrast(self):
        worker, inner = sample()
        compare(worker, inner, timeline())
        event, = worker["playback"]["events"]
        self.assertEqual(event["control"], "isolated")
        self.assertEqual(event["periods"][1]["pair"], "long_short")
        self.assertEqual(event["wait_change"], dict(server="higher", capture="equal"))
        self.assertEqual(event["wake_change"], dict(playback="equal", system="equal"))

    def test_controls_exclude_repeats_jumps_edges_and_other_rises(self):
        for steps, extra, reason in [((0, 1, 2), False, "boundary"), ((0, 1, 2, 4), False, "irregular"),
                                     ((0, 1, 2, 3, 3), False, "irregular"), ((0, 1, 2, 3), True, "adjacent")]:
            worker, inner = sample(steps, extra)
            compare(worker, inner, timeline())
            event = worker["playback"]["events"][0]
            self.assertEqual(event["control"], reason)
            self.assertNotIn("periods", event)

    def test_missing_samples_and_different_signal_cycles(self):
        worker, inner = sample()
        event, = worker["playback"]["events"]
        event["wakes"][2]["playback"]["signal_state"] = "previous"
        compare(worker, inner, Timeline([(n, n+1, (0, 0, 0), (0, 0, 0)) for n in (0, 8000000)]))
        self.assertEqual(event["wake_change"]["playback"], "unknown")
        self.assertEqual(event["wait_change"]["capture"], "unknown")

    def test_straddling_first_read_does_not_bound_a_control(self):
        worker, inner = sample()
        rows = timeline().rows
        rows[0] = (0, 1, *rows[0][2:])
        compare(worker, inner, Timeline(rows))
        event, = worker["playback"]["events"]
        self.assertEqual(event["wait_change"], dict(server="unknown", capture="unknown"))

    def test_shifted_event_or_counter(self):
        for key in ("relative_tick", "index"):
            worker, inner = sample()
            worker["playback"]["events"][0][key] += 1
            with self.assertRaises(ValueError):
                compare(worker, inner, timeline())
