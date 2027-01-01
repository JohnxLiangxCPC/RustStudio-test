"""Raw silence, missing reads and rejected timestamps must not be merged."""
from copy import deepcopy
from unittest import TestCase

from numbered_zero_reads import accepted_runs, capture, longest_received, mix_window, summarize
from worker_trace_pair import NODES

TEXT = """system: 500/500 aligned frames, rejected 0, latest rate unavailable
system clock rejections: 0 retained, 0 omitted, 0 omitted frames
system zero packets: 1 retained, 0 omitted
system zero read: packet 3 pre-gain zeros neither 1, left 2, right 3, both 100, missing 4, unchecked 18
system zero packet: 0 starts 384 for 128 frames, channels 3, clock accepted
system zero cycles: 0 packet 3 cycle 256, previous 128 offset 0, next 384 offset 0
system delivery dispatch: packet 3 prior producer 20 ns, next return 90 ns, next dispatch 100 ns, elapsed 80 ns, CPU 3 ns, runnable wait 40 ns, timeslices 1"""
SIZES = dict(packets=5, min_frames=128, max_frames=128, rejected_frames=0)


def trace():
    records = []
    for i, ns in enumerate((2666667, 5333333, 5333333, 8000000)):
        records.extend([dict(type="info", count=i), dict(type="clock", id=5, nsec=ns, rate="1/48000")])
        for j, node in enumerate(NODES):
            records.append(dict(type="follower", name=node, id=j, xrun_count=int(i >= 2)))
    return records


def sample(text=TEXT, records=None):
    data = dict(channels=[dict(packet=3, left=dict(zeros=128), right=dict(zeros=128))])
    data["zero_reads"] = capture(text, data, SIZES, trace() if records is None else records, 1, 9000000)
    return data


