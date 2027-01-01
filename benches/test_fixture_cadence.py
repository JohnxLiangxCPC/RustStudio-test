import unittest

from fixture_cadence import cadence, summarize


def capture():
    t = dict(stage="complete", locks=["system", "microphone"], temporary=dict(switch=[128]*3),
             labelled_switch=True, cycles={}, capture=dict(frames=1800, both=256, system=256, microphone=256),
             fixture_steps={}, source_blocks=dict(mix=[]), rejections={})
    for name in ("system", "microphone"):
        track = t["cycles"][name] = dict(gaps=[], mix_returns=[])
        t["rejections"][name] = dict(omitted=0)
        t["fixture_steps"][name] = dict(edges=[])
        for i, a in enumerate((1000, 10600)):
            end = a+128
            returned = 21+i*75
            track["mix_returns"].append(dict(start=a, end=end, gap=i, last_status="visible"))
            track["gaps"].append(dict(start=a, frames=128, prior_frames=128, shared_frames=128,
                                      aligned=True, returning=returned, before=returned-2, xrun_delta=1, wait_ns=None,
                                      return_window=dict(returning=dict(in_worker=True))))
            t["fixture_steps"][name]["edges"].append(dict(packet=returned, gap=i, offset=128, prior=128,
                width=128, accepted=True, late_frames=0, source_skip=128, wait_ns=None, xrun_delta=1))
            if name == "system":
                t["source_blocks"]["mix"].append(dict(start=a, end=end, gap=i, packet=returned,
                                                       before_delta=0, after_delta=0, source_skip=128))
    return t


def workload(fps):
    t = capture()
    count = (fps or 0)*57
    t.update(extra_encoder=fps is not None, extra_encoder_fps=fps, allowed=4,
             locks=["ruststudio-mic", "ruststudio-system"], player_request="256/48000",
             release=dict(frames=256), files=[{}]*7,
             worker=dict(cycles=21375, periods=[dict(frames=128, cycles=21375)], period_changes=0, xruns=[2, 2]),
             external=f"allowed=4 encoded={count} load_us={count*100}")
    if fps:
        t["priority"] = dict(frames=count, encoder_nice=0, capture_nice=0, encoder_policy="other")
    for name in ("system", "microphone"):
        t["cycles"][name]["worker_xruns"] = 2
        t["rejections"][name]["rows"] = []
    return t


class Comparison(unittest.TestCase):
    def test_distinguish_mix_interval_from_cycle_count(self):
        from fixture_cadence import compare
        takes = [workload(fps) for fps in (30, None, 25)]
        for track in takes[2]["cycles"].values():
            track["gaps"][1].update(returning=97, before=95)
        rows = compare(takes)
        self.assertEqual([r["exact"] for r in rows], [1, 1, 1])
        self.assertEqual([r["exact_with_75_cycles"] for r in rows], [1, 1, 0])
        self.assertEqual([r["encoded"] for r in rows], [1710, 0, 1425])
        self.assertEqual(rows[0]["both_xrun"], 2)
        self.assertNotIn("rows", rows[0])

    def test_do_not_pool_unmatched_settings_or_profiles(self):
        from fixture_cadence import compare
        for change in (dict(allowed=2), dict(node_logs={}), dict(stage="profile"), dict(extra_encoder=False),
                       dict(locks=["system"]), dict(external="allowed=4 encoded=1425 load_us=0"),
                       dict(extra_encoder_fps=30), dict(release=dict(frames=128))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare([workload(None), workload(30), dict(workload(25), **change)])
        with self.assertRaises(ValueError):
            compare([workload(25), workload(None)])
        t = workload(25)
        t["capture"]["both"] += 1
        with self.assertRaisesRegex(ValueError, "joint loss"):
            compare([t, workload(None), workload(30)])


class Cadence(unittest.TestCase):
    def test_prior_eight_positions(self):
        positions = [596696, 606296, 759896, 769496, 779096, 788696, 798296, 817496]
        self.assertEqual(cadence(positions), dict(events=8, intervals=7, exact=5, multiples=7,
                                                  longest=5, most_same_phase=8))

    def test_independent_positions_and_missed_periods(self):
        self.assertEqual(cadence([])["longest"], 0)
        self.assertEqual(cadence([0])["intervals"], 0)
        self.assertEqual(cadence([0, 9601, 19200])["multiples"], 0)
        self.assertEqual(cadence([0, 9601, 19200])["most_same_phase"], 2)
        for rows in ([3, 3], [1, 0], [-1], [False]):
            with self.assertRaises(ValueError):
                cadence(rows)

    def test_shared_on_time_single_packet_only(self):
        self.assertEqual(summarize(capture())["exact"], 1)
        for change in (dict(aligned=False), dict(returning=44, before=42), dict(shared_frames=127),
                       dict(return_window=dict(returning=dict(in_worker=False)))):
            t = capture()
            t["cycles"]["microphone"]["gaps"][0].update(change)
            self.assertEqual(summarize(t)["other_shared_frames"], 128)
        for change in (dict(width=256), dict(accepted=False), dict(late_frames=1), dict(source_skip=None)):
            t = capture()
            t["fixture_steps"]["system"]["edges"][0].update(change)
            self.assertEqual(summarize(t)["events"], 1)
        t = capture()
        t["source_blocks"]["mix"][0]["after_delta"] = 1
        self.assertEqual(summarize(t)["intervals"], 0)

    def test_fail_closed_on_missing_or_changed_evidence(self):
        for change in (dict(stage="profile"), dict(discontinuity={}), dict(locks=[]),
                       dict(temporary=dict(switch=[128, 256, 128]))):
            with self.assertRaises(ValueError):
                summarize(dict(capture(), **change))
        t = capture()
        t["source_blocks"]["mix"][0]["packet"] += 1
        with self.assertRaises(ValueError):
            summarize(t)
        t = capture()
        t["cycles"]["microphone"]["mix_returns"].pop()
        with self.assertRaises(ValueError):
            summarize(t)
