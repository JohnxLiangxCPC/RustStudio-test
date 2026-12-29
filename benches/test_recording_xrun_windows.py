import io
import json
import unittest
from unittest.mock import patch

import recording_xrun_windows as windows
import recording_xruns
import test_recording_xruns


class WindowReports(unittest.TestCase):
    def setUp(self):
        example = test_recording_xruns.SavedXruns()
        example.setUp()
        self.text = example.mix_trace()
        self.rows = example.records

    def test_every_character_can_be_a_read_boundary(self):
        self.rows[3]["name"] = '測試 "}] ,"'
        data = " \n" + json.dumps(self.rows, ensure_ascii=False, indent=1) + "\r\n"
        for n in (1, 7, 200, 65536):
            self.assertEqual(list(windows.records(io.StringIO(data), n)), self.rows)
        for text in ("", "[", "null", "[,", "[{}{}]", "[{},]", "[{},,{}]", "[0]", "[{}]{}",
                     '[{"name":1', "[{}] []", "[{}]x", "[{}"):
            with self.assertRaises(ValueError):
                list(windows.records(io.StringIO(text), 2))
        with patch.object(windows, "MAX_RECORD", 12):
            for n in (1, 4096):
                with self.assertRaises(ValueError):
                    list(windows.records(io.StringIO('[{"message":"too big"}]'), n))

    def test_same_wakes_and_mixer_ranges_as_short_report(self):
        for i in range(3):
            for offset in (4, 9):
                signal = 1_000_000_100+i*10_000_000
                self.rows[offset+i*10].update(status="finished", signal=signal,
                                               awake=signal+i, finish=signal+i+1)
        detailed = recording_xruns.report(self.text, self.rows)
        result = windows.report(self.text, windows.records(io.StringIO(json.dumps(self.rows))))
        self.assertEqual(result["mix_loss"], detailed["mix_loss"])
        for name in ("system", "microphone"):
            track = result[name]
            for key in ("cycles", "xruns", "gaps"):
                self.assertEqual(track[key], detailed[name][key])
            self.assertEqual(track["windows"][0]["wake_stats"], detailed[name]["wake_stats"])
        for private in ("unrelated", "ruststudio-", "1000000000"):
            self.assertNotIn(private, json.dumps(result))

    def test_cross_window_pair_retains_previous_signal_and_counter(self):
        for i in range(3):
            for idx in (1, 6):
                self.rows[idx+10*i]["nsec"] += 299_990_000_000 if i else 0
        # Clocks now read 0, 300 and 300.01 seconds from the first sample.
        self.rows[19]["xrun_count"] = 79
        self.rows[29].update(status="finished", signal=301_000_000_010, awake=301_000_000_012,
                             finish=301_000_000_013, xrun_count=81)
        mic = windows.report(self.text, self.rows)["microphone"]
        self.assertEqual(mic["xruns"], 6)
        first, second = mic["windows"]
        self.assertEqual([first["index"], second["index"], second["first_frame"]], [0, 1, 14400000])
        self.assertEqual([second["xruns"], second["unpaired_xruns"]], [6, 4])
        self.assertEqual(second["wake_stats"]["rise"]["p50_ns"], 2)
        self.assertIsNone(mic["gaps"][0]["xrun_delta"])

    def test_window_rollover_does_not_reset_signal_history(self):
        with patch.object(windows, "WINDOW", 480):
            for index in (9, 19):
                self.rows[index].update(status="finished", signal=1_000_000_004,
                                        awake=1_000_000_005, finish=1_000_000_006)
            track = windows.report(self.text, self.rows)["microphone"]
        self.assertEqual([w["xruns"] for w in track["windows"]], [0, 1, 1])
        self.assertEqual(track["windows"][1]["wake_stats"]["rise"]["measured"], 0)

    def test_only_internal_absences_count_and_no_per_cycle_attribution(self):
        self.rows[-1:-1] = [dict(self.rows[26], nsec=1_030_000_000), self.rows[27]]
        del self.rows[19]
        mic = windows.report(self.text, self.rows)["microphone"]
        self.assertEqual((mic["visible"], mic["cycles"], mic["xruns"]), (2, 3, 2))
        self.assertEqual(mic["windows"][0]["unpaired_xruns"], 2)
        self.assertEqual(mic["windows"][0]["absent_before"], 1)
        self.assertEqual(mic["gaps"][0]["xrun_delta"], 2)

    def test_invalid_profile_or_trace_never_yields_a_partial_summary(self):
        for i, update in [(19, dict(id=99)), (26, dict(nsec=999_000_000)), (14, dict(xrun_count=0)),
                          (12, dict(id=7)), (29, dict(id=4)), (11, dict(rate="1/96000")),
                          (11, dict(nsec=40_001_000_000_000))]:
            rows = self.rows.copy()
            rows[i] = dict(rows[i], **update)
            with self.assertRaises(ValueError):
                windows.report(self.text, rows)
        for rows in (self.rows+[{}], self.rows[:10], self.rows[:-1]+[None]):
            with self.assertRaises(ValueError):
                windows.report(self.text, rows)
        with self.assertRaises(ValueError):
            windows.report(self.text.replace("0 omitted", "1 omitted"), self.rows)
