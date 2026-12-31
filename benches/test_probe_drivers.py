from pathlib import Path
import re
import unittest

from probe_drivers import DRIVERS, NODES, check_packet_order, check_switch_packets, configure, packet_sizes, switch_summary, verify


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.nodes = {name: (i, i + 4) for i, name in enumerate(DRIVERS + NODES)}
        self.items = []
        for stamp in (0, 10, 20):
            for i in range(2):
                self.items.extend([dict(type="info"),
                                   dict(type="clock", id=i, rate="1/48000", duration=512, nsec=stamp),
                                   dict(type="driver", id=i),
                                   dict(type="follower", name=NODES[i], id=i+2, xrun_count=stamp//10*i)])

    def test_independent_rows_and_driver_ids(self):
        row = dict(separate="microphone")
        verify(self.items, 0, 20, self.nodes, row)
        self.assertEqual(row["drivers"]["microphone"]["xruns"], 2)
        self.assertEqual(row["drivers"]["system"]["xruns"], 0)
        with self.assertRaisesRegex(ValueError, "unintended driver"):
            verify(self.items, 0, 20, self.nodes, dict(separate="shared"))

    def test_missing_or_misidentified_input_and_counter_reset(self):
        for i, patch in [(11, dict(name="other")), (15, dict(id=8)), (23, dict(xrun_count=0)),
                         (17, dict(nsec=10)), (18, dict(id=1))]:
            items = self.items.copy()
            items[i] = dict(items[i], **patch)
            with self.subTest(i=i), self.assertRaises(ValueError):
                verify(items, 0, 20, self.nodes, dict(separate="microphone"))

    def test_clock_and_follower_failures_retain_only_relative_evidence(self):
        for index, change, message in [
                (17, dict(nsec=10), "system duplicate driver clock at cycle 2, delta 0 ns, sequence delta unknown, xrun deltas 0/?, followers 1110/0000"),
                (21, dict(nsec=3), "microphone backward driver clock at cycle 2, delta -7 ns, sequence delta unknown, xrun deltas ?/1, followers 0000/1110"),
                (23, dict(xrun_count=0), "microphone xrun counter decreased at follower sample 2, delta -1")]:
            items = self.items.copy()
            items[index] = dict(items[index], **change)
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, "^" + re.escape(message) + "$"):
                verify(items, 0, 20, self.nodes, dict(separate="microphone"))

    def test_duplicate_clock_preserves_relative_profiler_and_both_follower_changes(self):
        for advance in (0, 1, 3, -1):
            items = []
            for i, (stamp, count) in enumerate(((100, 900), (100, 900 + advance))):
                items.extend([dict(type="info", count=count),
                              dict(type="clock", id=0, rate="1/48000", duration=128, nsec=stamp),
                              dict(type="driver", id=0),
                              dict(type="follower", name=NODES[0], id=2, xrun_count=40+i),
                              dict(type="follower", name=NODES[1], id=3, xrun_count=12)])
                items.extend([dict(type="info", count=17),
                              dict(type="clock", id=1, rate="1/48000", duration=128, nsec=stamp)])
            with self.assertRaises(ValueError) as error:
                verify(items, 90, 110, self.nodes, dict(separate="shared"))
            self.assertEqual(str(error.exception), "system duplicate driver clock at cycle 1, delta 0 ns, "
                             f"sequence delta {advance}, xrun deltas 1/0, followers 0110/0110")

    def test_clock_context_uses_only_steps_on_the_affected_driver(self):
        from probe_drivers import DriverClockError
        items = self.items.copy()
        for i, stamp in enumerate((0, 10, 10, 30)):
            if i == 3:
                items.extend(self.items[-8:])
            items[i*8+1] = dict(items[i*8+1], nsec=stamp, cycle=1200+i, position=400000+i*128)
        with self.assertRaises(DriverClockError) as error:
            verify(items, 0, 30, self.nodes, dict(separate="microphone"))
        self.assertEqual(error.exception.context, "position delta 128, cycle delta 1, neighbor ns/frames 10/128 20/128")
        items[17]["position"] = False
        items[17]["cycle"] = "private"
        with self.assertRaises(DriverClockError) as error:
            verify(items[8:24], 0, 30, self.nodes, dict(separate="microphone"))
        self.assertEqual(error.exception.context, "position delta ?, cycle delta ?, neighbor ns/frames ? ?")

    def test_missing_counter_distinguishes_startup_shutdown_and_interior_holes(self):
        for system, mic, expected in [
                ({4, 5}, {3, 4, 5}, "0001/0011"),
                ({0, 1}, {0, 1, 2}, "1000/1100"),
                ({0, 5}, {1, 4}, "1001/1001"),
                ({0, 3, 5}, {0, 2, 5}, "1011/1101")]:
            items = []
            for i, stamp in enumerate((1, 2, 3, 3, 4, 5)):
                items.extend([dict(type="info", count=800+i),
                              dict(type="clock", id=0, rate="1/48000", duration=256, nsec=stamp),
                              dict(type="driver", id=0)])
                for j, active in enumerate((system, mic)):
                    if i in active:
                        items.append(dict(type="follower", name=NODES[j], id=j+2, xrun_count=23))
            with self.subTest(expected=expected), self.assertRaisesRegex(
                    ValueError, r"sequence delta 1, xrun deltas \?/\?, followers " + expected + "$"):
                verify(items, 1, 5, self.nodes, dict(separate="shared", switch=True))

    def test_follower_counter_uses_sample_index_across_an_absent_cycle(self):
        items = self.items.copy()
        items[7] = dict(items[7], xrun_count=4)
        del items[15]
        with self.assertRaisesRegex(ValueError, "microphone xrun counter decreased at follower sample 1, delta -2"):
            verify(items, 0, 20, self.nodes, dict(separate="microphone", switch=True))

    def test_roles_are_reversible(self):
        text = Path(__file__).with_name("pipewire-audio.conf").read_text()
        self.assertEqual(configure(text, "shared"), text)
        self.assertEqual(configure(text, "system").count("node.group = pipewire.second"), 3)
        self.assertEqual(configure(text, "microphone").count("node.group = pipewire.second"), 2)

    def test_period_requires_matching_clock_and_actual_steps(self):
        for item in self.items:
            if item["type"] == "clock":
                quantum = 256 if item["id"] else 512
                item.update(duration=quantum, nsec=round(quantum * item["nsec"] * 100000000 / 48000))
        # Extend the short-period clock through the full observation window.
        for stamp in (16000000, 21333333):
            self.items.extend([dict(type="info"),
                               dict(type="clock", id=1, rate="1/48000", duration=256, nsec=stamp),
                               dict(type="driver", id=1),
                               dict(type="follower", name=NODES[1], id=3, xrun_count=2)])
        row = dict(separate="microphone", quantum=256)
        verify(self.items, 0, 21333333, self.nodes, row)
        self.assertEqual(row["drivers"]["microphone"]["step_frames"], 256)
        for record in self.items:
            if record["type"] == "clock" and record["id"] == 1:
                record["duration"] = 1024
        row["quantum"] = 1024
        with self.assertRaisesRegex(ValueError, "period"):
            verify(self.items, 0, 21333333, self.nodes, row)
        with self.assertRaises(ValueError):
            configure("", "shared", 256)

    def test_packet_sizes_require_consistent_counts(self):
        text = "".join(f"{name} packet sizes: 768 raw frames, 0 rejected frames, "
                       "min 256, max 512, 1 changes\n" for name in ("system", "microphone"))
        row = {name: dict(packets=2, raw=768) for name in ("system", "microphone")}
        packet_sizes(text, row)
        self.assertEqual(row["microphone"]["max_frames"], 512)
        with self.assertRaises(ValueError):
            packet_sizes(text.replace("1 changes", "0 changes"), row)


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.windows = [(0, 32_000_000), (50_000_000, 66_000_000)]
        self.samples = [dict(stamp=stamp, duration=period, inputs={"mic": total})
                        for stamp, period, total in [(0, 512, 1), (10_666_667, 512, 2),
                                                     (21_333_333, 512, 2), (32_000_000, 512, 3),
                                                     (43_000_000, 256, 4), (50_000_000, 256, 6),
                                                     (55_333_333, 256, 6), (60_666_667, 256, 7),
                                                     (66_000_000, 256, 7)]]

    def test_crossing_edges_and_first_new_cycle(self):
        result = switch_summary(self.samples, "mic", self.windows, [512, 256])
        self.assertEqual(result, dict(cycles=[4, 4], before_ns=[0], switch_ns=[11_000_000],
                                      steady_xruns=[2, 1], transition_xruns=[3], absent=[0]))

    def test_last_clock_before_command_and_first_new_clock_are_distinct(self):
        windows = [(0, 34_000_000), self.windows[1]]
        result = switch_summary(self.samples, "mic", windows, [512, 256])
        self.assertEqual(result["before_ns"], [2_000_000])
        self.assertEqual(result["switch_ns"], [9_000_000])

    def test_unobserved_follower_only_between_different_periods(self):
        self.samples[4]["inputs"].clear()
        result = switch_summary(self.samples, "mic", self.windows, [512, 256])
        self.assertEqual(result["absent"], [1])
        self.assertEqual(result["transition_xruns"], [3])
        self.samples[5]["inputs"].clear()
        with self.assertRaisesRegex(ValueError, "steady capture"):
            switch_summary(self.samples, "mic", self.windows, [512, 256])

    def test_missing_period_and_incorrect_cadence(self):
        with self.assertRaises(ValueError):
            switch_summary(self.samples, "mic", self.windows, [512, 1024])
        for sample in self.samples:
            sample["duration"] = 512
        with self.assertRaisesRegex(ValueError, "cadence"):
            switch_summary(self.samples, "mic", self.windows, [512, 512])

    def test_require_return_to_initial_packet_length(self):
        track = dict(min_frames=256, max_frames=1024, size_changes=3)
        row = dict(switch=(512, 256, 1024, 512), system=track.copy(), microphone=track)
        check_switch_packets(row)
        track["size_changes"] = 2
        with self.assertRaises(ValueError):
            check_switch_packets(row)

    def test_both_packet_chains_reconstruct_raw_frames(self):
        keys = ("system", "microphone")
        text = "".join(f"{name} size changes: 1 retained, 0 omitted\n"
                       f"{name} size change: packet 2 starts -20, 512 to 256 frames, offset -1, "
                       "cycle 2064, wait unknown\n" for name in keys)
        observed = {key: self.samples for key in keys}
        row = {key: dict(raw=1536, packets=4, size_changes=1, min_frames=256, max_frames=512) for key in keys}
        row["switch"] = (512, 256)
        check_packet_order(text, row, observed)
        self.assertEqual(row["microphone"]["boundaries"], [
            dict(packet=2, start=-20, size=256, offset=-1, cycle_delta=0, wait_ns=None)])
        for old, new in (("packet 2", "packet 3"), ("0 omitted", "1 omitted"),
                         ("512 to", "256 to"), ("packet 2", "packet 0")):
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                check_packet_order(text.replace(old, new), row, observed)
        row["switch"] = (512, 256, 512)
        with self.assertRaisesRegex(ValueError, "order"):
            check_packet_order(text, row, observed)

    def test_own_driver_edges_and_second_half_mix(self):
        from probe_drivers import join_switch_gaps
        text = "Shared mix trace: 1 intervals, 0 omitted\nBoth inputs missing: 256 stereo frames\n"
        text += "Shared mix gap: 0 starts 192000 for 256 frames\n"
        row = dict(expected=288000)
        observed = {}
        for i, key in enumerate(("system", "microphone")):
            text += (f"{key} gap position: 0 starts 192000 for 256 frames\n"
                     f"{key} gap cycles: 10 to 20, missing 256 input frames\n"
                     f"{key} gap native: 0 packet 25 driver 768, available 0 to 0\n"
                     f"{key} gap dispatch: 0 unavailable\n")
            boundary = dict(packet=25, start=192256, offset=256, wait_ns=None)
            row[key] = dict(packets=40, jumps=1, boundaries=[boundary] if i else [])
            observed[key] = [dict(stamp=208333, inputs={NODES[i]: 7}),
                             dict(stamp=416667, inputs={NODES[i]: 7+i})]
        join_switch_gaps(text, row, observed)
        self.assertEqual(row["system"]["shared_by_xrun"]["flat"], 256)
        self.assertFalse(row["system"]["edges"][0]["changed"])
        self.assertEqual(row["microphone"]["shared_by_xrun"]["rise"], 256)
        observed["microphone"][1]["inputs"].clear()
        join_switch_gaps(text, row, observed)
        self.assertEqual(row["microphone"]["shared_by_xrun"]["unknown"], 256)
        row["microphone"]["boundaries"][0]["offset"] = 255
        with self.assertRaisesRegex(ValueError, "disagree"):
            join_switch_gaps(text, row, observed)

    def test_short_positive_offset_requires_position_not_equal_length(self):
        from probe_drivers import small_offsets
        change = dict(packet=173, start=114494, offset=23)
        correct = set(range(114471, 114494))
        self.assertEqual(small_offsets(correct, [], [change]),
                         ([dict(packet=173, start=114471, end=114494)], correct, 0))
        self.assertEqual(small_offsets(set(range(23)), [], [change]), ([], set(), 0))

    def test_short_offsets_exclude_traced_and_ambiguous_frames(self):
        from probe_drivers import small_offsets
        changes = [dict(packet=i, start=end, offset=offset)
                   for i, (end, offset) in enumerate([(96, 96), (7, 2), (9, -1), (9, 97)])]
        spans, frames, ambiguous = small_offsets(set(range(10)), [dict(start=2, frames=1)], changes)
        self.assertEqual(ambiguous, 2)
        self.assertEqual(frames, {0, 1, 3, 4, 7, 8, 9})
        self.assertEqual([(s["start"], s["end"]) for s in spans], [(0, 2), (3, 5), (7, 10)])

    def test_startup_length_is_counted_but_cannot_replace_a_switch(self):
        keys = ("system", "microphone")
        text = "".join(f"{name} size changes: 2 retained, 0 omitted\n"
                       f"{name} size change: packet 1 starts 256, 256 to 512 frames, offset 0, "
                       "cycle 256, wait unknown\n"
                       f"{name} size change: packet 3 starts 1280, 512 to 256 frames, offset 0, "
                       "cycle 2064, wait 7 ns\n" for name in keys)
        observed = {key: self.samples[1:] for key in keys}
        row = {key: dict(raw=1536, packets=4, size_changes=2, min_frames=256, max_frames=512)
               for key in keys}
        row["switch"] = (512, 256)
        check_packet_order(text, row, observed)
        self.assertTrue(row["system"]["boundaries"][0]["startup"])
        self.assertEqual(row["system"]["boundaries"][1]["cycle_delta"], 0)
        with self.assertRaisesRegex(ValueError, "order"):
            check_packet_order(text.replace("cycle 256,", "cycle 512,"), row, observed)
        with self.assertRaisesRegex(ValueError, "order"):
            check_packet_order(text.replace("cycle 2064,", "cycle 400,"), row, observed)
        row["system"]["max_frames"] = 1024
        with self.assertRaisesRegex(ValueError, "extremes"):
            check_packet_order(text, row, observed)

    def test_clock_outcomes_are_keyed_to_size_change_packets(self):
        from probe_drivers import size_clocks
        row = {key: dict(boundaries=[dict(packet=2)], rejected=0) for key in ("system", "microphone")}
        text = ("system size clock: packet 2 continuous, marked false, corrected offset -96\n"
                "microphone size clock: packet 2 reset, marked true, corrected offset 23\n")
        size_clocks(text, row)
        self.assertEqual(row["system"]["boundaries"][0]["corrected"], -96)
        self.assertTrue(row["microphone"]["boundaries"][0]["marked"])
        for old, new in (("2 reset", "1 reset"), ("false", "true"), ("-96", "-97"),
                         ("continuous", "rejected"), ("-96", "unknown"), ("reset", "unavailable")):
            with self.assertRaises(ValueError):
                size_clocks(text.replace(old, new), row)
