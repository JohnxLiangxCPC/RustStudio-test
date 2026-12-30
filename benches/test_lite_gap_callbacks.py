import unittest

from lite_gap_callbacks import gap_callbacks, locate_time


CLOCK = 1_000_000_000
SAMPLES = [(CLOCK-2, CLOCK, ()), (CLOCK+100, CLOCK+110, ()), (CLOCK+200, CLOCK+205, ())]
TRACE = """Interrupted deliveries: 66 submitted pictures
system gap trace: 1 intervals, 0 omitted
system gap cycles: 47040 to 48000, missing 480 input frames
system gap position: 0 starts 125 for 480 frames
system gap buffer: 0 prior 480 frames held 8 ns, next dequeue 101 ns after return
system gap handoff: 0 prior producer 1 ns consumer 11 ns, next held 4 ns producer 6 ns consumer 7 ns
system gap poll: 0 0 intervening, before final poll 20 ns, until dequeue 80 ns, first callback 50 ns, callback relative to cycle 70 to 71 ns, input after first 20 ns
"""


def single(text=TRACE):
    result = gap_callbacks(text, SAMPLES, "system", [[100, 140], [200, 210], [605, 800]])
    item, = result["gaps"]
    return item


class CallbackTests(unittest.TestCase):
    def test_route_after_peer_and_delivery_across_read(self):
        item = single()
        self.assertEqual(item["callback_ns"], [90, 91])
        self.assertEqual(item["delivery_lag_ns"], 27)
        self.assertEqual((item["callback"], item["delivery"]), (0, 1))
        self.assertEqual((item["start"], item["frames"], item["overlap"]), (125, 480, 25))

    def test_microphone_callback_uses_its_own_offset(self):
        text = TRACE.replace("system", "microphone").replace("after first 20", "after first 0")
        item, = gap_callbacks(text, SAMPLES, "microphone", [])["gaps"]
        self.assertEqual(item["callback_ns"], [70, 71])
        self.assertEqual((item["delivery_lag_ns"], item["overlap"]), (47, 0))

    def test_uncertainty_across_read_keeps_delivery_observable(self):
        item = single(TRACE.replace("70 to 71", "79 to 80"))
        self.assertIsNone(item["callback"])
        self.assertEqual(item["delivery"], 1)
        self.assertIsNone(locate_time(SAMPLES, CLOCK+100, CLOCK+110))
        self.assertEqual(locate_time(SAMPLES, CLOCK+110, CLOCK+110), 1)
        self.assertIsNone(locate_time(SAMPLES, CLOCK+200, CLOCK+200))

    def test_unknown_route_entry_has_no_invented_time(self):
        for text in (TRACE.replace("after first 20 ns", "after first unavailable"),
                     TRACE.split("gap poll:")[0] + "gap poll: 0 unavailable"):
            item = single(text)
            self.assertIsNone(item["callback"])
            self.assertIsNone(item["delivery"])
            self.assertNotIn("callback_ns", item)

    def test_no_gaps_and_invalid_trace_sizes(self):
        empty = "Interrupted deliveries: 66 submitted pictures\nsystem gap trace: 0 intervals, 0 omitted\n"
        self.assertEqual(gap_callbacks(empty, SAMPLES, "system", []), dict(omitted=0, gaps=[]))
        for text in (empty.replace("0 omitted", "1 omitted"), TRACE.split("system gap buffer")[0],
                     TRACE.replace("starts 125 for 480", "starts 125 for 512"),
                     TRACE.replace("gap poll: 0", "gap poll: 1"), TRACE.replace("101 ns", "109 ns"),
                     TRACE.replace("70 to 71", "71 to 70")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                single(text)


class MixMarginTests(unittest.TestCase):
    LATE = ("system gap late: 0 packet 1 prior rejected [0, 0, 0], "
            "next accepted [0, 0, 0], dispatch interval 110 ns\n")

    def test_received_after_target_but_before_read(self):
        read = "system gap mix: 0 block 480 due -23 ns, read 7 ns from delivery\n"
        item = single(TRACE + read + self.LATE)
        self.assertEqual(item["mix"], dict(block=480, due_ns=-23, read_ns=7, accepted=True))

    def test_unobserved_rejected_and_missing_traces_are_distinct(self):
        read = "system gap mix: 0 unobserved\n"
        self.assertNotIn("mix", single())
        rejected = self.LATE.replace("next accepted", "next rejected")
        self.assertEqual(single(TRACE + read + rejected)["mix"], dict(accepted=False))
        unknown = "system gap late: 0 packet 1 unavailable\n"
        self.assertEqual(single(TRACE + read + unknown)["mix"], dict(accepted=None))

    def test_reject_wrong_block_or_missing_packet(self):
        template = "system gap mix: 0 block {} due 3 ns, read 7 ns from delivery\n"
        for text in (template.format(480), template.format(0) + self.LATE,
                     template.format(481) + self.LATE, template.format(960) + self.LATE,
                     template.format(480) + self.LATE.replace("late: 0", "late: 1")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                single(TRACE + text)
