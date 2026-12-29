import unittest

from linux_encoder import verify_worker


WORKER = ("Encoder worker: 30 frames, mean 2.000 ms, 0 over 1/30 s, max queue wait 9.000 ms, "
          "slowest frame 1 took 7.000 ms (H.264 4.000, AAC 1.000, output 2.000 ms)\n"
          "OpenH264 on frame 1: 3.000 ms elapsed, 1.000 ms streaming thread CPU\n")
PEAK = "Encoder residence: 0 over 100 ms, peak 12.000 ms on frame 2 (queue 9.000, work 3.000 ms)\n"
STAGES = "Residence stages: frame 2 (H.264 1.500, AAC 0.500, output 1.000 ms)\n"


class ResidenceStages(unittest.TestCase):
    def test_old_reports_and_distinct_peaks(self):
        self.assertNotIn("stages_ms", verify_worker(WORKER + PEAK, 1)["residence"])
        result = verify_worker(WORKER + PEAK + STAGES, 1)
        self.assertEqual(result["video_ms"], 4)
        self.assertEqual(result["residence"]["stages_ms"], dict(video=1.5, audio=.5, output=1))

    def test_require_one_matching_frame_and_work_total(self):
        for text in (STAGES, PEAK + STAGES * 2, PEAK + STAGES.replace("frame 2", "frame 1"),
                     PEAK + STAGES.replace("1.500", "1.503"), PEAK + STAGES.replace("AAC", "aac")):
            with self.assertRaisesRegex(ValueError, "residence stages"):
                verify_worker(WORKER + text, 1)

    def test_same_frame_requires_same_stages_even_with_equal_totals(self):
        peak = PEAK.replace("frame 2", "frame 1").replace("9.000", "5.000").replace("3.000", "7.000")
        stages = STAGES.replace("frame 2", "frame 1").replace("1.500", "5.500")
        with self.assertRaisesRegex(ValueError, "inconsistent residence stages"):
            verify_worker(WORKER + peak + stages, 1)
