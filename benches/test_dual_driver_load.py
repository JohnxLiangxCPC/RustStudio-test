import unittest

from pathlib import Path

from dual_driver_load import (cases, counters, phases, order_cases, packet_periods, period_cases,
                              registration, verify_registration, RATE, NS)
from probe_drivers import DRIVERS, configure


class DualDriverLoad(unittest.TestCase):
    def test_inherited_controls_balance_priority_and_affinity_order(self):
        from dual_driver_load import affinity_cases

        rows = list(affinity_cases())
        self.assertEqual(len(rows), 32)
        for group in range(8):
            block = rows[4*group:4*group+4]
            self.assertEqual({r["group"] for r in block}, {group})
            self.assertEqual(len({r["separate"] for r in block}), 1)
            a, b, c, d = block
            self.assertEqual(a["inherited"], b["inherited"])
            self.assertNotEqual(a["inherited"], c["inherited"])
            self.assertEqual(c["inherited"], d["inherited"])
            self.assertEqual({a["encoder_nice"], b["encoder_nice"]}, {0, 10})
            self.assertEqual((a["encoder_nice"], b["encoder_nice"]), (d["encoder_nice"], c["encoder_nice"]))
            for row in block:
                self.assertEqual(row["inherited"], row["slot"] is None and row["shared_cpu"] is None)
        self.assertEqual(sum(r["inherited"] for r in rows[::4]), 4)

    def test_inherited_server_never_sets_an_affinity_mask(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from dual_driver_load import place_server

        server = SimpleNamespace(name="15")
        load = SimpleNamespace(allowed={2, 8}, capture={2, 8}, external={2, 8}, unpinned=True)
        with patch("os.sched_getaffinity", return_value={2, 8}), patch("os.sched_setaffinity") as setter:
            self.assertEqual(place_server(server, load, None), {2, 8})
            load.external = {2}
            with self.assertRaisesRegex(ValueError, "inherited"):
                place_server(server, load, None)
            setter.assert_not_called()
            load.unpinned = False
            self.assertEqual(place_server(server, load, 0), {8})
            setter.assert_called_once_with(15, {8})

    def test_priority_pairs_only_change_external_encoder_nice(self):
        from dual_driver_load import collect, priority_cases

        rows = list(priority_cases())
        self.assertEqual(len(rows), 16)
        self.assertEqual(len({(r["slot"], r["shared_cpu"], r["separate"]) for r in rows}), 8)
        for a, b in zip(rows[::2], rows[1::2], strict=True):
            self.assertEqual((a["cut"], a["primary_quantum"], a["quantum"]), (None, 256, 256))
            self.assertEqual({a["encoder_nice"], b["encoder_nice"]}, {0, 10})
            self.assertEqual(dict(a, encoder_nice=b["encoder_nice"]), b)
        for shared in (True, False):
            first = [r["encoder_nice"] for r in rows[::2] if r["shared_cpu"] == shared]
            self.assertEqual(sorted(first), [0, 0, 10, 10])
        with self.assertRaisesRegex(ValueError, "one comparison"):
            next(collect(None, priority=True, controls=True))

    def test_align_50_ms_onsets_repeated_clocks_and_unknown_edges(self):
        from dual_driver_bins import timeline

        def tick(ms, seq, count, source):
            return dict(stamp=ms*1_000_000, sequence=seq, inputs=dict(a=count, b=source))
        ticks = [tick(1001, 1, 0, 0), tick(1050, 2, 0, 1), tick(1050, 3, 1, 1),
                 tick(1100, 4, 1, 1), tick(1150, 5, 1, 1), tick(1200, 7, 1, 2)]
        ticks.extend(tick(1200 + i*50, 7+i, 1, 2) for i in range(1, 36))
        spans = [dict(start=47999, frames=2), dict(start=52799, frames=2), dict(start=144000, frames=7)]
        data = timeline(ticks, ("a", "b"), RATE, 1, spans, 3)
        self.assertEqual(data["missing"], "+++" + "-"*37)
        self.assertEqual(data["capture"], "?+-??" + "-"*34 + "?")
        self.assertEqual(data["upstream"], data["capture"])
        with self.assertRaisesRegex(ValueError, "totals"):
            timeline(ticks, ("a", "b"), RATE, 1, spans, 4)
        with self.assertRaisesRegex(ValueError, "order"):
            timeline(ticks[::-1], ("a", "b"), RATE, 1, spans, 3)

    def test_waits_need_35_ms_coverage_and_a_full_short_period(self):
        from dual_driver_bins import waits

        samples = [(0, 0, (0, 0, 0)), (35_000_000, 35_000_000, (0, 5333333, 0)),
                   (49_999_999, 50_000_000, (0, 6000000, 0)), (50_000_000, 50_000_000, (0, 6000000, 0)),
                   (85_000_000, 85_000_000, (0, 11333334, 0)), (100_000_000, 100_000_000, (0, 11333334, 0)),
                   (134_999_999, 134_999_999, (0, 22333334, 0))]
        self.assertEqual(waits(samples, 0), "-+" + "?"*38)

    def test_force_both_sources_without_changing_monitor_or_registration(self):
        text = Path(__file__).with_name("pipewire-audio.conf").read_text()
        for secondary in ("microphone", "system"):
            rows = list(period_cases(secondary))
            self.assertEqual(len(rows), 16)
            self.assertEqual(len({(r["slot"], r["shared_cpu"], r["primary_quantum"], r["quantum"])
                                  for r in rows}), 16)
            for row in rows:
                self.assertIsNone(row["cut"])
                self.assertEqual(row["separate"], secondary)
                conf = configure(text, secondary, row["quantum"], primary_quantum=row["primary_quantum"])
                self.assertEqual(conf.count("node.force-quantum"), 2)
                for route, node in (("microphone", "tone-mic"), ("system", "tone-player")):
                    part = conf.split("node.name = "+node+" ")[1].split("node.param.PortConfig")[0]
                    size = row["quantum"] if route == secondary else row["primary_quantum"]
                    self.assertIn(f"node.force-quantum = {size}", part)
                    self.assertEqual("pipewire.second" in part, route == secondary)
                with self.assertRaises(ValueError):
                    configure(conf, secondary, 512, primary_quantum=256)
        for secondary, n in (("shared", 256), ("microphone", 512.0), ("system", None)):
            with self.assertRaises(ValueError):
                configure(text, secondary, n, primary_quantum=512)

    def test_do_not_label_variable_packets_as_uniform(self):
        row = dict(separate="system", primary_quantum=512, quantum=256,
                   system=dict(min_frames=128, max_frames=256, size_changes=1, packets=100),
                   microphone=dict(min_frames=512, max_frames=512, size_changes=0, packets=50))
        self.assertEqual(packet_periods(row)["system"]["changes"], 1)
        row["primary_quantum"] = 256
        with self.assertRaises(ValueError):
            packet_periods(row)

    def test_registration_is_the_only_change_in_each_pair(self):
        text = Path(__file__).with_name("pipewire-audio.conf").read_text()
        rows = list(order_cases())
        self.assertEqual(len(rows), 16)
        for a, b in zip(rows[::2], rows[1::2], strict=True):
            self.assertIsNone(a["cut"])
            self.assertEqual(a["first_period"], 256 if a["slot"] else 512)
            self.assertEqual(dict(a, first_period=768-a["first_period"]), b)
            conf = configure(text, a["separate"], a["quantum"])
            self.assertEqual(registration(conf, 512), conf)
            changed = registration(conf, 256)
            self.assertEqual(sorted(changed.splitlines()), sorted(conf.splitlines()))
            self.assertLess(changed.index(DRIVERS[1]), changed.index(DRIVERS[0]))
            with self.assertRaises(ValueError):
                registration(changed, 256)
        with self.assertRaises(ValueError):
            registration(text, 256)

    def test_reused_registry_ids_cannot_establish_order(self):
        graph = {DRIVERS[0]: (3, 45), DRIVERS[1]: (11, 23)}
        verify_registration(graph, 256)
        with self.assertRaises(ValueError):
            verify_registration(graph, 512)
        graph[DRIVERS[0]] = (3, 23)
        with self.assertRaises(ValueError):
            verify_registration(graph, 256)

    def test_compare_placement_in_both_orders(self):
        trials = list(cases())
        self.assertEqual(len(trials), 8)
        self.assertEqual({(r["cut"], r["slot"], r["shared_cpu"]) for r in trials},
                         {(k, i, shared) for k in ("system", "microphone")
                          for i in (0, 1) for shared in (True, False)})
        for left, right in zip(trials[:4], reversed(trials[4:])):
            self.assertEqual(dict(left, slot=1), right)
            self.assertEqual(left["separate"], left["cut"])

    def test_continuous_controls_only_differ_by_link_change_and_reverse_order(self):
        values = list(cases(controls=True))
        self.assertEqual(len(values), 16)
        for a, b in zip(values[::2], values[1::2], strict=True):
            control, cut = (b, a) if a["slot"] else (a, b)
            self.assertIn(cut["cut"], ("system", "microphone"))
            self.assertEqual(control, dict(cut, cut=None))

    def test_controlled_change_is_strictly_inside_reserved_second(self):
        self.assertEqual(phases(RATE, (4*NS, 4*NS+1, 4*NS+2, 5*NS-1)), [3*RATE]*3+[4*RATE-1])
        for edges in ((4*NS-1, 4*NS, 4*NS+1, 4*NS+2), (4*NS, 4*NS, 4*NS+1, 5*NS), (4*NS,)*4):
            with self.assertRaises(ValueError):
                phases(RATE, edges)

    def test_separate_follower_deltas_with_repeated_driver_time(self):
        rows = [dict(sequence=n, stamp=t, inputs=dict(capture=c, source=s))
                for n, t, c, s in [(11, 0, 2, 3), (12, 0, 2, 4), (14, 500, 3, 8)]]
        self.assertEqual(counters(rows, ("capture", "source")),
                         dict(xruns=[1, 5], cycles=3, skipped=1, span_ns=500))
        for bad in (dict(sequence=12), dict(inputs=dict(capture=3)),
                    dict(inputs=dict(capture=3, source=3))):
            with self.assertRaises(ValueError):
                counters([*rows[:2], dict(rows[2], **bad)], ("capture", "source"))
