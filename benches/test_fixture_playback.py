from unittest import TestCase

from fixture_playback import attach, changes, reconstruct
from numbered_route import ROLES
from test_numbered_timing import profile
from worker_trace_pair import _counter_rows


SIZES = dict(packets=9, min_frames=128, max_frames=128, size_changes=0, raw=1152, rejected_frames=0)
TEXT = """system: 1152/1152 aligned frames, rejected 0, latest rate unavailable
system clock rejections: 0 retained, 0 omitted, 0 omitted frames
system fixture steps: 2 runs, 0 packets omitted
system fixture step: 1 128 - 0 0 0 0 0
system fixture step: 8 128 128 128 128 0 0 0
system zero packets: 1 retained, 0 omitted
system zero packet: 0 starts 128 for 128 frames, channels 3
system zero cycles: 0 packet 2 cycle 256, previous 128 offset 0, next 384 offset 0
system control pairs: 1 retained, 0 omitted
system control pair: packet 8 starts 896 for 128 frames, cycles 896 to 1024
system labelled blocks: 9 packets, 0 unsupported, 3 runs, 0 blocks omitted
system labelled block: 128 2 0
system labelled block: 128 1 zero
system labelled block: 128 6 256
system size changes: 0 retained, 0 omitted
system gap trace: 0 intervals, 0 omitted"""


def counters(records):
    return _counter_rows(records, 0, 10**8, allow_equal=True, nodes=ROLES.values())


class Playback(TestCase):
    def test_silence_with_qualified_wakes_and_neighbors(self):
        records = profile()
        worker = dict(xruns=dict(playback=1))
        attach(worker, counters(records), records, TEXT, SIZES)
        self.assertEqual(worker["playback"]["counts"], dict(stereo=1))
        row, = worker["playback"]["events"]
        self.assertEqual(row["previous"][0]["label"], 128)
        self.assertEqual(row["following"][0]["label"], 256)
        self.assertEqual(row["wakes"][1]["playback"]["wake_ns"], 50)
        self.assertEqual(row["wakes"][1]["system"]["work_ns"], 30)

    def test_reference_disagreements(self):
        for changed in (TEXT.replace("896 to", "897 to"), TEXT.replace("starts 896", "starts 895"),
                        TEXT.replace("1 zero", "1 unknown"), TEXT.replace("channels 3", "channels 1"),
                        TEXT.replace("8 128 128 128", "8 128 128 129")):
            with self.assertRaises(ValueError):
                reconstruct(changed, SIZES)

    def test_duplicated_ticks_and_multiple_deliveries(self):
        packets = reconstruct(TEXT, SIZES)
        row, = changes(counters(profile((0, 1, 2, 2, 3))), packets)
        self.assertEqual((row["kind"], row["observations"]), ("ambiguous", 2))
        packets[256].append(packets[128][0])
        self.assertEqual(changes(counters(profile()), packets)[0]["kind"], "ambiguous")

    def test_nonzero_never_implies_admission(self):
        packets = reconstruct(TEXT, SIZES)
        items = counters(profile((0, 1, 3, 4)))
        self.assertEqual(changes(items, packets)[0]["kind"], "labelled")
        packets[384][0]["rejected"] = True
        self.assertEqual(changes(items, packets)[0]["kind"], "rejected")
        del packets[384]
        self.assertEqual(changes(items, packets)[0]["kind"], "no_delivery")

    def test_multiple_increments_and_missing_next_wake(self):
        records = profile((0, 1, 2))
        player = [s for s in records if s.get("name") == "pw-play"]
        player[-1]["xrun_count"] = 3
        worker = dict(xruns=dict(playback=3))
        attach(worker, counters(records), records, TEXT, SIZES)
        self.assertEqual(worker["playback"]["counts"], dict(stereo=3))
        self.assertIsNone(worker["playback"]["events"][0]["wakes"][-1])
        with self.assertRaises(ValueError):
            attach(dict(xruns=dict(playback=2)), counters(records), records, TEXT, SIZES)

    def test_without_silence_or_gaps(self):
        text = TEXT[:TEXT.index("system zero packets")]+"system zero packets: 0 retained, 0 omitted\n"
        text += TEXT[TEXT.index("system control pairs"):].replace("1 zero", "1 4096")
        self.assertEqual(reconstruct(text, SIZES)[256][0]["label"], 4096)
