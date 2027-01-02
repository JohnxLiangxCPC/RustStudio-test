from unittest import TestCase

from fixture_link_cycles import capture, deliveries
from lite_paired_schedule import Timeline
from test_numbered_route import GRAPH, records
from test_numbered_zero_reads import TEXT

TARGET = 125_000_000
LOG = TEXT.replace("cycle 256, previous 128", "cycle 6144, previous 6016").replace(
    "next 384", "next 6272")+"\nmicrophone zero packets: 0 retained, 0 omitted\n"


def example(raw=None, text=LOG, graph=GRAPH, window=None):
    timeline = Timeline([(i*10**6, i*10**6+500, (i, 2*i, i), (i, 3*i, i)) for i in range(360)])
    return capture(records(range(134)) if raw is None else raw, graph, text, TARGET, timeline, window=window)


class LinkCycles(TestCase):
    def test_steady_period_checks_both_inputs_driver_and_followers(self):
        from fixture_link_cycles import steady
        text = "".join(f"{n} gap trace: 0 intervals, 0 omitted\n" for n in ("system", "microphone"))
        for period in (128, 256):
            raw = records([0, period//128, period//128, 2*period//128])
            for r in raw:
                if r["type"] == "clock":
                    r["duration"] = period
            sizes = {n: dict(min_frames=period, max_frames=period) for n in ("system", "microphone")}

            def read(graph=GRAPH):
                return steady(raw, graph, text, sizes, None, 0, 20_000_000, period)

            data = read()
            self.assertEqual((data["period"], data["samples"], data["repeated"]), (period, 4, 1))
            self.assertEqual(data["xruns"]["playback"], 1)
            with self.assertRaisesRegex(ValueError, "graph"):
                read({**GRAPH, "pw-play": (99, 101)})
            sizes["microphone"]["min_frames"] = 64
            with self.assertRaisesRegex(ValueError, "unstable"):
                read()
            sizes["microphone"]["min_frames"] = period
            raw[8]["duration"] = 64
            with self.assertRaisesRegex(ValueError, "unstable"):
                read()
            del raw[7:14]
            self.assertEqual(read(), dict(status="discontinuous"))

    def test_control_and_nonzero_channel(self):
        data = example(text=LOG.replace("channels 3", "channels 1"))
        self.assertEqual(data["span"], [-4720, 9488])
        self.assertEqual(data["samples"], 112)
        self.assertEqual(set(data["xruns"].values()), {0})
        event, = data["events"]
        self.assertEqual((event["relative_tick"], event["step"], event["mask"]), (144, 128, 1))
        self.assertEqual(event["paired"], "short_short")
        self.assertEqual(event["wait_ns"], 40)
        self.assertEqual(event["xruns"]["system"], dict(minimum=0, maximum=0, observations=[1, 1]))
        self.assertNotIn("cycle", event)

    def test_unavailable_and_refused(self):
        data = example(text=LOG.replace("clock accepted", "clock rejected").replace("previous 6016", "previous 6017"))
        event, = data["events"]
        self.assertEqual(event["clock"], "rejected")
        self.assertIsNone(event["xruns"]["playback"])

    def test_repeated_tick_preserves_bounds(self):
        raw = records([*range(48), *range(47, 134)])
        for item in raw[48*7:]:
            if item.get("name") == "pw-play":
                item["xrun_count"] += 1
        data = example(raw)
        self.assertEqual(data["repeated"], 1)
        self.assertEqual(data["xruns"]["playback"], 1)
        self.assertEqual(data["events"][0]["xruns"]["playback"],
                         dict(minimum=0, maximum=1, observations=[2, 1]))

    def test_discontinuous_observations(self):
        raw = records(range(134))
        del raw[48*7:49*7]
        data = example(raw)
        self.assertEqual(data["status"], "discontinuous")
        self.assertNotIn("xruns", data)
        self.assertEqual(data["events"][0]["wait_ns"], 40)
        with self.assertRaises(ValueError):
            example(graph={**GRAPH, "pw-play": (100, 101)})

    def test_silence_outside_rejoin_but_inside_worker_readings(self):
        text = LOG.replace("cycle 6144, previous 6016", "cycle 512, previous 384")
        self.assertFalse(example(text=text)["events"])
        data = example(text=text, window=(1_000_000, 335_000_000))
        row, = data["events"]
        self.assertEqual(row["relative_tick"], -5488)
        self.assertEqual(row["xruns"]["system"]["maximum"], 0)
        self.assertEqual(row["wait_bounds_ns"], dict(server=[2, 8], capture=[3, 12]))

    def test_worker_start_is_not_an_exact_endpoint(self):
        text = LOG.replace("cycle 6144, previous 6016", "cycle 512, previous 384")
        row, = example(text=text, window=(8_000_000, 335_000_000))["events"]
        self.assertIsNone(row["paired"])
        self.assertIsNone(row["xruns"]["system"])
        with self.assertRaises(ValueError):
            example(window=(TARGET, TARGET+100))

    def test_legacy_clock_from_complete_inventory(self):
        from test_numbered_zero_reads import SIZES
        log = LOG.replace(", clock accepted", "")
        sizes = dict(system=SIZES)
        self.assertEqual(deliveries(log, TARGET, sizes=sizes)[0][1]["clock"], "accepted")
        log = log.replace("rejected 0", "rejected 1").replace("0 retained, 0 omitted, 0 omitted frames",
            "1 retained, 0 omitted, 0 omitted frames\nsystem clock rejection: packet 3 starts 384 for 128 frames, "
            "cycle 6144, steps start 128 cycle 128, reasons none, empty none")
        sizes = dict(system=dict(SIZES, rejected_frames=128))
        self.assertEqual(deliveries(log, TARGET, sizes=sizes)[0][1]["clock"], "rejected")
        with self.assertRaisesRegex(ValueError, "identity"):
            deliveries(log.replace("6144, steps", "6145, steps"), TARGET, sizes=sizes)
        with self.assertRaisesRegex(ValueError, "decision"):
            deliveries(log.replace("channels 3", "channels 3, clock accepted"), TARGET, sizes=sizes)
        with self.assertRaises(ValueError):
            deliveries(log.replace("1 retained, 0 omitted,", "1 retained, 1 omitted,"), TARGET, sizes=sizes)

    def test_gap_counter_bounds_and_waits_share_the_return_interval(self):
        from fixture_link_cycles import gap_windows
        from numbered_route import ROLES
        from worker_trace_pair import _counter_rows
        raw = records([*range(48), *range(47, 134)])
        for item in raw[48*7:]:
            if item.get("name") == ROLES["system"]:
                item["xrun_count"] += 1
        lo, hi = 1_000_000, 335_000_000
        samples = _counter_rows(raw, lo, hi, allow_equal=True, nodes=ROLES.values())
        timeline = Timeline([(i*10**6, i*10**6+500, (i, 2*i, i), (i, 3*i, i)) for i in range(360)])
        text = ("system gap trace: 1 intervals, 0 omitted\n"
                "system gap cycles: 5760 to 6016, missing 128 input frames\n"
                "system gap native: 0 packet 15 driver 256, available 1 to 1\n"
                "microphone gap trace: 1 intervals, 0 omitted\n"
                "microphone gap cycles: 0 to 256, missing 128 input frames\n"
                "microphone gap native: 0 packet 1 driver 256, available 1 to 1\n")

        def read(log):
            sizes = {name: dict(packets=20) for name in ("system", "microphone")}
            return gap_windows(log, sizes, samples, timeline, lo, hi)

        data = read(text)
        row, = data["system"]
        self.assertEqual((row["packet"], row["step"], row["paired"]), (15, 256, "short_short"))
        self.assertEqual(row["xruns"]["system"], dict(minimum=0, maximum=1, observations=[1, 2]))
        self.assertEqual(row["xruns"]["microphone"], dict(minimum=0, maximum=0, observations=[1, 2]))
        self.assertEqual(row["wait_bounds_ns"], dict(server=[8, 14], capture=[12, 21]))
        self.assertIsNone(data["microphone"][0]["paired"])
        self.assertIsNone(data["microphone"][0]["xruns"]["microphone"])
        same = read(text.replace("5760 to", "6016 to"))["system"][0]
        self.assertIsNone(same["paired"])
        self.assertIsNone(same["xruns"]["system"])
        for bad in ("packet 20", "packet 0", "missing"):
            with self.assertRaises(ValueError):
                read(text.replace("packet 15", bad))

    def test_window_and_incomplete_evidence(self):
        self.assertEqual(len(deliveries(LOG.replace("cycle 6144", "cycle 1200"), TARGET)), 1)
        self.assertFalse(deliveries(LOG.replace("cycle 6144", "cycle 15600"), TARGET))
        with self.assertRaises(ValueError):
            deliveries(LOG.replace("0 omitted", "1 omitted"), TARGET)
        with self.assertRaises(ValueError):
            deliveries(LOG.replace("packet 3 prior", "packet 4 prior"), TARGET)
