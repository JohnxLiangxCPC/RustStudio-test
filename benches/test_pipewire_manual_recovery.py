import unittest
from unittest.mock import patch

import pipewire_manual_recovery as manual


class Recovery(unittest.TestCase):
    def test_one_sustained_repeat_is_one_run(self):
        row = "Picture cadence  ·  1 new selection in 90 submitted frames (0.33/s at 30 fps)  ·  Repeat runs 1"
        mix = dict(retry_frames=90, repeats=89)
        self.assertEqual(manual.picture_cadence(row, mix), dict(new_selections=1, runs=1, spacing=None))
        for suffix in (", starts 6 frames apart", "0"):
            with self.assertRaises(ValueError):
                manual.picture_cadence(row+suffix, mix)

    def test_reported_picture_spacing_and_selection_rate(self):
        row = ("Picture cadence  ·  75 new selections in 90 submitted frames "
               "(25.00/s at 30 fps)  ·  Repeat runs 15, starts 6 frames apart")
        mix = dict(retry_frames=90, repeats=15)
        self.assertEqual(manual.picture_cadence(row, mix), dict(new_selections=75, runs=15, spacing=[6, 6]))
        self.assertEqual(manual.picture_cadence(row.replace("6 frames", "5–7 frames"), mix)["spacing"], [5, 7])
        for bad in ("", row+"\n"+row, row.replace("25.00", "30.00"), row.replace("15,", "16,"),
                    row.replace("6 frames", "7 frames"), row.replace("6 frames", "5–5 frames")):
            with self.assertRaises(ValueError):
                manual.picture_cadence(bad, mix)
        self.assertIsNone(manual.picture_cadence("", dict(retry_frames=90, repeats=0)))

    def test_first_publication_brackets_file_probes(self):
        def wait(check):
            for _ in range(3):
                if found := check():
                    return found
            self.fail("publication not observed")

        with patch.object(manual, "monotonic_ns", side_effect=[53, 57, 61, 66]):
            bounds = manual.first_publication(wait, iter([False, False, True]).__next__, 40)
        self.assertEqual(bounds, (57, 66))
        self.assertEqual(manual.recovery_times(10, 13, 30, 40, 51, bounds), dict(
            command_ns=3, exit_observed_ns=17, verification_ns=10, launch_and_link_ns=11,
            from_launch_ns=[17, 26], from_command_end_ns=[44, 53]))

    def test_already_visible_at_first_probe_keeps_launch_as_lower_bound(self):
        with patch.object(manual, "monotonic_ns", side_effect=[60, 67]):
            bounds = manual.first_publication(lambda check: check(), lambda: True, 40)
        self.assertEqual(manual.recovery_times(5, 9, 21, 40, 55, bounds)["from_launch_ns"], [0, 27])
        for bad in [(39, 56), (60, 57), (41, 50)]:
            with self.assertRaises(ValueError):
                manual.recovery_times(5, 9, 21, 40, 55, bad)

    def setUp(self):
        self.graph = {k: (i, i+20) for i, k in enumerate((*manual.SOURCES, *manual.NODES, "pw-play"), 1)}
        self.objects = [{"id": n, "type": "PipeWire:Interface:Node",
                         "info": {"props": {"node.name": key, "object.serial": s, "client.id": 17}}}
                        for key, (n, s) in self.graph.items()]
        for n in (1, 2, 1, 2):
            self.objects.append({"type": "PipeWire:Interface:Link",
                                 "info": {"state": "active", "output-node-id": n, "input-node-id": n+2}})

    def test_client_requires_two_live_routes_and_same_owner(self):
        self.assertEqual(manual.active_client(self.objects, self.graph), 17)
        with self.assertRaises(ValueError):
            manual.active_client(self.objects[:-1], self.graph)
        self.objects[3]["info"]["props"]["client.id"] += 1
        with self.assertRaises(ValueError):
            manual.active_client(self.objects, self.graph)

    def test_reused_id_and_ambiguous_source(self):
        with self.assertRaises(ValueError):
            manual.active_client(self.objects+[self.objects[1]], self.graph)
        self.graph["tone-mic"] = (2, 99)
        with self.assertRaises(ValueError):
            manual.active_client(self.objects, self.graph)

    def test_reacquire_preserves_sources_only(self):
        new = self.graph | dict(zip(manual.NODES, ((3, 50), (4, 51))))
        manual.verify_fresh(self.graph, new, 11, 12)
        with self.assertRaises(ValueError):
            manual.verify_fresh(self.graph, new, 11, 11)
        for k in self.graph:
            stale = self.graph[k] if k in manual.NODES else (1, 90)
            with self.assertRaises(ValueError):
                manual.verify_fresh(self.graph, new | {k: stale}, 11, 12)

    def test_failure_must_be_terminal_and_offer_manual_restart(self):
        message = "\n".join(["Retry requires the original PipeWire microphone.", manual.REASON, manual.ADVICE])
        manual.check_failure(1, message)
        for code, text in ((0, message), (1, message+"\nRetry after 61 frames"),
                           (1, message+"\n"+manual.REASON), (1, message.replace(manual.ADVICE, ""))):
            with self.assertRaises(ValueError):
                manual.check_failure(code, text)

    def test_edges_are_mix_relative_and_exclude_tail(self):
        frames = 94400
        with patch.object(manual, "stereo_windows", side_effect=lambda samples, offsets, **kw: list(offsets)):
            result = manual.edges([0.] * (2*96256), frames)
            self.assertEqual(result["first"], list(range(0, 4800, 480)))
            self.assertEqual(result["last"], list(range(89600, 94400, 480)))
            with self.assertRaises(ValueError):
                manual.edges([0.] * (2*95999), frames)

    def test_only_the_pinned_retry_can_refuse_the_new_source(self):
        from test_pipewire_retry_recording import output
        log = output(30).split("Playout start:")[0]+manual.REMOVED+"\n"+manual.RESELECT
        self.assertEqual(manual.check_refusal(1, log), dict(submitted=31, saved=29, remaining=3))
        for case in (log.replace(manual.REMOVED, manual.REASON), log+"\nRecovery completed separately.",
                     log.replace(manual.RESELECT, ""), log.replace("up to 3 s", "up to 4 s")):
            with self.assertRaises(ValueError):
                manual.check_refusal(1, case)

    def test_same_node_id_requires_new_serial_before_capture_closes(self):
        props = self.objects[1]["info"]["props"]
        props["media.class"] = "Audio/Source"
        with self.assertRaises(ValueError):
            manual.check_replacement(self.objects, self.graph, (2, 22))
        props["object.serial"] = 52
        manual.check_replacement(self.objects, self.graph, (2, 52))
        with self.assertRaises(ValueError):
            manual.check_replacement(self.objects[:3], self.graph, (2, 52))
        new = self.graph | {"tone-mic": (2, 52), manual.NODES[0]: (3, 56), manual.NODES[1]: (4, 57)}
        manual.verify_fresh(self.graph, new, 11, 12, (2, 52))
        with self.assertRaises(ValueError):
            manual.verify_fresh(self.graph, new, 11, 12, (2, 55))

    def test_ports_require_one_unambiguous_stereo_pair(self):
        for name in ("capture", "output"):
            prefix = "tone-mic:"+name
            pair = prefix+"_FR\n"+prefix+"_FL"
            self.assertEqual(manual.replacement_port("other:capture_FL\n"+pair), prefix)
            for invalid in (pair+"\n"+pair, prefix+"_FR", "other:output_FR"):
                with self.assertRaises(ValueError):
                    manual.replacement_port(invalid)

    def test_old_microphone_is_rejected_even_on_one_channel(self):
        import math
        samples = [0.] * (2*manual.LEAD_IN)
        for n in range(9600):
            new = .12*math.sin(math.tau*1160*n/48000)
            samples.extend([new, new])
        result = manual.edges(samples, 9600, manual.ALTERNATE_MIC)
        self.assertEqual(result["last"]["right"]["microphone"], "1"*10)
        for i in range(480):
            samples[-959+i*2] += .1*math.sin(math.tau*440*i/48000)
        with self.assertRaisesRegex(ValueError, "440 Hz microphone on right"):
            manual.edges(samples, 9600, manual.ALTERNATE_MIC)

    def test_packet_cut_uses_the_original_mix_grid(self):
        samples = [0.] * (2*(144000+manual.LEAD_IN))
        samples[2*(142800+manual.LEAD_IN)+1] = .5
        rows = manual.cut_levels(samples, 144000, [142784])
        self.assertEqual([r["frame"] for r in rows], [142080, 142560, 143040])
        self.assertEqual(rows[1]["old"][0], 0)
        self.assertGreater(rows[1]["old"][1], 0)
        with self.assertRaises(ValueError):
            manual.cut_levels(samples, 144000, [144000])

    def test_restart_checks_exclude_unpublished_tail(self):
        points = manual.cut_levels([0.] * 12000, 4160, [3968])
        self.assertEqual([r["frame"] for r in points], [3360])
