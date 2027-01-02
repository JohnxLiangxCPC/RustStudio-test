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
            for key in ("cycles", "xruns", "gaps", "return_cycles"):
                self.assertEqual(track[key], detailed[name][key])
            self.assertEqual(track["windows"][0]["wake_stats"], detailed[name]["wake_stats"])
        for private in ("unrelated", "ruststudio-", "1000000000"):
            self.assertNotIn(private, json.dumps(result))

    def test_return_and_following_are_independent_across_windows(self):
        self.rows[-1:-1] = [dict(self.rows[26], nsec=1_030_000_000), self.rows[27],
                            dict(self.rows[29], xrun_count=79)]
        with patch.object(windows, "WINDOW", 480):
            mic = windows.report(self.text, self.rows)["microphone"]
        self.assertEqual(mic["return_cycles"], [dict(cycle=2, returning=1, following=2)])
        self.assertEqual([w["xruns"] for w in mic["windows"]], [0, 1, 1, 2])
        del self.rows[19]
        mic = windows.report(self.text, self.rows)["microphone"]
        self.assertEqual(mic["return_cycles"], [dict(cycle=2, returning=None, following=2)])

    def test_only_return_neighbours_are_retained(self):
        track = windows.Track("microphone", "ruststudio-mic", self.text)
        for i in range(500):
            track.add(2, dict(driver=2, stamp=10**9+i*10**7, duration=480, rate="1/48000",
                              inputs={"ruststudio-mic": i}, followers={"ruststudio-mic": {}}))
        self.assertEqual(set(track.nearby), {1, 2, 3})
        self.assertTrue(all(set(row) == {"stamp", "duration", "inputs"} for row in track.nearby.values()))
        self.assertEqual(len(track.positions), 2)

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

    def test_profiler_rejects_clock_and_driver_faults_separately(self):
        for i, change, reason in ((12, dict(id=7), "mismatched driver"),
                                  (11, dict(rate="1/96000"), "driver rate"),
                                  (11, dict(duration=0), "zero driver duration"),
                                  (11, dict(nsec=self.rows[1]["nsec"]), "non-increasing driver clock")):
            rows = self.rows.copy()
            rows[i] = dict(rows[i], **change)
            with self.assertRaisesRegex(ValueError, reason):
                windows.report(self.text, rows)

    def bounded_log(self):
        rows = ["system input: 300 packets, forward gaps 67, widest 480 frames, overlaps 0",
                "system gap trace: 64 intervals, 3 omitted", "system gap positions: 64 from mix start"]
        for i in range(64):
            rows.extend([f"system gap position: {i} starts {i*1000+4} for 480 frames",
                         "system gap cycles: 48000 to 48960, missing 480 input frames",
                         f"system gap dispatch: {i} unavailable"])
        return "\n".join(rows) + "\n" + self.text[self.text.index("microphone gap trace:"):]

    def test_omissions_only_disable_ownership_for_the_affected_channel(self):
        text = self.bounded_log()
        with self.assertRaises(ValueError):
            recording_xruns.report(text, self.rows)
        result = windows.report(text, self.rows)
        self.assertEqual(result["system"]["omitted_gaps"], 3)
        self.assertIsNone(result["system"]["return_cycles"])
        self.assertEqual(result["microphone"]["return_cycles"], [dict(cycle=2, returning=1, following=None)])
        self.assertEqual(len(result["system"]["gaps"]), 64)
        self.assertEqual(result["system"]["gaps"][0]["xrun_delta"], 0)
        self.assertEqual(result["microphone"]["omitted_gaps"], 0)
        self.assertEqual(result["microphone"]["xruns"], 2)
        ranges = result["mix_loss"]["ranges"]
        self.assertEqual(sum(r["frames"] for r in ranges), 20)
        self.assertEqual(ranges[1]["system"], dict(packet="unseen", gaps=None))
        self.assertEqual(ranges[1]["microphone"], dict(packet="unseen", gaps=[0]))
        self.assertTrue(all(r["system"]["gaps"] is None for r in ranges if "system" in r))

    def bounded_wait_log(self):
        zero = "elapsed 10000000 ns, CPU 100 ns, runnable wait 0 ns, timeslices 1"
        full = zero.replace("wait 0 ns", "wait 2666667 ns")
        text = self.bounded_log().replace("dispatch: 0 unavailable", "dispatch: 0 "+zero)
        text = text.replace("dispatch: 1 unavailable", "dispatch: 1 "+full)
        text += "".join(f"\nsystem gap buffer: {i} prior 128 frames held 200 ns, next dequeue 10 ns after return"
                        f"\nsystem gap handoff: {i} prior producer 1 ns consumer 2 ns, "
                        "next held 2 ns producer 2 ns consumer 1 ns"
                        for i in range(64))
        text += ("\nsystem raw gap runnable wait: below prior duration 2 gaps 608 frames, "
                 "at least prior duration 2 gaps 736 frames, unavailable 63 gaps 30240 frames"
                 "\nsystem raw gap frames: 31584 total, 0 matching both driver and cycle, gap count 0")
        return text

    def test_wait_totals_preserve_unknown_gaps_beyond_the_retained_prefix(self):
        text = self.bounded_wait_log()
        result = windows.report(text, self.rows)
        summary = result["system"]["raw_gap_waits"]
        self.assertNotIn("relative_peak", summary)
        self.assertEqual(summary["omitted"], dict(below=dict(gaps=1, frames=128),
                                                  reached=dict(gaps=1, frames=256),
                                                  unavailable=dict(gaps=1, frames=480)))
        self.assertEqual(summary["total"]["unavailable"], dict(gaps=63, frames=30240))
        self.assertNotIn("raw_gap_waits", result["microphone"])
        self.assertNotIn("raw_gap_waits", result["system"]["windows"][0])
        for old, new in [("608 frames", "576 frames"), ("736 frames", "961 frames"),
                         ("31584", "31585"), ("63 gaps", "62 gaps"), ("widest 480", "widest 512"),
                         ("2666667", "2666666"), ("buffer: 2 ", "buffer: 1 "), ("prior 128", "prior 0")]:
            with self.subTest(change=new), self.assertRaises(ValueError):
                windows.report(text.replace(old, new), self.rows)

    def test_ready_counts_and_maxima_must_fit_omitted_pairs(self):
        from full_hd_pairs import check_ready_prefix
        kept = dict(pairs=64, measured=62, positive=2, polls=3, wall_ns=12, cpu_ns=6, peak_ns=8, max_result=1)
        total = dict(pairs=66, measured=63, positive=3, polls=4, wall_ns=22, cpu_ns=7, peak_ns=10, max_result=2)
        check_ready_prefix(total, kept, 2)
        check_ready_prefix(kept, kept, 0)
        for bad in (dict(measured=62), dict(positive=2), dict(wall_ns=21), dict(peak_ns=9),
                    dict(cpu_ns=17), dict(polls=3), dict(pairs=65), dict(max_result=0)):
            with self.assertRaises(ValueError):
                check_ready_prefix(dict(total, **bad), kept, 2)
        with self.assertRaises(ValueError):
            check_ready_prefix(dict(kept, max_result=2), kept, 0)

    def test_ready_observations_require_a_positive_result_on_the_same_gap(self):
        poll = ("system gap poll: 0 1 intervening, before final poll 3000000 ns, until dequeue 100 ns, "
                "intervening time 3000000 ns, intervening work 0 callbacks 0 timeouts 7 ns CPU "
                "(callback polls 0 ns, timeout polls 0 ns), elapsed callback polls 0 ns (before first 0 ns), "
                "timeout polls 0 ns, interrupted 0, intervening SPA before/wait 0/0 0/0 2/2666667 ns")
        line = ("\nsystem gap ready: 0 1 polls without audio callback, max result 2, "
                "elapsed 3000000 ns, CPU 7 ns, wait 2666667 ns")
        def classify(text):
            polls, ready, _ = windows.poll_observations(text, "system", [3000100], 0)
            return windows.earlier_event(polls[0], 128, ready[0])
        self.assertEqual(classify(poll+line), ("ready", "reached"))
        self.assertEqual(classify(poll), ("other", "reached"))
        self.assertEqual(classify(poll.replace("interrupted 0", "interrupted 1")), ("interrupted", "reached"))
        for bad in (poll+line*2, poll+line.replace("wait 2666667", "wait 2666666"),
                    poll.replace("interrupted 0", "interrupted 1")+line, poll+"\nsystem ready pairs: gap"):
            with self.assertRaises(ValueError):
                classify(bad)

    def test_ready_order_receives_validated_intervening_count(self):
        text = ("system gap poll: 0 2 intervening, before final poll 400 ns, until dequeue 100 ns, "
                "intervening time 400 ns, intervening work 1 callbacks 0 timeouts 9 ns CPU "
                "(callback polls 2 ns, timeout polls 0 ns), elapsed callback polls 100 ns (before first 50 ns), "
                "timeout polls 0 ns, interrupted 0, intervening SPA before/wait 2/30 0/0 2/200 ns\n"
                "system gap ready: 0 1 polls without audio callback, max result 2, "
                "elapsed 300 ns, CPU 7 ns, wait 200 ns\n"
                "system gap ready order: 0 before callback")

        def read(value):
            polls, ready, _ = windows.poll_observations(value, "system", [500], 0)
            self.assertEqual(windows.earlier_event(polls[0], 128, ready[0]), ("multiple", None))
            return ready[0]

        self.assertIs(read(text)["before_callback"], True)
        self.assertIs(read(text.replace("before callback", "after callback"))["before_callback"], False)
        self.assertNotIn("before_callback", read(text.split("\nsystem gap ready order")[0]))
        extra = text.replace("2 intervening", "3 intervening").replace("0 timeouts", "1 timeouts")
        with self.assertRaisesRegex(ValueError, "ready order"):
            read(extra)
        with self.assertRaisesRegex(ValueError, "ready order"):
            read(text.replace("order: 0", "order: 1"))

    def test_earlier_event_requires_exactly_one_poll_and_an_explicit_route(self):
        for n, kind in ((0, "none"), (1, "unknown"), (2, "multiple")):
            self.assertEqual(windows.earlier_event(dict(intervening_polls=n), 128), (kind, None))
        work = dict(with_callback=1, timeouts=0, cpu_ns=0)
        poll = dict(intervening_polls=1, intervening_ns=3_000_000, intervening_work=work)
        self.assertEqual(windows.earlier_event(poll, 128), ("unknown_callback", "unavailable"))
        for route, label in (("peer", "unknown_callback"), ("peer_pcm", "peer_pcm"),
                             ("peer_empty", "peer_empty"), ("no_buffer", "local_skip"),
                             ("no_buffer+peer_pcm", "local_skip_with_peer_pcm")):
            self.assertEqual(windows.earlier_event(dict(poll, route_callbacks=[route]), 128), (label, "unavailable"))
        work.update(with_callback=0, timeouts=1)
        self.assertEqual(windows.earlier_event(poll, 128), ("timeout", "unavailable"))
        work.update(timeouts=0)
        self.assertEqual(windows.earlier_event(poll, 128), ("other", "unavailable"))

    def test_earlier_spa_wait_uses_the_input_period_and_preserves_zero(self):
        work = dict(with_callback=1, timeouts=0, cpu_ns=0, callback_poll_cpu_ns=0, timeout_cpu_ns=0,
                    callback_poll_ns=3_000_000, before_callback_ns=2_900_000, timeout_ns=0, interrupted=0,
                    callback_before_wait_ns=0, timeout_before_wait_ns=0, timeout_wait_ns=0,
                    other_before_wait_ns=0, other_wait_ns=0)
        poll = dict(intervening_polls=1, intervening_ns=3_000_000, intervening_work=work,
                    route_callbacks=["peer_pcm"])
        for ns, label in ((0, "below"), (2_666_666, "below"), (2_666_667, "reached")):
            work["callback_wait_ns"] = ns
            self.assertEqual(windows.earlier_event(poll, 128), ("peer_pcm", label))
        work["callback_wait_ns"] = 2_900_001
        with self.assertRaises(ValueError):
            windows.earlier_event(poll, 128)

    def test_final_events_subtract_only_retained_short_runnable_waits(self):
        base = self.bounded_wait_log().replace("dequeue 10 ns", "dequeue 3000001 ns")
        measured = ("0 intervening, before final poll 0 ns, until dequeue 3000000 ns, "
                    "first callback 2666667 ns, callback relative to cycle 1 to 2 ns, "
                    "input after first 1 ns, CPU before callback unavailable, "
                    "SPA before/wait/after 0/2666667/0 ns, CPU unavailable")
        base += "".join(f"\nsystem gap poll: {i} {measured if i == 0 else 'unavailable'}" for i in range(64))
        line = ("\nsystem raw gap final event wait with short runnable wait: below prior duration 1 gaps 128 frames, "
                "at least prior duration 1 gaps 480 frames, unavailable 0 gaps 0 frames")
        def events(text):
            return windows.report(text, self.rows)["system"]["raw_gap_waits"]["final_events"]
        self.assertEqual(events(base+line)["omitted"]["below"], dict(gaps=1, frames=128))
        self.assertEqual(events(base+line)["omitted"]["reached"], dict(gaps=0, frames=0))
        self.assertEqual(events(base+line)["retained_earlier"], {})
        fast = base.replace("0/2666667/0", "0/2666666/1")
        both = line.replace("1 gaps 128", "2 gaps 608").replace("1 gaps 480", "0 gaps 0")
        self.assertEqual(events(fast+both)["retained_earlier"], {"none": dict(gaps=1, frames=480)})
        unknown = line.replace("1 gaps 480 frames, unavailable 0 gaps 0", "0 gaps 0 frames, unavailable 1 gaps 480")
        self.assertEqual(events(base.replace(measured, "unavailable")+unknown)["total"]["unavailable"]["frames"], 480)
        for bad in (base+line*2, self.bounded_log()+line, base+unknown, base+line.replace("128 frames", "129 frames"),
                    base.replace("poll: 5 ", "poll: 6 ")+line, base.replace("0/2666667/0", "0/2666666/1")+line,
                    base+line.replace("1 gaps 128", "2 gaps 128"), base+line.replace("128 frames", "127 frames")
                    .replace("480 frames", "481 frames")):
            with self.assertRaises(ValueError):
                events(bad)

    def test_other_waits_separate_ready_returns_from_interrupts_and_legacy_data(self):
        def poll(n, interrupted):
            work = dict(with_callback=1, timeouts=1)
            if interrupted is not None:
                work["interrupted"] = interrupted
            return dict(intervening_polls=n+2, intervening_work=work)

        polls = [poll(1, 0), poll(1, 1), poll(3, 1), poll(1, None), poll(1, 0), poll(0, 0)]
        durations = [2666667, 2666666, 4000000, 0, 4, 0]
        retained = [(i, 128, [1, 2, 3, n, 4, 5, 6]) for i, n in enumerate(durations)]
        ready = [dict(wait_ns=2666667, count=1, max_result=2), None,
                 dict(wait_ns=2500000, count=2, max_result=3), None, None, None]
        gaps = [dict(xrun_delta=1, mix_overlap=128, frames=128), dict(xrun_delta=0), {}, {}, {}, {}]
        totals = dict(measured=0, groups=[0]*3, polls=[0]*2, ns=[0]*2, reached=[0]*2)
        groups = windows.other_poll_waits(retained, polls, ready, gaps, observed=totals)
        self.assertEqual(totals, dict(measured=4, groups=[1, 1, 1], polls=[3, 2],
                                      ns=[5166667, 4166666], reached=[1, 0]))
        self.assertEqual(groups["ready"], dict(gaps=1, polls=1, wait_ns=2666667, reached=1, ready_ns=2666667,
                                               interrupted_ns=0, interrupted_polls=0, max_result=2,
                                               rise=1, mix_known=1, mix_positive=1))
        self.assertEqual(groups["interrupted"]["reached"], 0)
        self.assertEqual(groups["interrupted"]["flat"], 1)
        self.assertEqual(groups["mixed"]["ready_ns"], 2500000)
        self.assertEqual(groups["mixed"]["interrupted_ns"], 1500000)
        self.assertEqual(groups["mixed"]["unmatched"], 1)
        self.assertEqual(groups["unknown"], dict(gaps=2, polls=2, wait_ns=4, reached=0, unmatched=2))
        for bad in [dict(wait_ns=None), dict(wait_ns=2666666), dict(count=2)]:
            with self.assertRaises(ValueError):
                windows.other_poll_waits(retained, polls, [dict(ready[0], **bad)]+ready[1:], gaps)
        with self.assertRaises(ValueError):
            windows.other_poll_waits(retained, polls, ready, [dict(gaps[0], mix_overlap=129)]+gaps[1:])

    def test_before_wait_preserves_each_intervening_poll_class(self):
        poll = dict(intervening_ns=50, intervening_polls=3, before_final_poll_ns=58,
                    spa_phases=dict(before=dict(wall_ns=2)))
        self.assertIsNone(windows.before_parts(poll, 70))
        poll["intervening_work"] = dict(
            with_callback=1, timeouts=1, interrupted=0, cpu_ns=3, callback_poll_cpu_ns=1, timeout_cpu_ns=1,
            callback_poll_ns=20, before_callback_ns=16, timeout_ns=22,
            callback_before_wait_ns=2, callback_wait_ns=12, timeout_before_wait_ns=1, timeout_wait_ns=20,
            other_before_wait_ns=2, other_wait_ns=5)
        self.assertEqual(windows.before_parts(poll, 70), [10, 12, 20, 5, 13, 8, 2])
        with self.assertRaises(ValueError):
            windows.before_parts(poll, 59)
        poll["intervening_ns"] = None
        self.assertIsNone(windows.before_parts(poll, 70))

    def test_dequeue_phases_include_callback_to_dequeue_and_unknown_observations(self):
        # Dequeue to dequeue is 6,000,201 ns. Only the first 4,000,000 ns of the
        # final poll reach the shared callback, followed by another 2,000,000 ns.
        base = self.bounded_wait_log().replace("buffer: 0 prior 128 frames held 200 ns, next dequeue 10 ns",
                                               "buffer: 0 prior 128 frames held 200 ns, next dequeue 6000001 ns")
        measured = ("0 intervening, before final poll 0 ns, until dequeue 6000000 ns, "
                    "first callback 4000000 ns, callback relative to cycle 1 to 2 ns, "
                    "input after first 1 ns, CPU before callback unavailable, "
                    "SPA before/wait/after 1000000/2333333/666667 ns, CPU unavailable")
        base += "".join(f"\nsystem gap poll: {i} {measured if i == 0 else 'unavailable'}" for i in range(64))
        base += ("\nsystem raw gap final event wait with short runnable wait: below prior duration 1 gaps 480 frames, "
                 "at least prior duration 1 gaps 128 frames, unavailable 0 gaps 0 frames"
                 "\nsystem dequeue: 2 late intervals, 2 with timestamp gaps, max excess 9000 us"
                 "\nsystem delivery: 1 late intervals, 1 with timestamp gaps, max excess 9000 us"
                 "\nsystem raw gap late intervals with short runnable wait: dequeue only 1, delivery only 0, both 1, neither 0"
                 "\nsystem raw gap late intervals with long runnable wait: dequeue only 0, delivery only 0, both 0, neither 2"
                 "\nsystem raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 0, both 0, neither 63")
        label = "\nsystem late dequeue at raw gaps with short runnable wait: "
        line = (label+"measured 2 of 2, before/in/after final event wait 1000201/7333333/2666667 ns total, "
                "at least prior duration 0/1/1")

        def result(text):
            return windows.report(text, self.rows)["system"]["raw_gap_waits"]

        self.assertNotIn("dequeue_phases", result(base))
        tail = dict(gaps=1, measured=1, ns=[0, 5000000, 0], reached=[0, 1, 0])
        self.assertEqual(result(base+line)["dequeue_phases"]["omitted"], tail)
        prefix = ("\nsystem late dequeue before final wait: measured 2 of 2, prior packet 201 ns, "
                  "intervening waits callback/timeout/other 0/0/0 ns, other poll work 0 ns, between polls 0 ns, "
                  "setup 1000000 ns, at least prior duration 0/0/0/0/0/0/0")
        source = base.replace("until dequeue 6000000 ns,", "until dequeue 6000000 ns, intervening time 0 ns,")
        detail = result(source+line+prefix)["dequeue_phases"]
        self.assertEqual(detail["retained_other"], {})
        other = ("\nsystem late dequeue other waits: measured 2 of 2, ready/interrupted/mixed gaps 1/0/0, "
                 "ready/interrupted polls 1/0, wait 0/0 ns, at least prior duration 0/0")
        parsed = result(source+line+prefix+other)["dequeue_phases"]
        self.assertEqual(parsed["omitted"]["other_waits"],
                         dict(measured=1, groups=[1, 0, 0], polls=[1, 0], ns=[0, 0], reached=[0, 0]))
        for bad in (other*2, other.replace("2 of 2", "0 of 2"), other.replace("1/0/0", "2/0/0"),
                    other.replace("polls 1/0", "polls 0/0"), other.replace("0/0 ns", "0/1 ns")):
            with self.assertRaises(ValueError):
                result(source+line+prefix+bad)
        with self.assertRaises(ValueError):
            result(source+line+other)
        self.assertEqual(detail["total"]["before_wait"]["ns"], [201, 0, 0, 0, 0, 0, 1000000])
        self.assertEqual(detail["omitted"]["before_wait"], dict(measured=1, ns=[0]*7, reached=[0]*7))
        for bad in (prefix*2, prefix.replace("201 ns", "202 ns"), prefix.replace("2 of 2", "2 of 3"),
                    prefix.replace("201 ns", "200 ns").replace("setup 1000000", "setup 1000001"),
                    prefix.replace("0/0/0/0/0/0/0", "0/0/0/0/0/0/1")):
            with self.assertRaises(ValueError):
                result(source+line+bad)
        with self.assertRaises(ValueError):
            result(source+prefix)
        missing = base.replace(measured, "unavailable").replace("below prior duration 1 gaps 480 frames",
                                                               "below prior duration 0 gaps 0 frames")
        missing = missing.replace("128 frames, unavailable 0 gaps 0 frames", "128 frames, unavailable 1 gaps 480 frames")
        part = (label+"measured 1 of 2, before/in/after final event wait 0/5000000/0 ns total, "
                "at least prior duration 0/1/0")
        self.assertEqual(result(missing+part)["dequeue_phases"]["omitted"], tail)
        for bad in (line*2, part, line.replace("of 2", "of 3"), line.replace("0/1/1", "0/0/1"),
                    line.replace("0/1/1", "1/1/1"), line.replace("1000201", "1000200"),
                    line.replace("7333333", "2333334"), line.replace("2666667", "2666666")):
            with self.assertRaises(ValueError):
                result(base+bad)
        with self.assertRaises(ValueError):
            result(self.bounded_wait_log()+line)

    def test_raw_lateness_groups_cross_check_retained_packets_and_omitted_remainder(self):
        base = self.bounded_wait_log()
        counts = ("\nsystem dequeue: 3 late intervals, 2 with timestamp gaps, max excess 9000 us"
                  "\nsystem delivery: 2 late intervals, 2 with timestamp gaps, max excess 9000 us")
        rows = ("\nsystem raw gap late intervals with short runnable wait: dequeue only 1, delivery only 0, both 0, neither 1"
                "\nsystem raw gap late intervals with long runnable wait: dequeue only 0, delivery only 1, both 0, neither 1"
                "\nsystem raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 0, both 1, neither 62")
        source = windows.report(base+counts+rows, self.rows)["system"]
        groups = source["raw_gap_waits"]["late"]
        self.assertEqual(groups["below"], dict(total=[1, 0, 0, 1], omitted=[1, 0, 0, 0]))
        self.assertEqual(groups["reached"]["omitted"], [0, 1, 0, 0])
        self.assertEqual(groups["unavailable"]["omitted"], [0, 0, 1, 0])
        self.assertNotIn("late", source["windows"][0])
        self.assertNotIn("late", windows.report(base+counts, self.rows)["system"]["raw_gap_waits"])
        for bad in (self.bounded_log()+rows, base+rows, base+counts+rows*2,
                    base+counts+rows.replace("long runnable", "short runnable"),
                    base+counts+rows.replace("neither 62", "neither 61"),
                    base+counts+rows.replace("both 1, neither 62", "both 2, neither 61"),
                    base+counts.replace("3 late", "1 late")+rows, base+counts.replace("2 with", "1 with")+rows,
                    base+counts+rows.split("\nsystem raw gap late intervals with long")[0],
                    base.replace("held 200 ns", "held 6000000 ns")+counts+rows):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_pause_totals_subtract_only_the_retained_returning_markers(self):
        text = self.bounded_wait_log()
        for i in range(64):
            mark = "true" if i == 1 else "false"
            reasons = "empty_sized+pause" if i == 1 else "none"
            text += (f"\nsystem gap native: {i} packet {3*i} driver unknown, available 0 to 1, "
                     f"discontinuity true to {mark}, reasons pause to {reasons}, empty untraced")
        line = "\nsystem raw gap stream pauses: 3 of 67 gaps"
        result = windows.report(text+line, self.rows)["system"]
        self.assertEqual(result["raw_gap_waits"]["stream_pauses"], dict(total=3, retained=1, omitted=2))
        self.assertNotIn("stream_pauses", result["windows"][0])
        self.assertNotIn("stream_pauses", windows.report(text, self.rows)["system"]["raw_gap_waits"])
        for bad in (text+line*2, text+line.replace("67", "66"), text+line.replace("3 of", "0 of"),
                    text+line.replace("3 of", "5 of"), text.replace("native: 1 ", "native: 0 ")+line,
                    text.replace("to true, reasons", "to false, reasons")+line, self.bounded_log()+line):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_delayed_dispatch_keeps_omitted_and_retained_short_waits_separate(self):
        text = self.bounded_wait_log()
        line = "\nsystem raw gap short wait dispatch: at least two prior durations 2 gaps 608 frames"
        summary = windows.report(text+line, self.rows)["system"]["raw_gap_waits"]
        self.assertEqual(summary["delayed"], dict(total=dict(gaps=2, frames=608),
                                                  omitted=dict(gaps=1, frames=128)))
        self.assertEqual(summary["omitted"]["below"], dict(gaps=1, frames=128))
        self.assertNotIn("delayed", windows.report(text, self.rows)["system"]["raw_gap_waits"])
        for bad in (text+line*2, self.bounded_log()+line, text+line+" extra",
                    text+line.replace("608", "607"), text+line.replace("2 gaps", "3 gaps"),
                    text+line.replace("2 gaps 608", "0 gaps 0")):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_dispatch_uses_exact_packet_duration_and_excludes_long_waits(self):
        text = self.bounded_wait_log().replace("elapsed 10000000", "elapsed 5333334")
        line = "\nsystem raw gap short wait dispatch: at least two prior durations 1 gaps 480 frames"
        delays = windows.report(text+line, self.rows)["system"]["raw_gap_waits"]["delayed"]
        self.assertEqual(delays["omitted"], dict(gaps=0, frames=0))
        with self.assertRaises(ValueError):
            windows.report(text.replace("5333334", "5333333")+line, self.rows)
        short = text.replace("5333334", "5333333")+line.replace("1 gaps 480", "0 gaps 0")
        self.assertEqual(windows.report(short, self.rows)["system"]["raw_gap_waits"]["delayed"]["total"]["gaps"], 0)

    def test_hidden_short_wait_peak_must_fit_one_dispatch_group(self):
        text = self.bounded_wait_log().replace("wait 2666667", "wait 10")
        text = text.replace("2 gaps 608", "4 gaps 1344").replace("2 gaps 736", "0 gaps 0")
        text += ("\nsystem raw gap short wait dispatch: at least two prior durations 3 gaps 1088 frames"
                 "\nsystem raw gap peak relative wait: index 65, measured 4 gaps, "
                 "100 ns, prior 128 frames, width 256 frames")
        for width in (128, 256):
            result = windows.report(text.replace("width 256", f"width {width}"), self.rows)
            self.assertFalse(result["system"]["raw_gap_waits"]["relative_peak"]["retained"])
        with self.assertRaises(ValueError):
            windows.report(text.replace("width 256", "width 192"), self.rows)

    def test_omitted_peak_reserves_width_without_fabricating_a_timestamp(self):
        text = self.bounded_wait_log()
        line = ("\nsystem raw gap peak relative wait: index 65, measured 4 gaps, "
                "3000000 ns, prior 128 frames, width 256 frames")
        result = windows.report(text + line, self.rows)["system"]
        summary = result["raw_gap_waits"]
        self.assertEqual(summary["relative_peak"], dict(index=65, measured=4, wait_ns=3000000,
                                                        prior_frames=128, frames=256, retained=False))
        self.assertEqual(summary["omitted"]["reached"], dict(gaps=1, frames=256))
        self.assertEqual(len(result["gaps"]), 64)
        self.assertNotIn("relative_peak", result["windows"][0])
        for old, new in (("65,", "67,"), ("65,", "0,"), ("4 gaps", "5 gaps"),
                         ("3000000", "2666667"), ("3000000", "2666666"),
                         ("3000000", str(2**64)), ("prior 128", "prior 0"),
                         ("width 256", "width 255"), ("width 256", "width 481")):
            with self.subTest(change=new), self.assertRaises(ValueError):
                windows.report(text + line.replace(old, new), self.rows)
        for bad in (text + line*2, self.bounded_log() + line, text + line + " extra"):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_retained_peak_checks_ratio_and_original_index(self):
        text = self.bounded_wait_log()
        line = ("\nsystem raw gap peak relative wait: index 1, measured 4 gaps, "
                "2666667 ns, prior 128 frames, width 480 frames")
        summary = windows.report(text + line, self.rows)["system"]["raw_gap_waits"]
        self.assertTrue(summary["relative_peak"]["retained"])
        # A longer absolute wait can be smaller in packet periods.
        candidate = line.replace("index 1", "index 65").replace("width 480", "width 256")
        candidate = candidate.replace("prior 128", "prior 256")
        with self.assertRaisesRegex(ValueError, "earlier tied"):
            windows.report(text + candidate.replace("2666667", "5333334"), self.rows)
        shorter = candidate.replace("prior 256", "prior 255").replace("2666667", "5312500")
        with self.assertRaisesRegex(ValueError, "larger"):
            windows.report(text + shorter, self.rows)
        with self.assertRaisesRegex(ValueError, "disagrees"):
            windows.report(text + line.replace("2666667", "2666668"), self.rows)

    def test_complete_trace_must_leave_zero_unlocated_frames(self):
        text = self.text + ("\nsystem input: 3 packets, forward gaps 1, widest 480 frames, overlaps 0"
                            "\nsystem gap buffer: 0 prior 480 frames held 10 ns, next dequeue 50 ns after return"
                            "\nsystem gap handoff: 0 prior producer 1 ns consumer 2 ns, "
                            "next held 2 ns producer 2 ns consumer 1 ns"
                            "\nsystem raw gap runnable wait: below prior duration 1 gaps 480 frames, "
                            "at least prior duration 0 gaps 0 frames, unavailable 0 gaps 0 frames")
        coverage = windows.report(text, self.rows)["system"]["raw_gap_waits"]
        self.assertTrue(all(row == dict(gaps=0, frames=0) for row in coverage["omitted"].values()))
        peak = ("\nsystem raw gap peak relative wait: index 0, measured 1 gaps, "
                "0 ns, prior 480 frames, width 480 frames")
        data = windows.report(text + peak, self.rows)["system"]["raw_gap_waits"]
        self.assertEqual(data["relative_peak"]["wait_ns"], 0)
        with self.assertRaises(ValueError):
            windows.report(text.replace("1 gaps 480", "1 gaps 481"), self.rows)

    def test_retained_prefix_needs_independent_totals_and_all_rows(self):
        text = self.bounded_log()
        for invalid in (text.split("\n", 1)[1], text.replace("67,", "64,"),
                        text.replace("64 from", "63 from"), text.replace("300 packets", "2 packets"),
                        text.replace("3 omitted", "0 omitted"), text.replace("64 intervals", "63 intervals"),
                        text.replace("dispatch: 63", "dispatch: 64"), text.replace("position: 63", "bad: 63")):
            with self.assertRaises(ValueError):
                windows.report(invalid, self.rows)

    def test_split_on_mixer_time_not_driver_origin_or_repeated_gap(self):
        with patch.object(windows, "WINDOW", 455):
            summary = windows.report(self.text, self.rows)["mix_windows"]
        self.assertEqual([(w["start"], w["end"], w["system_only"], w["microphone_only"], w["shared"])
                          for w in summary], [(0, 455, 10, 0, 1), (455, 910, 0, 4, 5), (910, 1000, 0, 0, 0)])
        self.assertEqual(summary[2]["groups"], [])
        shared = summary[0]["groups"][1]
        self.assertEqual(shared, dict(frames=1, system=dict(match="unique", xrun="flat", wait="zero"),
                                     microphone=dict(match="unique", xrun="rise", wait="unknown")))
        self.assertEqual(shared, summary[1]["groups"][0])
        self.assertEqual(summary[1]["groups"][1]["system"], dict(match="unmatched", xrun=None, wait=None))

    def test_return_groups_split_shared_loss_once_across_mixer_boundary(self):
        for i in (1, 6):
            self.rows[-1:-1] = [dict(self.rows[i], nsec=1_030_000_000), self.rows[i+1],
                                dict(self.rows[i+3], xrun_count=76 if i == 1 else 78)]
        with patch.object(windows, "WINDOW", 455):
            summary = windows.report(self.text, self.rows)["mix_windows"]
        self.assertEqual([sum(g["frames"] for g in row["return_groups"]) for row in summary], [11, 9, 0])
        shared = [g for row in summary for g in row["return_groups"] if g["system"] and g["microphone"]]
        self.assertEqual(sum(g["frames"] for g in shared), 6)
        self.assertEqual(shared[0]["system"], dict(match="unique", xrun="flat", wait="zero",
                                                   returning="flat", following="rise"))
        self.assertEqual(shared[0]["microphone"], dict(match="unique", xrun="rise", wait="unknown",
                                                       returning="rise", following="rise"))
        self.assertEqual(shared[-1]["system"], dict(match="unmatched", xrun=None, wait=None))

    def test_grouping_preserves_unknown_and_omitted_edges(self):
        row = windows.report(self.bounded_log(), self.rows)["mix_windows"][0]
        shared = row["return_groups"][1]
        self.assertEqual(shared["system"], dict(match="incomplete", xrun=None, wait=None))
        self.assertEqual(shared["microphone"]["returning"], "rise")
        self.assertEqual(shared["microphone"]["following"], "unknown")

    def test_period_boundary_and_unknown_timing(self):
        timings = """
system gap buffer: 0 prior 480 frames held 1 ns, next dequeue 20000000 ns after return
system gap handoff: 0 prior producer 1 ns consumer 2 ns, next held 2 ns producer 2 ns consumer 1 ns"""
        for ns, suffix, expected in [(1, "", "positive"), (9999999, timings, "short"), (10000000, timings, "long")]:
            text = self.text.replace("wait 0 ns", f"wait {ns} ns") + suffix
            row = windows.report(text, self.rows)["mix_windows"][0]
            self.assertEqual(row["groups"][0]["system"]["wait"], expected)
            self.assertEqual(row["return_groups"][0]["system"]["wait"], expected)
        with self.assertRaises(ValueError):
            windows.report(self.text+timings.split("system gap handoff")[0], self.rows)

    def test_unavailable_mixer_and_truncated_or_overlapping_gap_tables(self):
        text = self.text.split("microphone mix losses:")[0] + "microphone mix losses: unavailable"
        for log in (self.text.split("system:")[0], text):
            self.assertIsNone(windows.report(log, self.rows)["mix_windows"])
        row = windows.report(self.bounded_log(), self.rows)["mix_windows"][0]
        self.assertEqual(row["groups"][0]["system"], dict(match="incomplete", xrun=None, wait=None))
        text = self.text.replace("system gap trace: 1", "system gap trace: 2") + """
system gap position: 1 starts 454 for 480 frames
system gap cycles: 48000 to 48960, missing 480 input frames
system gap dispatch: 1 unavailable"""
        row = windows.report(text, self.rows)["mix_windows"][0]
        self.assertEqual(row["groups"][1]["system"], dict(match="ambiguous", xrun=None, wait=None))
        self.assertEqual(sum(g["frames"] for g in row["groups"]), 20)

    def pulse_log(self, *, rejected=False, shared=True):
        head = self.text.split("system:")[0] + """system: 143988/144000 aligned frames, missing 12
microphone: 143992/144000 aligned frames, missing 8
Both inputs missing: 4 stereo frames
system mix losses: unavailable
system mix ranges: 2 spans
system mix range: 47996 for 8 frames
system mix range: 96004 for 4 frames
microphone mix losses: 2 spans
microphone mix loss: 47998 for 4 frames, observed
microphone mix loss: 96000 for 4 frames, unseen
"""
        rows = []
        for i, (a, b, both) in enumerate([(4, 2, 2), (4, 2, 2), (4, 4, 0)]):
            if rejected:
                row = f"Rejected pulse second {i}: system missing {a}, markers 1, microphone missing {b}, markers 0"
            else:
                row = f"Pulse second {i}: system missing {a}, microphone missing {b}"
            rows.append(row + (f", both missing {both}" if shared else ""))
        return head + "\n".join(rows)

    def test_pulse_counts_cross_check_ranges_even_without_packet_history(self):
        for rejected in (True, False):
            result = windows.report(self.pulse_log(rejected=rejected), self.rows)
            pulse = result["mix_loss"]["pulse_loss"]
            self.assertEqual(pulse["trace"], "rejected" if rejected else "regular")
            self.assertEqual(pulse["seconds"], 3)
            self.assertEqual(pulse["positions_checked"], dict(system=True, microphone=True, both=True))
            self.assertEqual(pulse["windows"], [dict(start=0, end=144000,
                missing=dict(system=12, microphone=8, both=4), any_missing=16,
                peak_shared_second=dict(second=0, frames=2))])
            self.assertEqual(result["mix_windows"][0]["shared"], 4)
            self.assertEqual(recording_xruns.report(self.pulse_log(rejected=rejected), self.rows)["mix_loss"],
                             result["mix_loss"])

    def test_equal_totals_with_the_wrong_second_or_intersection_are_rejected(self):
        text = self.pulse_log()
        shifted = text.replace("second 0: system missing 4", "second 0: system missing 3").replace(
            "second 1: system missing 4", "second 1: system missing 5")
        moved = text.replace("both missing 2", "both missing 1", 1).replace("both missing 0", "both missing 1")
        for bad in (shifted, moved, text.replace("second 1", "second 0"), text.split("\nPulse second 2")[0],
                    text.replace(", both missing 0", ""), text+"\nRejected pulse second 0: invalid",
                    text.replace("both missing 0", "both missing 3")):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_legacy_seconds_never_infer_simultaneous_loss(self):
        pulse = windows.report(self.pulse_log(shared=False), self.rows)["mix_loss"]["pulse_loss"]
        self.assertEqual(pulse["positions_checked"], dict(system=True, microphone=True, both=False))
        self.assertEqual(pulse["windows"], [dict(start=0, end=144000, missing=dict(system=12, microphone=8))])

    def test_incomplete_input_checks_only_the_available_positions(self):
        text = self.pulse_log()
        text = text[:text.index("system mix ranges:")] + text[text.index("microphone mix losses:"):]
        result = windows.report(text, self.rows)
        self.assertIsNone(result["mix_windows"])
        pulse = result["mix_loss"]["pulse_loss"]
        self.assertEqual(pulse["positions_checked"], dict(system=False, microphone=True, both=False))
        self.assertEqual(pulse["windows"][0]["any_missing"], 16)
        with self.assertRaises(ValueError):
            windows.report(text.replace("microphone missing 4", "microphone missing 3"), self.rows)

    def calibrated(self):
        return self.pulse_log() + """
Input pulses: 3 pairs at 48000 Hz, system 24000..120000, mic minus system first -48, last 24, min -48, max 96, change 72 frames
Pulse pair 0: system 24000, microphone 23952
Pulse pair 1: system 72000, microphone 72096
Pulse pair 2: system 120000, microphone 120024"""

    def test_signed_offset_and_largest_excursion_are_distinct(self):
        result = windows.report(self.calibrated(), self.rows)
        pulse = result["mix_loss"]["pulse_loss"]
        self.assertEqual(pulse["calibration"]["change_frames"], 72)
        self.assertEqual(pulse["excursion"], dict(frames=144, ms=3.0, pair=1, change_frames=144, system_frame=72000))
        self.assertEqual(pulse["windows"][0]["offset_frames"],
                         dict(first=-48, last=24, minimum=-48, maximum=96, peak_pair=1, peak_change=144))
        self.assertEqual(pulse["windows"][0]["any_missing"], 16)
        self.assertNotIn("Pulse pair", json.dumps(result))

    def test_malformed_pairing_or_marker_guard_cannot_claim_clock_change(self):
        text = self.calibrated()
        overlap = text.replace("range: 96004", "range: 71999").replace(
            "second 1: system missing 4", "second 1: system missing 8").replace(
            "second 2: system missing 4", "second 2: system missing 0")
        with self.assertRaisesRegex(ValueError, "pulse overlaps a system mixer gap"):
            windows.report(overlap, self.rows)
        for bad in (text.replace("max 96", "max 95"), text.replace("72096", "72095"),
                    text.replace("pair 1:", "pair 2:"), text.split("\nPulse pair 2")[0],
                    text.replace("Input pulses:", "Other:"), text.replace("Pulse second", "Other"),
                    self.pulse_log(rejected=True) + "\nPulse pair 0: system 24000, microphone 23952"):
            with self.assertRaises(ValueError):
                windows.report(bad, self.rows)

    def test_no_offsets_without_verified_pairs(self):
        for rejected in (True, False):
            pulse = windows.report(self.pulse_log(rejected=rejected), self.rows)["mix_loss"]["pulse_loss"]
            self.assertNotIn("calibration", pulse)
            self.assertNotIn("excursion", pulse)
            self.assertNotIn("offset_frames", pulse["windows"][0])

    def pressure_row(self):
        return dict(exit=0, offsets=[-48, 96, 24], shared_by_second=[2, 2, 0],
                    system=dict(expired=2, holes=4, underrun=6),
                    microphone=dict(expired=8, holes=0, underrun=0),
                    extended=dict(profiles=dict(system=dict(xruns=0), microphone=dict(xruns=1))))

    def test_pressure_window_checks_the_subinterval_and_signed_peak(self):
        row = self.pressure_row()
        result = windows.report(self.calibrated(), self.rows)
        summary = windows.pressure_window(result, row)
        self.assertEqual(summary["profile_xruns"]["microphone"], 2)
        self.assertEqual((summary["change_frames"], summary["peak_change"], summary["peak_pair"]), (72, 144, 1))
        self.assertEqual(sum(group["frames"] for group in summary["groups"]), 16)
        for args in (dict(shared_by_second=[2, 0, 2]), dict(offsets=[-48, 95, 24]),
                     dict(system=dict(expired=1, holes=4, underrun=6)), dict(exit=1)):
            with self.assertRaises(ValueError):
                windows.pressure_window(result, dict(row, **args))
        row["extended"]["profiles"]["microphone"]["xruns"] = 3
        with self.assertRaisesRegex(ValueError, "lost xrun"):
            windows.pressure_window(result, row)

    def test_pressure_rejection_preserves_counts_only_with_complete_positions(self):
        row = self.pressure_row()
        row["exit"] = 1
        result = windows.report(self.pulse_log(rejected=True), self.rows)
        with self.assertRaisesRegex(ValueError, "offsets on rejected"):
            windows.pressure_window(result, row)
        del row["offsets"]
        summary = windows.pressure_window(result, row)
        self.assertEqual(summary["missing"], dict(system=12, microphone=8, both=4))
        self.assertNotIn("peak_change", summary)
        legacy = windows.report(self.pulse_log(rejected=True, shared=False), self.rows)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            windows.pressure_window(legacy, row)
