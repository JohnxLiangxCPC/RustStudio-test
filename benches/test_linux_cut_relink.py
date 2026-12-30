"""Only the chosen test links may change across the edited MP4 rotation."""
import math
from pathlib import Path
import unittest

from linux_cut_relink import check_detached, check_replaced, verify
from linux_cut_stop import run


class Relink(unittest.TestCase):
    links = dict(system=dict(FL=10, FR=11), microphone=dict(FL=12, FR=13))

    def test_only_removed_link_serials_may_change(self):
        routes = ("system",)
        replaced = dict(self.links, system=dict(FL=14, FR=15))
        check_replaced(self.links, replaced, routes)
        for bad in (self.links, dict(replaced, system=dict(FL=14, FR=10)),
                    dict(replaced, microphone=dict(FL=16, FR=17))):
            with self.assertRaises(ValueError):
                check_replaced(self.links, bad, routes)

    def test_reject_replaced_node_lingering_link_or_interrupted_peer(self):
        graph = {name: (i, 100+i) for i, name in enumerate(
            ("test-output", "ruststudio-system", "tone-mic", "ruststudio-mic"))}
        nodes = [dict(type="PipeWire:Interface:Node", id=i, info=dict(props={"object.serial": s}))
                 for i, s in graph.values()]

        def link(node, serial):
            return dict(type="PipeWire:Interface:Link", info={"input-node-id": node, "state": "active",
                                                            "props": {"object.serial": serial}})

        objects = nodes + [link(3, 12), link(3, 13)]
        check_detached(objects, graph, self.links, ("system",))
        for bad in (objects[1:], objects[:-1], objects+[link(1, 10)]):
            with self.assertRaises(ValueError):
                check_detached(bad, graph, self.links, ("system",))

    def test_audio_on_both_sides_and_sustained_recovery(self):
        row = dict(captured_frames=63, relink_check=dict(routes=("microphone",)),
                   reported_missing_frames=dict(system=0, microphone=1440),
                   audio_trace=dict(restart=94400, restarts=[46400, 94400],
                                    ranges=[dict(microphone={}, files=[dict(file="00002.mp4", frames=480),
                                                                       dict(file="00003.mp4", frames=960)])]))
        samples = [0.] * (2 * (96000-480))
        for i in range(-480, 6400):
            value = .1 * math.sin(2 * math.pi * 660 * i / 48000)
            if i >= 960:
                value += .1 * math.sin(2 * math.pi * 440 * i / 48000)
            samples.extend([value, value])
        pcm = dict(continuous=samples, independent=samples.copy())
        result = verify(row, pcm)
        self.assertEqual(result["missing_by_file"]["microphone"], [0, 480, 960])
        self.assertEqual(result["recovery_from_cut"]["continuous"]["both"], 960)
        with self.assertRaisesRegex(ValueError, "per-file"):
            verify(dict(row, reported_missing_frames=dict(system=1, microphone=1440)), pcm)
        for offset in (-480, 0, 960):
            broken = samples.copy()
            left = 2*(96000+offset)+1
            broken[left:left+960:2] = [0.] * 480
            with self.assertRaises(ValueError):
                verify(row, dict(pcm, independent=broken))

    def test_requires_second_cut_edits_and_recovery_time(self):
        for cut, delay, edits in ((1, 360, True), (2, 360, False), (2, 299, True)):
            with self.assertRaisesRegex(ValueError, "link trials"):
                run(Path("."), Path("."), "720p30", cut, delay, audio="relink-both", edited=edits)

    def test_flags_follow_the_returning_packet(self):
        from linux_cut_relink import boundaries
        audio = dict(system=dict(gaps=[dict(start=93800)]), microphone=dict(gaps=[]))
        text = ("system gap native: 0 packet 23 driver unknown, available 0 to 1, "
                "discontinuity true to false, reasons header to none, empty none")
        self.assertEqual(boundaries(text, audio)["system"], [dict(start=93800, driver=None, reasons=[])])
        for bad in (text.replace("to false", "to true"), text.replace("0 packet", "1 packet"), ""):
            with self.assertRaises(ValueError):
                boundaries(bad, audio)

    def test_only_unique_paused_returns_get_credit(self):
        from linux_cut_relink import pause_coverage
        audio = dict(system={}, microphone={}, ranges=[
            dict(frames=10, system=dict(gaps=[0])),
            dict(frames=4, system=dict(gaps=[0, 1])),
            dict(frames=3, system=dict(gaps=[]), microphone=dict(gaps=[0]))])
        packets = dict(system=[dict(reasons=["pause"]), dict(reasons=["pause"])],
                       microphone=[dict(reasons=["empty_sized"])])
        line = ("System audio PipeWire stream pauses marked gaps covering 10 of 14 "
                "single-input missing frames. Check input routing and source availability.")
        result = pause_coverage(line, audio, packets)
        self.assertEqual(result["system"]["single-input"], dict(marked=10, total=14))
        self.assertEqual(result["microphone"]["shared"], dict(marked=0, total=3))
        for bad in ("", line.replace("10 of", "14 of"), line+"\n"+line):
            with self.assertRaisesRegex(ValueError, "pause hints"):
                pause_coverage(bad, audio, packets)
        audio["system"]["omitted_gaps"] = 1
        self.assertFalse(pause_coverage("", audio, packets)["system"])

    def test_interruption_must_report_the_forward_clock_guard(self):
        from linux_cut_relink import clock_failure

        message = ("Interrupted deliveries: 60 submitted pictures\n"
                   "PipeWire video and audio clocks outside 200 ms history: "
                   "video PTS 200.021 ms ahead of latest audio")
        self.assertEqual(clock_failure(message, 1), dict(status=1, video_lead_us=200021, submitted=60))
        for text, status in ((message, 0), (message, 2), (message.replace("200.021", "200.000"), 1),
                             (message.replace("ahead of", "behind"), 1), (message+"\n"+message, 1)):
            with self.assertRaises(ValueError):
                clock_failure(text, status)

    def test_repeated_markers_merge_across_classes_and_tie_by_index(self):
        from linux_cut_relink import pause_coverage

        audio = dict(system={}, microphone={}, ranges=[
            dict(frames=8, system=dict(gaps=[2])),
            dict(frames=4, system=dict(gaps=[1]), microphone=dict(gaps=[0])),
            dict(frames=5, system=dict(gaps=[0])),
            dict(frames=3, system=dict(gaps=[0]), microphone=dict(gaps=[1]))])
        packets = dict(system=[dict(reasons=["pause"]), dict(reasons=[]), dict(reasons=["pause"])],
                       microphone=[dict(reasons=[]), dict(reasons=[])])
        summary = "System audio pause markers on 2 distinct timestamp gaps. Largest mix loss 8 frames at gap 0."
        lines = [f"System audio PipeWire stream pauses marked gaps covering {part} missing frames. "
                 "Check input routing and source availability." for part in ("13 of 13 single-input", "3 of 7 shared")]
        text = "\n".join([summary, *lines])
        pause_coverage(text, audio, packets)
        for bad in (text.replace("gap 0.", "gap 2."), text.replace("2 distinct", "3 distinct"), "\n".join(lines)):
            with self.assertRaisesRegex(ValueError, "repeated pause"):
                pause_coverage(bad, audio, packets)

    def test_mixed_interruptions_require_three_independent_recoveries(self):
        from linux_cut_relink import mixed_recovery
        from unittest.mock import patch

        strong = dict(delay=dict(both=0))
        runs = [dict(start=start, end=start+2400, independent=strong, continuous=strong)
                for start in (9000, 54000, 93000)]
        spans = [dict(start=run["start"], frames=2400, system=dict(gaps=[i])) for i, run in enumerate(runs)]
        spans[1]["microphone"] = dict(gaps=[0])
        trace = dict(restarts=[46400, 94400], ranges=spans, recovery=runs)
        packets = dict(system=[dict(reasons=["pause"]), dict(reasons=[]), dict(reasons=["pause"])],
                       microphone=[dict(reasons=[])])
        pcm = dict(independent=[], continuous=[])

        def signals(samples, offsets):
            pair = dict(system="0", microphone="0" if offsets[0] == 54960 else "1")
            return dict(left=pair, right=pair)

        with patch("linux_cut_relink.stereo_windows", side_effect=signals):
            self.assertEqual(len(mixed_recovery(trace, pcm, ("system",), packets)), 3)
            spans[2]["system"]["gaps"] = [0]
            with self.assertRaisesRegex(ValueError, "reused"):
                mixed_recovery(trace, pcm, ("system",), packets)
            spans[2]["system"]["gaps"] = [2]
            packets["system"][1]["reasons"] = ["pause"]
            with self.assertRaisesRegex(ValueError, "link change"):
                mixed_recovery(trace, pcm, ("system",), packets)
            packets["system"][1]["reasons"] = []
            runs[0]["continuous"] = dict(delay=dict(both=None))
            with self.assertRaisesRegex(ValueError, "mixed recovery"):
                mixed_recovery(trace, pcm, ("system",), packets)


