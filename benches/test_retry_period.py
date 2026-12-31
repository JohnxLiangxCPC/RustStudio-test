from unittest import TestCase

from retry_period import evaluate


class RetryPeriods(TestCase):
    def test_interrupted_and_reopened_capture_have_distinct_clocks(self):
        for cancel in (False, True):
            for locked in (False, True):
                names = ("first", "picker" if cancel else "retry", "released")
                intervals = {}
                rows = []
                for i, (name, period) in enumerate(zip(names, (
                        512 if locked else 128, 128 if cancel or locked else 512, 512), strict=True)):
                    epoch = (i+1)*10**9
                    intervals[name] = (epoch, epoch+500_000_000)
                    rows.extend(dict(type="clock", nsec=epoch+round(t*period*1e9/48000),
                                     duration=period, id=8, rate="1/48000") for t in range(24000//period+1))
                def read(spans):
                    return evaluate(rows, 8, spans, locked, cancel)
                self.assertEqual(list(read(intervals)), list(names))
                with self.assertRaises(ValueError):
                    read(dict(first=intervals["first"]))
                with self.assertRaises(ValueError):
                    read(dict(intervals, released=intervals[names[1]]))
                with self.assertRaises(ValueError):
                    evaluate(rows, 8, intervals, not locked, cancel)
                rows[-1]["id"] = 9
                with self.assertRaises(ValueError):
                    read(intervals)
