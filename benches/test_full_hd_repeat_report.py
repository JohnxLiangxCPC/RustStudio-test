"""Only report bounded increments for rejected repeated-clock profiles."""
from unittest import TestCase

from full_hd_repeat_report import audit, rejected


def rejected_take():
    steps = [dict(duration=128, elapsed_ns=ns, clock=frames)
             for ns, frames in [(5333333, 256), (0, 0), (2666667, 128)]]
    window = dict(offset_ns=100, span_ns=8000000, position=384, span=384, edges=3, omitted=0, steps=steps,
                  unique=True, exact=dict(system=0, microphone=None), partial=dict(system=[], microphone=[0]),
                  xruns=dict(system=0, microphone=2))
    totals = dict(count=1, edges=3, span_ns=8000000, xruns=window["xruns"].copy())
    data = dict(span_ns=16000000, observations=7, repeated_edges=1, repeat_details=[window], omitted_windows=0,
                repeat_windows=totals, outside_xruns=dict(system=1, microphone=0), xruns=dict(system=1, microphone=2),
                local=dict(mix_frames=dict(flat=0, two_rises=0, unknown=256, other=128)))
    packets = dict(system=dict(gaps=[dict(driver_step=384, prior_frames=128, frames=256)]),
                   microphone=dict(gaps=[dict(frames=384)]))
    point = dict(server=[10000, 3000000, 2], capture=[10000, 2000, 1])
    sample = dict(inner=point, outer=point, pair="long_short")
    return dict(stage="profile", discontinuity=dict(unaligned=data, clock_step_ns=0),
                paired_workers=dict(repeats=[dict(whole=sample)]), packets=packets, capture=dict(missing=384))


def with_timers():
    t = rejected_take()
    absent = dict(offset_ns=2666766, copies=0, previous_copies=1, log_minus_target_ns=-2500000,
                  next_log_minus_target_ns=3666667)
    repeat = dict(offset_ns=5333433, copies=2, previous_copies=0, log_minus_target_ns=1000000,
                  next_log_minus_target_ns=1001000)
    t["driver_deadlines"] = dict(clocks=7, requests=7, profiler_only=0, timer_only=1, duplicate_rows=1,
                                 repeat_groups=1, repeats=[repeat], absent=[absent], overdue=1)
    return t


class RepeatReport(TestCase):
    def test_independent_deadlines_do_not_validate_the_profiler_clock(self):
        t = with_timers()
        t["audio_server_pause"] = dict(offset_ns=2666766, observed_ns=2666667)
        r = audit(t)
        self.assertFalse(r["continuous_clock"])
        w, = r["timer_windows"]
        self.assertEqual(w["copies"], [0, 2])
        self.assertEqual((w["in_pause"], w["overdue"], w["waits"]), (1, 1, "long_short"))
        self.assertEqual(w["xruns"], dict(system=0, microphone=2))
        self.assertEqual(w["exact"], dict(system=0, microphone=None))

    def test_reject_partial_or_displaced_timer_evidence(self):
        for field, value in (("requests", 8), ("repeats", []), ("absent", []), ("overdue", 0),
                             ("duplicate_rows", 2), ("profiler_only", 1)):
            t = with_timers()
            t["driver_deadlines"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                audit(t)
        for field, value in (("offset_ns", 5333434), ("copies", 3), ("previous_copies", 1),
                             ("next_log_minus_target_ns", 999999), ("log_minus_target_ns", 1000001)):
            t = with_timers()
            t["driver_deadlines"]["repeats"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                audit(t)


    def test_partial_and_exact_windows_share_a_single_count(self):
        row, = rejected([dict(stage="complete"), rejected_take()])
        self.assertEqual(row["take"], 2)
        self.assertFalse(row["continuous_clock"])
        self.assertEqual(row["inside"], dict(system=0, microphone=2))
        self.assertEqual(row["groups"], [dict(overlap=dict(system="exact", microphone="partial"),
                                              waits="long_short", rise=dict(system=False, microphone=True), windows=1)])

    def test_unknown_scheduling_is_not_a_short_wait(self):
        t = rejected_take()
        t["paired_workers"]["repeats"][0]["whole"] = None
        self.assertEqual(audit(t)["groups"][0]["waits"], "unknown_unknown")

    def test_never_promote_a_failed_or_incomplete_clock(self):
        with self.assertRaises(ValueError):
            rejected([dict(stage="complete")])
        for field, value in (("omitted_windows", 1), ("repeated_edges", 0), ("observations", 3),
                             ("outside_xruns", dict(system=0, microphone=2))):
            t = rejected_take()
            t["discontinuity"]["unaligned"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                audit(t)

    def test_unverifiable_overlap_or_sample_is_rejected(self):
        for k in range(6):
            t = rejected_take()
            w = t["discontinuity"]["unaligned"]["repeat_details"][0]
            if k == 0:
                w["partial"]["system"] = [0]
            elif k == 1:
                w["exact"]["system"] = -1
            elif k == 2:
                w["steps"][0]["elapsed_ns"] += 1
            elif k == 3:
                t["paired_workers"]["repeats"][0]["whole"]["pair"] = "long_long"
            elif k == 4:
                t["capture"]["missing"] = 0
            else:
                w["steps"][0]["duration"] = 256
            with self.subTest(case=k), self.assertRaises(ValueError):
                audit(t)
