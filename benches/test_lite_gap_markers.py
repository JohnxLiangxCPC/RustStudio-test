import unittest

from pipewire_audio import graph_markers
from pipewire_av import input_delivery_rows


class LiteGapMarkers(unittest.TestCase):
    def setUp(self):
        self.text = """microphone gap markers: 1 of 3 forward gaps without a discontinuity flag
microphone pause markers: 2 of 3 forward gaps with a stream pause
microphone empty markers: 1 of 3 forward gaps with an EMPTY chunk
microphone raw gap stream pauses: 2 of 3 gaps"""

    def test_pause_and_empty_can_overlap(self):
        counts = graph_markers(self.text, "microphone", 3)
        self.assertEqual(counts, dict(unmarked=1, pause_marked=2, empty_marked=1))
        self.assertEqual(graph_markers(self.text.rsplit("\n", 1)[0], "microphone", 3), counts)

    def test_zero_and_old_reports(self):
        self.assertEqual(graph_markers("", "system", 0), {})
        self.assertEqual(graph_markers(self.text.splitlines()[0], "microphone", 3), dict(unmarked=1))
        no_pause = self.text.replace("2 of 3", "0 of 3")
        self.assertEqual(graph_markers(no_pause, "microphone", 3)["pause_marked"], 0)

    def test_missing_duplicate_unmarked_or_conflicting_totals(self):
        for invalid in (self.text+"\n"+self.text.splitlines()[1], self.text.replace("1 of 3", "2 of 3", 1),
                        self.text.replace("2 of 3 gaps", "1 of 3 gaps"), self.text.split("\n", 1)[1],
                        self.text.replace("2 of 3 forward", "2 of 4 forward"),
                        self.text.replace("microphone pause", "system pause")):
            with self.assertRaises(ValueError):
                graph_markers(invalid, "microphone", 3)

    def test_returning_zero_frames_are_separate_from_the_empty_gap(self):
        row = "\nmicrophone all-zero returns: 1 of 1 EMPTY-marked gaps, 128 raw frames before clock acceptance"
        def parse(text):
            return graph_markers(text, "microphone", 3)
        self.assertNotIn("empty_zero_returns", parse(self.text))
        self.assertEqual(parse(self.text+row)["empty_zero_returns"], dict(packets=1, frames=128))
        zero = row.replace("1 of", "0 of").replace(", 128", ", 0")
        self.assertEqual(parse(self.text+zero)["empty_zero_returns"], dict(packets=0, frames=0))
        for invalid in (row+row, row.replace("1 of", "2 of"), row.replace("of 1", "of 2"),
                        row.replace("128", "0"), row.replace("128", "9601"),
                        row.replace("1 of", "0 of"), row.replace("raw", "mixed")):
            with self.assertRaises(ValueError):
                parse(self.text+invalid)

    def test_first_zero_return_read_requires_one_possible_packet(self):
        header = "\nmicrophone all-zero returns: 1 of 1 EMPTY-marked gaps, 128 raw frames before clock acceptance"
        read = "\nmicrophone first zero return positions: before gain 80 zero, 16 with signal, 8 missing, 24 unchecked"
        def parse(text):
            return graph_markers(self.text+text, "microphone", 3)
        self.assertNotIn("first_empty_zero_read", parse(header))
        clock = "\nmicrophone zero return clock: accepted"
        self.assertEqual(parse(header+read+clock)["first_empty_zero_clock"], "accepted")
        for bad in (header+clock, header+read+clock+clock, header+read+clock.replace("accepted", "pending")):
            with self.assertRaises(ValueError):
                parse(bad)
        self.assertEqual(parse(header+read)["first_empty_zero_read"],
                         dict(zero=80, signal=16, missing=8, unchecked=24))
        for bad in (read, header+read+read, header+read.replace("80", "81"), header+read.replace("80", "79"),
                    header+read.replace("missing", "zero"), header.replace("1 of", "0 of").replace("128", "0")+read):
            with self.assertRaises(ValueError):
                parse(bad)
        two = self.text.replace("1 of 3 forward gaps with an EMPTY", "2 of 3 forward gaps with an EMPTY")
        two += header.replace("1 of 1", "2 of 2")
        with self.assertRaises(ValueError):
            graph_markers(two+read, "microphone", 3)
        graph_markers(two.replace("128", "129")+read, "microphone", 3)

    def test_archived_and_saved_clipboard_rows(self):
        graph = dict(driver_matches=3, unmapped_gaps=0, **graph_markers(self.text, "microphone", 3))
        dequeue = dict(late_intervals=3, late_with_gap=3, max_excess_us=9500,
                       max_handoff_us=50, backlog_packets=0, peak_buffers=0)
        track = dict(graph=graph, input_packets=20, timestamp_gaps=3, widest_jump=480,
                     late_with_gap=3, dequeue=dequeue)
        for prefix in ("Lite copied", "Lite archived"):
            text = (prefix + " Timestamp gaps by late interval  ·  Microphone  ·  "
                    "0 at dequeue only, 0 at mixer delivery only, 3 at both, 0 at neither (over 2 ms late)")
            row = input_delivery_rows(track, "Microphone", text, prefix)[0]
            self.assertTrue(row.endswith("1 without a discontinuity flag  ·  2 with a PipeWire stream pause"
                                         "  ·  1 with a PipeWire EMPTY flag"))
            self.assertNotIn("stream pause", input_delivery_rows(track, "Microphone", text, prefix, legacy=True)[0])
            for count in (0, 1):
                measured = dict(graph, empty_zero_returns=dict(packets=count, frames=count*128))
                for legacy in (True, False):
                    row = input_delivery_rows(dict(track, graph=measured), "Microphone", text, prefix,
                                              legacy=legacy)[0]
                    self.assertEqual("entirely zero after 1 of 1 EMPTY-marked gaps (128 raw frames" in row,
                                     bool(count) and not legacy)
            for old in (dict(graph, pause_marked=0), {k: v for k, v in graph.items() if k != "pause_marked"}):
                row = input_delivery_rows(dict(track, graph=old), "Microphone", text, prefix)[0]
                self.assertNotIn("stream pause", row)