class ZeroReads(TestCase):
    def test_first_longest_fully_observed_stereo_silence(self):
        line = ("\nsystem longest retained stereo silence: packet 3 count 1, start 384 frames 128. "
                "Both channels were zero before gain at every position, with no missing frames.")
        full = TEXT.replace("neither 1, left 2, right 3, both 100, missing 4, unchecked 18",
                            "neither 0, left 0, right 0, both 128, missing 0, unchecked 0")
        self.assertNotIn("longest_received", summarize(sample(full), {}))
        data = sample(full+line)
        self.assertEqual(summarize(data, {})["longest_received"], dict(packet=3, count=1, start=384, frames=128))
        for bad in (TEXT+line, full+line+line, full+line[:-1], full+line.replace("384", "385")):
            with self.assertRaises(ValueError):
                sample(bad)
        for key, value in (("packet", 4), ("count", True), ("start", 0), ("frames", 256)):
            bad = deepcopy(data)
            bad["zero_reads"]["longest_received"][key] = value
            with self.assertRaises(ValueError):
                summarize(bad, {})

    def test_longest_tie_is_in_delivery_order(self):
        runs = [dict(packet=p, start=s, count=n, mask=m, read=dict(both=n*128))
                for p,s,n,m in [(1, 0, 1, 3), (5, 700, 2, 3), (8, 400, 2, 3), (20, 900, 3, 1)]]
        self.assertEqual(longest_received(runs), dict(packet=5, count=2, start=700, frames=256))

    def test_measure_delivery_and_read_independently(self):
        data = sample()
        self.assertEqual(data["zero_reads"]["packets"][0]["xruns"],
                         dict(minimum=0, maximum=1, observations=[1, 2]))
        report = summarize(data, {})
        self.assertEqual(report["counter_edges"], dict(ambiguous=1, wait_short=1))
        self.assertEqual(report["pre_gain"], dict(neither=1, left=2, right=3, both=100, missing=4, unchecked=18))
        records = trace()
        records[-4]["count"] += 1
        data = sample(TEXT.replace(", clock accepted", ""), records)
        self.assertEqual(summarize(data, {})["counter_edges"], dict(unobserved=1, wait_short=1))

    def test_distinguish_unchecked_lead_and_tail_from_missing_mix_frames(self):
        end = 60*48_000
        losses = dict(losses=[dict(start=2, frames=2), dict(start=end-4, frames=4)])
        data = dict(runs=[
            dict(start=-100, count=1, read=dict(missing=2, unchecked=100)),
            dict(start=end-8, count=1, read=dict(missing=1, unchecked=123)),
            dict(start=-640, count=2, read=dict(missing=0, unchecked=256)),
            dict(start=end+1, count=1, read=dict(missing=0, unchecked=128)),
        ])
        self.assertEqual(mix_window(data, losses, 6),
                         dict(before=356, after=248, unchecked_inside=3, loss_overlap=6))
        for i, key, n in [(0, "missing", 3), (0, "unchecked", 99), (1, "unchecked", 122)]:
            bad = deepcopy(data)
            bad["runs"][i]["read"][key] = n
            with self.assertRaises(ValueError):
                mix_window(bad, losses, 6)
        with self.assertRaises(ValueError):
            mix_window(data, losses, 7)
        with self.assertRaises(ValueError):
            mix_window(data, dict(losses=losses["losses"][::-1]), 6)

    def test_rejection_has_no_read_and_requires_both_transition_clocks(self):
        text = TEXT.replace("rejected 0", "rejected 1").replace("0 retained", "1 retained")
        text = text.replace("clock accepted", "clock rejected")
        line = next(s for s in text.splitlines() if "zero read:" in s)
        text = text.replace(line, "system clock rejection: packet 3 starts 384 for 128 frames, "
                            "cycle 256, steps start 128 cycle 128, reasons none, empty none")
        sizes = dict(SIZES, rejected_frames=128)
        data = dict(channels=[dict(packet=3, left=dict(zeros=128), right=dict(zeros=128))])
        data["zero_reads"] = capture(text, data, sizes, trace(), 1, 9000000)
        row = dict(start=384, frames=128, start_step=128, cycle_step=128)
        result = summarize(data, {3: row})
        self.assertEqual((result["raw"], result["rejected"], result["pre_gain"]), (1, 1, {}))
        for key in row:
            with self.assertRaises(ValueError):
                summarize(data, {3: dict(row, **{key: 0})})
        for old in ("cycle 256,", "start 128", "cycle 128,"):
            with self.assertRaises(ValueError):
                capture(text.replace(old, old.replace("2", "3")), data, sizes, trace(), 1, 9000000)

    def test_join_only_accepted_contiguous_same_mask_deliveries(self):
        rows = [dict(packet=i, mask=mask, start=start, rejected=i==2)
                for i, (mask, start) in enumerate([(3, 0), (3, 128), (3, 256), (3, 384),
                                                  (2, 512), (2, 768)])]
        self.assertEqual([(r["packet"], r["count"]) for r in accepted_runs(rows)],
                         [(0, 2), (3, 1), (4, 1), (5, 1)])

    def test_reject_mismatched_channel_and_read_history(self):
        for a, b in (("channels 3", "channels 2"), ("packet 3 cycle", "packet 4 cycle"),
                     ("128 frames", "129 frames"), ("clock accepted", "clock rejected"),
                     ("unchecked 18", "unchecked 17"), ("packet 3 pre-gain", "packet 2 pre-gain")):
            with self.assertRaises(ValueError):
                sample(TEXT.replace(a,b))
        data = sample()
        for key, value in (("rejected", True), ("mask", 1), ("packet", True), ("cycle_step", 0)):
            bad = deepcopy(data)
            bad["zero_reads"]["packets"][0][key] = value
            with self.assertRaises(ValueError):
                summarize(bad, {})
        data["zero_reads"]["runs"][0]["read"]["both"] = 99
        with self.assertRaises(ValueError):
            summarize(data, {})
