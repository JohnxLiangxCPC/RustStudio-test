"""Guard timing and partial overlaps across playback changes."""
from unittest import TestCase
from unittest.mock import patch

from full_hd_player import INPUTS, schedule_report, transition_audio


class TemporaryPlayback(TestCase):
    def test_worker_samples_conserve_all_counters_across_transition_edges(self):
        points = [(t, t+1, (t, t*2, t*3)) for t in (10, 20, 30, 70, 80, 100)]
        rows = schedule_report(points)
        self.assertEqual([r["phase"] for r in rows], ["before", "join", "during", "leave", "after"])
        self.assertEqual([r["wait_ns"] for r in rows], [20, 20, 80, 20, 40])
        self.assertEqual(sum(r["slices"] for r in rows), 270)
        early = schedule_report(points, player_first=True)
        self.assertEqual([r["phase"] for r in early], ["before", "leave", "during", "join", "after"])
        self.assertEqual([r["wait_ns"] for r in early], [20, 20, 80, 20, 40])
        for bad in (points[:-1], list(reversed(points))):
            with self.assertRaises(ValueError):
                schedule_report(bad)

    def test_join_rejections_by_raw_packet_index(self):
        from full_hd_player import verify_admission
        head = ("system: aligned, resyncs 0, rejected 1, latest rate unavailable\n"
                "system input: 3 packets, forward gaps 0, widest 0 frames\n"
                "system packet sizes: 1024 raw frames, 256 rejected frames, min 256, max 512, 1 changes\n"
                "system size changes: 1 retained, 0 omitted\n"
                "system size change: packet 1 starts 0, 512 to 256 frames, offset -512, cycle 0, wait 0 ns\n"
                "system size clock: packet 1 rejected, marked false, corrected offset -512\n")
        edge = dict(packet=1, size=256, start=0, offset=-512, wait_ns=0,
                    clock="rejected", marked=False, corrected=-512)
        sizes = dict(packets=3, raw=1024, rejected_frames=256, min_frames=256, max_frames=512)
        details = ("system clock rejections: 1 retained, 0 omitted, 0 omitted frames\n"
                   "system clock rejection: packet 1 starts 0 for 256 frames, cycle 0, "
                   "steps start 0 cycle 0, reasons none, empty none\n")
        verify_admission(head+details, "system", sizes, [edge])
        self.assertEqual(edge["rejection"], "matched")
        for a, b in (("starts 0", "starts 2"), ("steps start 0", "steps start 2"),
                     ("for 256", "for 512"), ("packet 1", "packet 2"), ("cycle 0,", "cycle 1,")):
            with self.subTest(a=a), self.assertRaises(ValueError):
                verify_admission(head+details.replace(a, b), "system", sizes, [edge])

        # First packet accepted, 64 repeats retained, one omitted at the
        # switch, then a final accepted packet of the shorter length.
        header = (head.replace("rejected 1,", "rejected 65,").replace("3 packets", "67 packets")
                  .replace("1024 raw frames, 256 rejected", "33792 raw frames, 33024 rejected")
                  .replace("packet 1 ", "packet 65 "))
        header += "system clock rejections: 64 retained, 1 omitted, 256 omitted frames\n"
        for i in range(1, 65):
            header += (f"system clock rejection: packet {i} starts 0 for 512 frames, cycle 0, "
                       "steps start 0 cycle 0, reasons none, empty none\n")
        edge["packet"] = 65
        verify_admission(header, "system", dict(sizes, packets=67, raw=33792, rejected_frames=33024), [edge])
        self.assertEqual(edge["rejection"], "unknown")

    def test_each_input_has_its_own_packet_position(self):
        report = {key: dict(boundaries=[dict(startup=True), dict(start=5000+i*10)])
                  for i, key in enumerate(INPUTS)}
        tracks = dict(system=dict(losses=[dict(start=195, frames=20)]),
                      microphone=dict(losses=[dict(start=9800, frames=40)]))
        with patch("full_hd_player.stereo_windows", side_effect=lambda p, offsets: list(offsets)):
            transition_audio(report, None, tracks, 10000)
            a, b = [report[k]["boundaries"][1] for k in INPUTS]
            self.assertEqual(a["missing"], dict(system=15, microphone=0))
            self.assertEqual(b["missing"], dict(system=5, microphone=10))
            self.assertEqual((a["tones"][0], b["tones"][-1]), (200, 9330))
            self.assertNotIn("tones", report["system"]["boundaries"][0])
            with self.assertRaises(ValueError):
                transition_audio(report, None, tracks, 9809)
