import unittest

from full_hd_pairs import gap_widths, raw_gap_waits, ready_pairs


def pair_log(name, gaps, gap_detail=None):
    zero = "with positive results 0, polls 0, max result 0, elapsed 0 ns, CPU 0 ns, peak pair 0 ns"
    detail = gap_detail or f"measured 0, {zero}"
    return (f"\n{name} input: {5+gaps} packets, forward gaps {gaps}, widest 480 frames\n"
            f"{name} ready pairs: contiguous total 3, measured 2, with positive results 2, polls 3, "
            f"max result 1, elapsed 13 ns, CPU 3 ns, peak pair 7 ns\n"
            f"{name} ready pairs: gap total {gaps}, {detail}\n"
            f"{name} ready pairs: other total 1, measured 1, {zero}\n")


class PairChecks(unittest.TestCase):
    def test_raw_gap_waits_rebuild_counts_and_frames_before_mixing(self):
        rows = [(128, 128, 2666666), (128, 512, 2666667), (480, 128, 10000000),
                (480, 960, None), (128, 256, 0)]
        gaps = [dict(prior_frames=p, frames=f, wait_ns=w) for p, f, w in rows]
        line = ("system raw gap runnable wait: below prior duration 2 gaps 384 frames, "
                "at least prior duration 2 gaps 640 frames, unavailable 1 gaps 960 frames")
        report = raw_gap_waits(line, "system", gaps)
        self.assertEqual(report["reached"], dict(gaps=2, frames=640))
        self.assertEqual(report["unavailable"], dict(gaps=1, frames=960))
        self.assertIsNone(raw_gap_waits(line, "microphone", []))
        for bad in ("", line+"\n"+line, line.replace("640", "641"), line.replace("1 gaps", "0 gaps")):
            with self.assertRaises(ValueError):
                raw_gap_waits(bad, "system", gaps)
        with self.assertRaises(ValueError):
            raw_gap_waits(line, "system", [])
        for invalid in (False, -1, 2**64):
            with self.assertRaisesRegex(ValueError, "invalid raw gap runnable wait"):
                raw_gap_waits(line, "system", [dict(gaps[0], wait_ns=invalid)])

    def test_gap_summary_counts_pairs_separately_from_positive_polls(self):
        def gap(work):
            return dict(dispatch=dict(earlier=work))

        def positive(count, result, wall, cpu):
            return gap(dict(other=dict(ready=dict(count=count, max_result=result, wall_ns=wall, cpu_ns=cpu))))

        gaps = [gap(None), gap({}), positive(2, 3, 20, 12), positive(1, 1, 10, 4)]
        text = pair_log("system", 4, "measured 3, with positive results 2, polls 3, max result 3, "
                        "elapsed 30 ns, CPU 16 ns, peak pair 20 ns")
        data = ready_pairs(text, "system", gaps)
        self.assertEqual(data["gap"]["measured"], 3)
        self.assertEqual(data["gap"]["positive"], 2)
        for old, new in [("measured 3", "measured 4"), ("result 3,", "result 2,"),
                         ("peak pair 20", "peak pair 19"), ("CPU 16", "CPU 15")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                ready_pairs(text.replace(old, new), "system", gaps)

    def test_runnable_pairs_use_all_packets_and_match_the_untruncated_gap_summary(self):
        template = "system pair runnable wait: {} below prior duration {}, at least prior duration {}, unavailable {}\n"
        raw = ("system raw gap runnable wait: below prior duration 1 gaps 128 frames, "
               "at least prior duration 2 gaps 256 frames, unavailable 0 gaps 0 frames\n")
        cont = template.format("contiguous", 2, 1, 0)
        other = template.format("other", 0, 0, 1)
        gap = template.format("gap", 1, 2, 0)
        text = pair_log("system", 3) + cont + gap + other + raw
        rows = [dict(dispatch=dict(earlier=None))]
        data = ready_pairs(text, "system", rows, omitted=2)
        self.assertEqual(data["gap"]["runnable"], dict(below=1, reached=2, unavailable=0))
        self.assertEqual(data["gap"]["measured"], 0)
        self.assertEqual(data["other"]["runnable"]["unavailable"], 1)
        for bad in (text+cont, text.replace(other, ""), text.replace(raw, ""), text+raw,
                    text.replace(gap, template.format("gap", 2, 1, 0)),
                    text.replace(cont, template.format("contiguous", 1, 1, 0))):
            with self.assertRaises(ValueError):
                ready_pairs(bad, "system", rows, omitted=2)
        empty = pair_log("system", 0) + cont + template.format("gap", 0, 0, 0) + other
        self.assertEqual(ready_pairs(empty, "system", [])["contiguous"]["runnable"]["below"], 2)
        with self.assertRaises(ValueError):
            ready_pairs(empty+raw, "system", [])

    def test_single_ready_waits_exclude_mixed_iterations_and_reconcile_hidden_pairs(self):
        def gap(ns, extra=False):
            other = dict(count=1, ready=dict(count=1, max_result=1, wall_ns=3000000, cpu_ns=0, wait_ns=ns))
            work = dict(other=other)
            if extra:
                work["callback"] = dict(count=1)
            return dict(prior_frames=128, dispatch=dict(earlier=work))

        pairs = pair_log("system", 5, "measured 5, with positive results 5, polls 5, max result 1, "
                         "elapsed 15000000 ns, CPU 0 ns, peak pair 3000000 ns")
        template = "system single ready wait: {} below prior duration {}, at least prior duration {}, unavailable {}\n"
        text = (pairs + template.format("contiguous", 1, 0, 0) + template.format("gap", 2, 1, 1)
                + template.format("other", 0, 0, 0))
        rows = [gap(2666666), gap(2666667), gap(None), gap(2700000, True)]
        value = ready_pairs(text, "system", rows, omitted=1)
        self.assertEqual(value["gap"]["single"], dict(below=2, reached=1, unavailable=1))
        self.assertEqual(ready_pairs(text, "system", rows+[gap(0)]), value)
        for bad in (text.replace("gap below prior duration 2", "gap below prior duration 3"),
                    text.replace("contiguous below prior duration 1", "contiguous below prior duration 3"),
                    text.replace("unavailable 1", "unavailable 0"), text+template.format("other", 0, 0, 0)):
            with self.assertRaises(ValueError):
                ready_pairs(bad, "system", rows, omitted=1)
        with self.assertRaises(ValueError):
            ready_pairs(text, "system", rows+[gap(2666667)])

    def test_bad_packet_counts_and_impossible_control_totals(self):
        text = pair_log("system", 0)
        self.assertEqual(ready_pairs(text, "system", [])["contiguous"]["polls"], 3)
        for old, new in [("5 packets", "6 packets"), ("measured 2", "measured 1"),
                         ("polls 3", "polls 1"), ("max result 1", "max result 0"),
                         ("elapsed 13", "elapsed 15"), ("CPU 3", "CPU 14"),
                         ("other total", "gap total"), ("peak pair 0", "peak pair 1")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                ready_pairs(text.replace(old, new), "system", [])
        for bad in ("", text+text):
            with self.assertRaises(ValueError):
                ready_pairs(bad, "system", [])

    def test_widths_require_one_summary_and_use_each_prior_length(self):
        gaps = [dict(prior_frames=n, frames=w) for n, w in [(128, 128), (256, 512), (512, 128), (256, 257)]]
        line = "system gap widths: prior packet 128 to 512 frames, one length 1, multiple lengths 1, other 2"
        self.assertEqual(gap_widths(line, "system", gaps),
                         dict(minimum_prior_frames=128, maximum_prior_frames=512, one=1, multiple=1, other=2))
        self.assertIsNone(gap_widths(line, "microphone", []))
        for bad in ("", line+"\n"+line, line.replace("512", "256"), line.replace("other 2", "other 1")):
            with self.assertRaises(ValueError):
                gap_widths(bad, "system", gaps)
        with self.assertRaises(ValueError):
            gap_widths(line, "system", [])
        for prior, width in [(0, 128), (128, 96), (False, 160), (128, 2**64)]:
            with self.assertRaisesRegex(ValueError, "invalid packet"):
                gap_widths(line, "system", [dict(prior_frames=prior, frames=width)])
