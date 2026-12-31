import unittest

from lite_steady_tones import tone_path


class SteadyTones(unittest.TestCase):
    def setUp(self):
        self.text = ("Private tones: 3 windows, input and limited 025000\n"
                     "Private activity: 3 windows, system and microphone SSGGSS")
        self.returns = dict(system=dict(rows=[dict(start=480, frames=480, scope="matched", xruns=1),
                                             dict(start=480, frames=1, scope="matched", xruns=1)]),
                            microphone=dict(rows=[dict(start=480, frames=480, scope="outside")]))
        self.audio = dict(windows=3,
                          independent=dict(system=dict(left=[1, 2], right=[]), microphone=dict(left=[], right=[])),
                          continuous=dict(system=dict(left=[1], right=[0, 1]), microphone=dict(left=[1], right=[])))

    def test_each_speaker_has_one_first_weak_stage_and_repeated_xruns_count_once(self):
        result = tone_path(self.text, self.returns, self.audio, 1441)
        system = result["system"]
        self.assertEqual([system[k] for k in ("input", "limited", "mp4", "aac")], [1, 1, 2, 3])
        self.assertEqual([system[k] for k in ("aac_input", "aac_mix", "aac_decode", "mp4_only")], [1, 1, 1, 1])
        self.assertEqual((system["rise_window"], system["aac_partial_rise"]), (1, 2))
        self.assertEqual(result["microphone"]["aac_input"], 1)
        self.assertEqual(result["microphone"].get("aac_partial_rise", 0), 0)

    def test_clipping_excludes_trailing_partial_and_respects_half_open_start(self):
        self.returns["system"]["rows"] = [dict(start=-20, frames=500, scope="matched", xruns=1),
                                           dict(start=1440, frames=500, scope="matched", xruns=1)]
        result = tone_path(self.text, self.returns, self.audio, 1600)["system"]
        self.assertEqual((result["rise_window"], result["aac_partial_rise"]), (1, 0))

    def test_ambiguous_gap_on_mix_clock_and_separate_weak_stages(self):
        self.returns["system"]["rows"] = [dict(start=959, frames=1, scope="ambiguous")]
        result = tone_path(self.text, self.returns, self.audio, 1440)
        self.assertEqual(result["system"]["aac_by_gap"], {
            "outside": dict(windows=1, channels=1, partial=0, input=0, mix=1, decode=0),
            "ambiguous": dict(windows=1, channels=2, partial=2, input=1, mix=0, decode=1)})
        self.assertEqual(result["microphone"]["aac_by_gap"]["driver_outside"]["input"], 1)

    def test_native_speakers_use_their_own_clocks_and_retained_gap_reasons(self):
        self.returns["system"]["rows"] = [dict(start=480, frames=1, scope="irregular")]
        text = self.text+"\nPrivate native tones: 3 windows, system and microphone LR UUUUZHWPXXPP"
        result = tone_path(text, self.returns, self.audio, 1440)
        self.assertEqual(result["system"]["native"], dict(
            all=dict(U=2, Z=1, H=1, X=2), weak_input=dict(Z=1),
            weak_aac=dict(outside=dict(U=1), driver_irregular=dict(Z=1, H=1))))
        self.assertEqual(result["microphone"]["native"], dict(
            all=dict(U=2, W=1, P=3), weak_input=dict(W=1),
            weak_aac=dict(driver_outside=dict(W=1))))
        self.assertNotIn("native", tone_path(self.text, self.returns, self.audio, 1440)["system"])

    def test_reject_malformed_or_duplicate_native_traces(self):
        line = "\nPrivate native tones: 3 windows, system and microphone LR "+"P"*12
        for invalid in (line[:-1], line+"P", line[:-1]+"A", line+line, line.replace("3 windows", "2 windows")):
            with self.assertRaises(ValueError):
                tone_path(self.text+invalid, self.returns, self.audio, 1440)

    def test_overlapping_windows_count_once_and_omitted_gaps_prevent_negative_claims(self):
        self.returns["system"]["omitted"] = 1
        result = tone_path(self.text, self.returns, self.audio, 1440)["system"]
        self.assertEqual(result["aac_by_gap"]["multiple"]["channels"], 2)
        self.assertEqual(result["aac_by_gap"]["unresolved"]["channels"], 1)
        self.assertEqual(result["aac_partial_rise"], 2)

    def test_equal_counts_can_be_disjoint_and_recovery_needs_no_weak_audio(self):
        self.audio["continuous"]["system"] = dict(left=[], right=[])
        edge = dict(start=0, frames=128, scope="matched", xruns=1, wait_class="L")
        self.returns["system"].update(rows=[], omitted=1, tone_tail=dict(rows=[edge], omitted=0))
        for start, overlap in [(0, 0), (480, 1)]:
            edge["start"] = start
            row = tone_path(self.text, self.returns, self.audio, 1440)["system"]
            self.assertEqual((row["partial_input"], row["rise_window"], row["aac"]), (1, 1, 0))
            self.assertEqual(row["partial_wait"], dict(
                edges=1, omitted=0, located=overlap, new_rise=overlap, long=overlap,
                short=0, unknown=0, without_rise=1-overlap, without_gap=1-overlap))
            self.assertEqual(row["tail"]["long"], 0)

    def test_split_mixed_clocks_and_never_credit_the_following_rise(self):
        self.returns["microphone"] = dict(rows=[], omitted=3, tone_tail=dict(omitted=0, rows=[
            dict(start=480, frames=100, scope="matched", xruns=0, next_xruns=1),
            dict(start=610, frames=100, scope="ambiguous"),
            dict(start=810, frames=100, scope="ambiguous")]))
        text = self.text+"\nPrivate native tones: 3 windows, system and microphone LR PPPPPPXXPPPP"
        def check():
            return tone_path(text, self.returns, self.audio, 1440)["microphone"]

        reason = "ambiguous+flat_then_rise"
        result = check()
        self.assertEqual(result["exceptions"], dict(counts={reason: 1}, samples=[
            dict(bin=1, reason=reason, native="XX", weak=1)]))
        self.assertEqual(result["partial_wait"]["without_rise"], 1)
        row = self.returns["microphone"]["tone_tail"]["rows"][0]
        row.update(xruns=2, wait_class="S")
        self.assertEqual(check()["exceptions"]["counts"], {"ambiguous+short": 1})
        row["wait_class"] = "L"
        self.assertEqual(check()["exceptions"], dict(counts={}, samples=[]))

    def test_exception_counts_include_all_windows_but_keep_eight_samples(self):
        from lite_steady_tones import _exceptions

        partial = dict(short=0, unknown=1, without_rise=9)
        for label in ("unresolved", "outside"):
            report = _exceptions([1]*10, {1: {"unknown"}}, label, None, 0, [0]*10, partial)
            self.assertEqual(report["counts"], {label: 9, "unknown": 1})
            self.assertEqual([s["bin"] for s in report["samples"]], list(range(8)))
            self.assertIsNone(report["samples"][0]["native"])

    def test_zero_weak_bins_and_half_open_packet_boundary(self):
        self.returns["system"]["rows"] = [dict(start=-1, frames=481, scope="matched", xruns=0),
                                           dict(start=480, frames=480, scope="matched", xruns=1)]
        self.audio["continuous"]["microphone"]["left"] = []
        result = tone_path(self.text, self.returns, self.audio, 1441)
        self.assertEqual(result["microphone"]["aac_by_gap"], {})
        self.assertEqual(result["system"]["aac_by_gap"]["flat"]["channels"], 1)
        self.assertEqual(result["system"]["aac_by_gap"]["rise"]["channels"], 2)

    def test_reject_repeated_or_truncated_windows(self):
        for n in (0, 960, 1920):
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, n)
        for values in ([1, 1], [2, 1], [-1], [3]):
            self.audio["continuous"]["system"]["left"] = values
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, 1440)


