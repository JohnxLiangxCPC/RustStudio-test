import unittest

from linux_edit_clock import Track, ticks


class Clock(unittest.TestCase):
    def test_ticks(self):
        self.assertEqual(ticks(33_333_333), 1600)
        self.assertEqual(ticks(299_999_999_999), 14_400_000)
        with self.assertRaises(ValueError):
            ticks(2**64-1)

    def test_right_channel_and_timestamp_jump(self):
        track = Track(True)
        track.add(0, 2, bytes(8), 75)
        track.add(5, 2, bytes(6)+b"\x00\x80", 350)
        track.add(6, 1, bytes(4), -10)
        self.assertEqual(track.report(), dict(first=0, end=7, marker=6, gap=3, overlap=1,
                                             buffers=3, delay_us=[-10, 350]))

    def test_flash_onset(self):
        track = Track(False)
        track.add(0, 1600, bytes(192), 0)
        track.add(1600, 1600, bytes([240])*192, 10)
        track.add(3200, 1600, bytes([240])*192, 10)
        self.assertEqual(track.report()["marker"], 1600)

    def test_no_partial_observations(self):
        track = Track(True)
        with self.assertRaises(ValueError):
            track.report()
        with self.assertRaises(ValueError):
            track.add(0, 2, bytes(7), 0)
