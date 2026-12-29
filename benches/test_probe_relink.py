import unittest

from probe_relink import check_gap_timing, trace_intervals


def edge(index, dequeue, delivery, frames=480):
    # Use different hold, producer and consumer times before and after the gap.
    after = dequeue - 100
    receive = delivery - after + 4_000_000 + 250 - 300 - 400
    return (f"system gap buffer: {index} prior {frames} frames held 100 ns, "
            f"next dequeue {after} ns after return\n"
            f"system gap handoff: {index} prior producer 250 ns consumer 4000000 ns, "
            f"next held 300 ns producer 400 ns consumer {receive} ns\n")


class IntervalTests(unittest.TestCase):
    def test_rounded_threshold_and_all_classes(self):
        limit = 12_666_667  # 512 frames rounded up, plus 2 ms
        trace = "".join(edge(i, limit + a, limit + b, 512)
                        for i, (a, b) in enumerate([(1, 0), (0, 1), (1, 1), (0, 0)]))
        counts, samples = trace_intervals(trace, "system", 4)
        self.assertEqual(counts, [1, 1, 1, 1])
        self.assertEqual(samples[1], [512, limit, limit + 1])

    def test_marginals_cannot_identify_paired_delay(self):
        text = ("system gap trace: 2 intervals, 0 omitted\n"
                "system dequeue: 1 late intervals, 1 with timestamp gaps, max excess 3000 us\n"
                "system delivery: 1 late intervals, 1 with timestamp gaps, max excess 3000 us\n")
        advice = ("System audio timestamp gaps (2) with late intervals at dequeue only (0), "
                  "delivery only (0), both (1) or neither (1). Check PipeWire callback scheduling.")
        prompt, late = 12_000_000, 13_000_000
        paired = edge(0, late, late) + edge(1, prompt, prompt)
        split = edge(0, late, prompt) + edge(1, prompt, late)
        check_gap_timing(text + paired, advice, "system", "System audio", dict(jumps=2), 480)
        with self.assertRaisesRegex(ValueError, "individual gap intervals"):
            check_gap_timing(text + split, advice, "system", "System audio", dict(jumps=2), 480)

    def test_missing_invalid_and_misaligned_records(self):
        valid = edge(0, 12_000_000, 12_000_000)
        for bad in ("", valid * 2, valid.replace("handoff: 0", "handoff: 1"),
                    valid.replace("480 frames", "0 frames"), valid.replace("4000000 ns", "40000000 ns")):
            with self.assertRaises(ValueError):
                trace_intervals(bad, "system", 1)
