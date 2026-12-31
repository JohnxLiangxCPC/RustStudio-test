import unittest
from unittest.mock import patch

from capture_cost import measure, parse_stat


class ProcessCost(unittest.TestCase):
    def test_stat(self):
        data = b"32 (a ) b\n(c)) S " + b"0 "*10 + b"20 11 55 88 0 0 3 0 9876 123"
        self.assertEqual(parse_stat(32, data), (32, 9876, 20, 11))
        for bad in (data[:18], data.replace(b"S", b"Z"), data.replace(b"20", b"-1"),
                    data.replace(b"32", b"321")):
            with self.assertRaises(ValueError):
                parse_stat(32, bad)

    @patch("capture_cost.os.sysconf", return_value=100)
    def test_process_windows(self, clock):
        a = 1, 3, [(32, 99, 10, 4), (33, 100, 2, 1)]
        b = 11, 12, [(32, 99, 28, 5), (33, 100, 2, 7)]
        self.assertEqual(measure(a, b), dict(inner_ns=8, outer_ns=11, ticks_per_second=100,
                                             recorder=dict(user_ticks=18, system_ticks=1),
                                             audio_server=dict(user_ticks=0, system_ticks=6)))
        clock.assert_called_once_with("SC_CLK_TCK")
        for row in ((32, 101, 28, 5), (35, 99, 28, 5), (32, 99, 9, 5), (32, 99, 28, 3)):
            with self.assertRaises(ValueError):
                measure(a, (11, 12, [row, b[2][1]]))
        for start, end in ((a, a), (b, a), (a, (13, 12, b[2])), ((1, 3, [a[2][0]]*2), b)):
            with self.assertRaises(ValueError):
                measure(start, end)
