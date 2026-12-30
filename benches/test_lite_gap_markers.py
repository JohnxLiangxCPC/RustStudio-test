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
            for old in (dict(graph, pause_marked=0), {k: v for k, v in graph.items() if k != "pause_marked"}):
                row = input_delivery_rows(dict(track, graph=old), "Microphone", text, prefix)[0]
                self.assertNotIn("stream pause", row)
