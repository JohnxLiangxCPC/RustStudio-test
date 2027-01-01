"""Raw silence, missing reads and rejected timestamps must not be merged."""
from copy import deepcopy
from unittest import TestCase

from numbered_zero_reads import accepted_runs, capture, summarize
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
    def test_measure_delivery_and_read_independently(self):
        data = sample()
        self.assertEqual(data["zero_reads"]["packets"][0]["xruns"],
                         dict(minimum=0, maximum=1, observations=[1, 2]))
        report = summarize(data, set())
        self.assertEqual(report["counter_edges"], dict(ambiguous=1, wait_short=1))
        self.assertEqual(report["pre_gain"], dict(neither=1, left=2, right=3, both=100, missing=4, unchecked=18))
        records = trace()
        records[-4]["count"] += 1
        data = sample(TEXT.replace(", clock accepted", ""), records)
        self.assertEqual(summarize(data, set())["counter_edges"], dict(unobserved=1, wait_short=1))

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
                summarize(bad, set())
        data["zero_reads"]["runs"][0]["read"]["both"] = 99
        with self.assertRaises(ValueError):
            summarize(data, set())