class TailOverlap(unittest.TestCase):
    def test_multiple_edges_deduplicate_and_keep_only_waits_on_rising_edges(self):
        from lite_steady_tones import _correlation, _gap_windows

        def edge(index, wait, rise=1):
            return dict(start=index*480, frames=128, scope="matched", xruns=rise, wait_class=wait)
        rows = [dict(start=0, frames=128, scope="matched", xruns=1,
                     wait_ns=2666666, prior_frames=128)]
        tail = dict(omitted=0, rows=[edge(0, "L", 0), edge(1, "U"), edge(1, "L"),
                                     edge(2, "S"), edge(2, "U"), edge(3, "S")])
        labels, rises = _gap_windows(rows+tail["rows"], 4)
        self.assertEqual(_correlation(rows, tail, 4, [3, 1, 2, 3], labels, rises),
                         dict(edges=6, omitted=0, located=4, new_rise=4, long=1, short=4, unknown=1))

    def test_event_wait_is_independent_of_scheduler_wait_at_the_trace_boundary(self):
        setup = SteadyTones()
        setup.setUp()
        poll = dict(spa_phases=dict(wait=dict(wall_ns=2666666)))
        prefix = dict(start=480, frames=128, scope="matched", xruns=1,
                      wait_ns=0, prior_frames=128, packet=dict(poll=poll))
        edge = dict(start=608, frames=128, scope="matched", xruns=2, wait_class="S")
        setup.returns["system"].update(rows=[prefix], omitted=1, tone_tail=dict(rows=[edge], omitted=0))

        def check(key):
            report = tone_path(setup.text, setup.returns, setup.audio, 1440)["system"]["short_events"]
            self.assertEqual(report, dict(windows={key: 1} if key else {},
                                          weak_channels={key: 2} if key else {}, other_polls={}))

        check("unknown")
        edge["event_class"] = "S"
        check("short")
        edge["event_class"] = "L"
        check("long")
        edge["event_class"] = "U"
        poll["spa_phases"]["wait"]["wall_ns"] += 1
        check("long")
        for wait in ("U", "L"):
            edge["wait_class"] = wait
            check(None)
        edge.update(xruns=0, event_class="L")
        poll.clear()
        check("unknown")

    def test_earlier_peer_uses_only_bins_with_two_short_waits(self):
        from lite_steady_tones import _peer_class, _short_events
        from unittest.mock import patch

        poll = dict(intervening_polls=0)
        row = dict(packet=dict(poll=poll), prior_frames=128)
        self.assertEqual(_peer_class(row), "N")
        poll.update(intervening_polls=1, route_callbacks=["peer_pcm"])
        with patch("pipewire_cycles.earlier_polls") as earlier:
            for wait, key in [(None, "D"), (0, "S"), (2666666, "S"), (2666667, "L")]:
                earlier.return_value = dict(callback=dict(wait_ns=wait))
                self.assertEqual(_peer_class(row), key)
            poll["intervening_polls"] = 2
            self.assertEqual(_peer_class(row), "M")
        self.assertEqual(_peer_class(dict(wait_class="S")), "U")
        events = {i: {("S", c) for c in classes} for i, classes in enumerate(
            ("NN", "NS", "SO", "US", "LO", "L", "L", "L", "L"))}
        events[5].add(("L", "N"))
        events[6].add(("U", "N"))
        rises = {i: {"S"} for i in events}
        rises[7].add("L")
        short, peers = _short_events([1]*8+[0], rises, events, [0]*9, 7)
        self.assertEqual(short["windows"], dict(short=5, long=1, unknown=1))
        self.assertEqual(peers, dict(none=1, short=1, other=1, unknown=1, long=1))

    def test_driver_bins_omit_confirmed_rises_and_count_shared_bins_once(self):
        from lite_steady_tones import _driver_windows

        a = dict(start=-1, frames=1441, driver_clock=dict(location="ambiguous", xruns=[0, 2]))
        b = dict(start=900, frames=1200, driver_clock=dict(location="following", xruns=[1, 1]))
        report = _driver_windows([a]*7+[b], [1, 1, 1, 0, 1], {1: {"S"}})
        self.assertEqual(report["windows"], dict(ambiguous_some=1, mixed=1, following_all=1))
        self.assertEqual(report["omitted"], 2)
        self.assertEqual(report["examples"][0]["bins"], 2)
        self.assertEqual(report["examples"][0]["first"], 0)
        self.assertEqual(report["examples"][0]["last"], 2)

    def test_direct_bins_preserve_uncertainty_across_overlapping_rises(self):
        from lite_steady_tones import _gap_windows, _short_events

        rows = [dict(scope="matched", start=i*480, frames=128, xruns=1,
                     wait_class="S", event_class="S", peer_class="N", direct_phase=code)
                for i, codes in enumerate(("G", "AA", "ST", "NU", "B", "P")) for code in codes]
        del rows[6]["direct_phase"]
        events = {}
        _, rises = _gap_windows(rows, 6, events=events)
        result, peers = _short_events([1]*5+[0], rises, events, [0]*6, 5)
        self.assertEqual(peers, dict(none=5))
        self.assertEqual(result["direct"], dict(sum=1, after_wait=1, mixed=1, unknown=1, before_poll=1))

    def test_other_poll_route_and_duration_are_independent(self):
        from lite_steady_tones import _peer_class, _short_events
        from unittest.mock import patch

        poll = dict(intervening_polls=1)
        row = dict(packet=dict(poll=poll), prior_frames=128)
        self.assertEqual(_peer_class(row), "W")
        with patch("pipewire_cycles.earlier_polls") as earlier:
            for route, callbacks, timeout, interrupted, kind, code in [
                    ("peer_empty", 1, 0, 0, "callback", "E"),
                    ("no_buffer+peer_pcm", 1, 0, 0, "callback", "C"),
                    (None, 0, 1, 0, "timeout", "T"),
                    (None, 0, 0, 1, "other", "I"),
                    (None, 0, 0, 0, "other", "R")]:
                poll.update(route_callbacks=[route] if route else None,
                            intervening_work=dict(with_callback=callbacks, timeouts=timeout,
                                                  interrupted=interrupted))
                for wait, suffix in [(None, "U"), (2666666, "S"), (2666667, "L")]:
                    earlier.return_value = {kind: dict(wait_ns=wait)}
                    self.assertEqual(_peer_class(row), code+suffix)
        cases = [("O",), ("M",), ("D",), ("W",), ("RL", "N"), ("EU", "S"),
                 ("CS", "TU"), ("IS", "L"), ("RL", "U")]
        events = {i: {("S", c) for c in codes} for i, codes in enumerate(cases)}
        result, peers = _short_events([1]*9, {i: {"S"} for i in events}, events, [0]*9, 9)
        self.assertEqual(peers, dict(other=7, long=1, unknown=1))
        self.assertEqual(result["other_polls"], dict(legacy=1, multiple=1, peer_untimed=1,
                         missing_route=1, ready_long=1, peer_empty_untimed=1, mixed=1))

    def test_partial_tail_keeps_unresolved_and_complete_tail_certifies_outside(self):
        setup = SteadyTones()
        setup.setUp()
        src = setup.returns["system"]
        src.update(omitted=1, tone_tail=dict(rows=[], omitted=1))

        def check():
            return tone_path(setup.text, setup.returns, setup.audio, 1440)["system"]

        self.assertIn("unresolved", check()["aac_by_gap"])
        src["tone_tail"]["omitted"] = 0
        with self.assertRaises(ValueError):
            check()
        src["tone_tail"]["rows"] = [dict(start=960, frames=128, scope="matched", xruns=0)]
        self.assertIn("outside", check()["aac_by_gap"])
        src["tone_tail"]["rows"] = [dict(start=0, frames=128, scope="matched", xruns=1, wait_class="L")]
        result = check()
        self.assertEqual(result["tail"]["located"], 1)
        self.assertEqual(result["tail"]["long"], 1)
        self.assertEqual(result["aac_by_gap"]["rise"]["channels"], 1)
