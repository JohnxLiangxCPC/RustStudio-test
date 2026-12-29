import unittest

from stall_reads import annotate, attribute


def line(start, length, packet=0, status="accepted", times=(-100, -60, -20, 15)):
    due, dq, dispatch, delivery = times
    return (f"system probe match: {start} for {length} frames, packet {packet} {status}, "
            f"0 expired, 0 hole, {length} pending, due {due} ns, dequeue {dq} ns, "
            f"dispatch {dispatch} ns, delivery {delivery} ns from read")


def trace(*lines):
    return "\n".join(["system input: 10 packets, forward gaps 1,",
                      f"system probe matches: {len(lines)} intersections", *lines])


def track(n, *edges):
    return dict(shared=dict(unmatched=n), edges=[dict(start=s, frames=f) for s, f in edges])


class ReadTests(unittest.TestCase):
    def test_per_input_residual(self):
        output = ("Shared mix trace: 1 intervals, 0 omitted\nBoth inputs missing: 2432 stereo frames\n"
                  "Shared mix gap: 0 starts 96 for 2432 frames\n")
        output += trace(line(96, 384) + ", refresh skipped") + "\n"
        output += trace().replace("system", "microphone")
        row = dict(system=track(384, (480, 2048)), microphone=track(0, (-8, 2536)))
        annotate(output, row)
        residual = row["system"]["residual"]
        self.assertEqual(residual["at_read"], {"before_delivery": 384})
        self.assertEqual(residual["at_due"], {"before_dequeue": 384})
        self.assertEqual(residual["unique_loss"], {"pending": 384})
        self.assertEqual(row["microphone"]["residual"]["at_read"], {})

    def test_pulse_scope_keeps_pending_audio_and_rejects_unrelated_probe_rows(self):
        text = trace(line(476, 4) + ", refresh skipped, iteration empty -10 to 10 ns from read")
        with self.assertRaises(ValueError):
            attribute(text, "system", {479}, track(1), "pulse")
        pulse = text.replace("probe match", "pulse match")
        result = attribute(pulse, "system", {476, 477, 478, 479}, track(2, (476, 2)), "pulse")
        self.assertEqual(result["at_read"], dict(before_delivery=2))
        self.assertEqual(result["examples"][0]["start"], 478)
        with self.assertRaises(ValueError):
            attribute(pulse, "system", {479}, track(1))

    def test_ambiguous_rejected_uncovered(self):
        text = trace(line(0, 3), line(2, 2, 1, "rejected"), line(5, 1, 2, times=(-8, -4, -2, 0)))
        result = attribute(text, "system", set(range(6)), track(6))
        self.assertEqual(result["at_read"], dict(before_delivery=2, ambiguous=1, rejected=1,
                                                 unobserved=1, boundary=1))
        self.assertEqual([r["frames"] for r in result["examples"]], [2, 1, 1])

    def test_one_packet_across_two_reads(self):
        text = trace(line(470, 10, times=(-50, -30, 5, 50)),
                     line(480, 20, times=(-50, -10000030, -9999995, -9999950)))
        result = attribute(text, "system", set(range(470, 500)), track(30))
        self.assertEqual(result["at_read"], dict(before_dispatch=10, delivered=20))
        with self.assertRaises(ValueError):
            attribute(text.replace("-9999995", "-9999996"), "system", set(range(470, 500)), track(30))

    def test_split_and_cap(self):
        result = attribute(trace(line(0, 20)), "system", set(range(0, 20, 2)), track(10))
        self.assertEqual(len(result["examples"]), 4)
        self.assertEqual(result["at_read"], dict(before_delivery=10))
        self.assertTrue(all(x["frames"] == 1 for x in result["examples"]))

    def test_invalid_traces(self):
        for text in (trace(line(0, 1, 10)), trace(line(479, 2)), trace(line(144000, 1)),
                     trace(line(0, 1, times=(-10, 10, 5, 20))), trace(line(0, 1), line(0, 1)),
                     trace().replace("0 intersections", "unavailable"),
                     trace(line(0, 1)).replace("1 pending", "0 pending")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                attribute(text, "system", {0}, track(1))
        with self.assertRaises(ValueError):
            attribute(trace(), "system", {0}, track(0))