class InterruptedBuffers(unittest.TestCase):
    def test_distinguish_holes_from_other_shared_losses(self):
        from linux_cut_relink import buffer_split

        line = "Simultaneous buffer gaps (stereo frames): 4 in published MP4s, 2 outside"
        result = buffer_split([line], [4, 5], [10, 11], [9, 9])
        self.assertEqual(result["holes"], [4, 2])
        self.assertEqual(result["nonholes"], 3)
        for rows in ([], [line, line], [line.replace("4 in", "5 in")],
                     [line.replace("4 in", "3 in")], [line.replace("2 outside", "6 outside")]):
            with self.assertRaises(ValueError):
                buffer_split(rows, [4, 5], [10, 11], [9, 9])

    def test_clip_shared_ranges_at_the_last_confirmed_picture(self):
        from unittest.mock import patch
        from linux_cut_relink import interrupted_buffers

        text = """system mix losses: unavailable
system mix ranges: 1 spans
system mix range: 1100 for 800 frames
microphone mix losses: unavailable
microphone mix ranges: 1 spans
microphone mix range: 1300 for 700 frames
Simultaneous input loss (stereo frames): 300 in published MP4s, 300 outside
Simultaneous buffer gaps (stereo frames): 300 in published MP4s, 300 outside"""
        mix = dict(coverage=dict(mixed_frames=2400, preroll_frames=0),
                   missing={"System": 800, "Microphone": 700, "Both inputs": 600},
                   breakdown=dict(System=dict(holes=800), Microphone=dict(holes=700)))
        with patch("audio_gaps.interrupted_coverage", return_value=mix):
            self.assertEqual(interrupted_buffers(text, 1600)["holes"], [300, 300])
            for saved in (0, 1599, 1601, 2400):
                with self.assertRaises(ValueError):
                    interrupted_buffers(text, saved)

    def test_retained_portions_cross_cut_with_different_endpoints(self):
        from linux_cut_relink import verify_buffer_reads

        text = """system recording loss: busy at 450, 5 expired, 23 hole, 2 pending
system recording refresh: busy 30 missing frames
microphone recording loss: unchecked at 451, 0 expired, 20 hole, 5 pending
microphone recording refresh: unchecked 25 missing frames"""
        traces = dict(system=dict(spans=[dict(start=450, frames=30)]),
                      microphone=dict(spans=[dict(start=451, frames=25)]))
        classes = dict(System=dict(expired=5, holes=23, underrun=2), Microphone=dict(expired=0, holes=20, underrun=5))
        self.assertEqual(verify_buffer_reads(text, traces, classes, 460, [5, 11]), [1, 1])
        from linux_cut_relink import input_buffer_split
        lines = ["System buffer gaps (stereo frames): 5 in published MP4s, 18 outside",
                 "Microphone buffer gaps (stereo frames): 9 in published MP4s, 11 outside"]
        published = input_buffer_split(lines, [23, 20])
        self.assertEqual(verify_buffer_reads(text, traces, classes, 460, [5, 11], published=published), [1, 1])
        self.assertEqual(input_buffer_split(lines[:1], [23, 0])["microphone"], [0, 0])
        for bad in (lines[:1], lines*2, [lines[0].replace("18 outside", "17 outside"), lines[1]]):
            with self.assertRaises(ValueError):
                input_buffer_split(bad, [23, 20])
        published["microphone"] = [8, 12]
        with self.assertRaisesRegex(ValueError, "per-read hole positions"):
            verify_buffer_reads(text, traces, classes, 460, [5, 11], published=published)
        with self.assertRaises(ValueError):
            verify_buffer_reads(text, traces, classes, 460, [6, 10])
        with self.assertRaises(ValueError):
            verify_buffer_reads(text.replace("5 expired, 23", "4 expired, 24"), traces, classes, 460, [5, 11])
