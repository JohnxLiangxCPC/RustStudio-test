import unittest

from av_markers import score
from av_sync_trial import CASES, check_result


class TrialTests(unittest.TestCase):
    @staticmethod
    def result(case):
        lead = int(case.platform == "linux")
        flashes = [240000 + lead * 1600, 336000 + lead * 1600]

        def clock(shift):
            audio = [v + offset * 48 + shift
                     for v, offset in zip(flashes, [case.initial_ms, case.final_ms])]
            return score(12, flashes, audio, audio)

        report = dict(frames=360 + lead, markers=2, segments=3, profile="1080p30",
                      continuous_tracks=clock(0), presentation=clock(case.local_shift), continuous_aac=clock(0),
                      decoder_shift_ticks=dict(left=[0, 0], right=[0, 0]),
                      within_limits=case.absolute_ok and case.change_ok)
        if case.linux_edits:
            report["edits"] = [dict(start=0, frames=241600, leading=0),
                               dict(start=241600, frames=240000, leading=3008),
                               dict(start=481600, frames=96000, leading=2368)]
        return report

    def test_linux_edit_must_include_the_carried_tail(self):
        case = next(case for case in CASES if case.linux_edits)
        report = self.result(case)
        report["edits"][1]["leading"] = 3072
        with self.assertRaisesRegex(ValueError, "edit placement"):
            check_result(case, report, 0)

    def test_require_both_clock_verdicts_and_cli_exit_code(self):
        for case in CASES:
            result = self.result(case)
            status = int(not result["within_limits"])
            check_result(case, result, status)
            with self.assertRaisesRegex(ValueError, "verdict"):
                check_result(case, result, 1 - status)
            result["continuous_tracks"]["within_limits"] = not result["within_limits"]
            with self.assertRaisesRegex(ValueError, "clock verdict"):
                check_result(case, result, status)

    def test_check_joined_audio_and_signed_channel_shifts(self):
        case = CASES[0]
        result = self.result(case)
        result["continuous_aac"]["left"]["offset_ticks"][0] = 3
        with self.assertRaisesRegex(ValueError, "decoder shift"):
            check_result(case, result, 0)
        result["decoder_shift_ticks"]["left"][0] = -3
        check_result(case, result, 0)
        result["continuous_aac"]["within_limits"] = False
        with self.assertRaisesRegex(ValueError, "clock verdict"):
            check_result(case, result, 0)

    def test_reject_missing_channel_shift_and_swapped_failure_reasons(self):
        result = self.result(CASES[0])
        result["presentation"]["right"]["offset_ticks"] = [0, 0]
        with self.assertRaisesRegex(ValueError, "offset"):
            check_result(CASES[0], result, 0)
        result = self.result(CASES[-1])
        report = result["continuous_tracks"]["left"]
        report["within_80ms"], report["within_30ms_change"] = False, True
        with self.assertRaisesRegex(ValueError, "reason"):
            check_result(CASES[-1], result, 1)
