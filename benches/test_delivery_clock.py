import unittest

from delivery_clock import gap, read


class DeliveryTest(unittest.TestCase):
    first = "PipeWire delivery bounds: width 3 ns, system 0..60 ns, microphone 5..80 ns"
    second = "PipeWire delivery bounds: width 4 ns, system 120..200 ns, microphone 110..201 ns"
    stop = dict(system=dict(delivery_to_stop_ns=15), microphone=dict(delivery_to_stop_ns=-5))

    def test_delivery_bounds_and_overlap(self):
        before = read("probe-audio: stalled\n"+self.first)
        result = gap(before, read(self.second), self.stop)
        self.assertEqual(result["system"], dict(lower_ns=57, upper_ns=64))
        self.assertEqual(result["microphone"], dict(lower_ns=27, upper_ns=34))
        self.assertEqual(result["neither"], dict(lower_ns=27, upper_ns=34))
        self.assertEqual(result["either"], dict(lower_ns=57, upper_ns=64))
        with self.assertRaisesRegex(ValueError, "disagree"):
            gap(read(self.first.replace("60", "61")), read(self.second), self.stop)
        with self.assertRaisesRegex(ValueError, "predates"):
            gap(before, before, self.stop)

    def test_optional_clocks_and_uncertainty(self):
        self.assertIsNone(gap(read(""), None, None))
        values = read(self.first)
        for args in ((values, None, self.stop), (None, values, self.stop), (values, values, None)):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                gap(*args)
        near = read(self.second.replace("110", "78"))
        self.assertEqual(gap(values, near, self.stop)["microphone"], dict(lower_ns=0, upper_ns=2))

    def test_bad_clock_rows(self):
        for line in (self.first+"\n"+self.first, self.first.replace("5..80", "80..5"),
                     self.first.replace("0..60", "-1..60"), self.first.replace("80", str(2**64-2))):
            with self.assertRaisesRegex(ValueError, "delivery bounds"):
                read(line)
