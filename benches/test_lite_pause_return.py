import unittest

from lite_pause_return import packet_return


TRACE = """system pause return: 3 dequeue 15 to 18 ns, delivery 36 to 39 ns from cycle
system gap buffer: 3 prior 480 frames held 1 ns, next dequeue 107 ns after return
system gap handoff: 3 prior producer 7 ns consumer 2 ns, next held 5 ns producer 7 ns consumer 9 ns
system gap poll: 3 0 intervening, before final poll 40 ns, until dequeue 60 ns, first callback 20 ns, callback relative to cycle -25 to -22 ns, input after first 9 ns
system gap dispatch: 3 elapsed 110 ns, CPU 20 ns, runnable wait 0 ns, timeslices 1"""


class PacketReturn(unittest.TestCase):
    def read(self, text=TRACE):
        # 480 frames round to 10 ms, but the observed cycle was 11 ns later.
        return packet_return(text, "system", 3, 480, [dict(stamp=10_000_011)])

    def test_unrounded_driver_clock_and_two_sided_uncertainty(self):
        row = self.read()
        self.assertEqual(row["callback_ns"], [-27, -24])
        self.assertEqual(row["dequeue_ns"], [4, 7])
        self.assertEqual(row["delivery_ns"], [25, 28])
        self.assertEqual(row["worker"]["wait_ns"], 0)

    def test_missing_poll_or_counters_do_not_hide_a_measured_delivery(self):
        text = TRACE.split("gap poll:")[0]+"gap poll: 3 unavailable\nsystem gap dispatch: 3 unavailable"
        row = self.read(text)
        self.assertIsNone(row["callback_ns"])
        self.assertIsNone(row["worker"])
        self.assertEqual(row["delivery_ns"], [25, 28])

    def test_inconsistent_or_misassigned_boundaries_fail(self):
        for line in (TRACE.replace("15 to 18", "19 to 18"), TRACE.replace("36 to 39", "36 to 40"),
                     TRACE.replace("-25 to -22", "-26 to -22"), TRACE.replace("107 ns", "106 ns"),
                     TRACE.replace("system pause", "microphone pause"), TRACE.replace("return: 3", "return: 4"),
                     TRACE+"\n"+TRACE):
            with self.assertRaises(ValueError):
                self.read(line)


class ReturnSignals(unittest.TestCase):
    def observe(self, visible, *, following=True, callback=(11, 15), skip=False):
        from lite_pause_return import return_signals
        from worker_trace_pair import NODES

        ticks, records = [], []
        for i in range(1, 4 if following else 3):
            tick = dict(stamp=i*10_000_000, duration=480, sequence=i+int(skip and i == 3), inputs={})
            records.append(dict(type="clock", nsec=tick["stamp"]))
            if i in visible:
                signal = visible[i]
                tick["inputs"][NODES[0]] = 0
                records.append(dict(type="follower", name=NODES[0], status="finished", xrun_count=0,
                                    signal=signal, awake=signal+16, finish=signal+22))
            ticks.append(tick)
        links = dict(FL=(9_000_000, 12_000_000), FR=(12_000_000, 15_000_000))
        return return_signals(records, ticks, 960, "system", (None, links), dict(callback_ns=callback))

    def test_old_signal_in_visible_period_is_not_a_new_notification(self):
        prior, current, later = self.observe({1: 5, 2: 9_000_000, 3: 20_000_012})
        self.assertEqual([x["relink"] for x in [prior, current, later]], ["before", "during", "after"])
        self.assertEqual(prior["cycle_ns"], -10_000_000)
        self.assertEqual(current["signal_ns"], -11_000_000)
        self.assertEqual(later["callback_from_signal_ns"], [-1, 3])
        self.assertEqual(later["finish_ns"], 34)

    def test_no_visible_interior_and_no_following_tick_are_different(self):
        prior, current, later = self.observe({2: 15_000_000}, following=False, callback=None)
        self.assertEqual(prior["state"], "absent")
        self.assertEqual(current["relink"], "after")
        self.assertNotIn("callback_from_signal_ns", current)
        self.assertIsNone(later)

    def test_unknown_repeated_and_skipped_clocks(self):
        a, b, c = self.observe({1: 0, 2: 555, 3: 555})
        self.assertNotIn("signal_ns", a)
        self.assertEqual(b["signal_ns"], c["signal_ns"])
        with self.assertRaises(ValueError):
            self.observe({}, skip=True)
