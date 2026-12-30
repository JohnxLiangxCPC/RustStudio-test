import unittest

from lite_loss_onsets import locate, summarize, summarize_waits, wait_windows


def fixture():
    def window(start, frames, missing, xruns):
        return dict(start=start, frames=frames, missing=missing, edges=1, xruns=xruns,
                    wait_ns=3, elapsed_ns=100)

    return dict(
        skipped=0,
        loss_spans=dict(system=[[121, 125], [126, 128], [132, 135]],
                        microphone=[[96, 104], [118, 120], [122, 125], [126, 129], [138, 141]]),
        windows=[window(100, 20, [0, 6, 0], [0, 0]), window(122, 18, [8, 8, 5], [2, 0])],
        events=[dict(edge=1, start=118, frames=8, kind="boundary", missing=[4, 5, 3], xruns=[0, 3]),
                dict(edge=2, start=126, frames=10, kind="within", missing=[5, 3, 2], xruns=[2, 0])],
        groups=dict(boundary=dict(edges=1, xruns=[0, 3]), within=dict(edges=2, xruns=[2, 0])))


class OnsetTests(unittest.TestCase):
    def test_system_only_loss_does_not_implicate_the_microphone(self):
        # Isolate edge 119 of the fourth pressure pair's second recording.
        window = dict(start=65449, frames=2399, missing=[512, 0, 0], edges=1,
                      xruns=[1, 0], wait_ns=0, elapsed_ns=50000000)
        edge = dict(edge=119, start=66858, frames=512, kind="within", missing=[512, 0, 0], xruns=[1, 0])
        groups = dict(within=dict(edges=1, xruns=[1, 0]), boundary=dict(edges=0, xruns=[0, 0]))
        mix = dict(windows=[window], groups=groups, events=[edge], skipped=0,
                   loss_spans=dict(system=[[66858, 67370]], microphone=[]))
        event, = locate(mix)
        self.assertEqual((event["source"], event["peer_state"]), ("system", "solo"))
        self.assertTrue(event["rising"])
        self.assertFalse(event["peer_rising"])
        results = summarize([dict(connected_mix=mix, nice=19)])
        by_source = {r["source"]: r for r in results}
        self.assertEqual(by_source["system"]["solo_own_rise_only"], 1)
        self.assertNotIn("starts", by_source["microphone"])

    def test_peer_state_uses_the_first_sample_instead_of_the_edge_total(self):
        rows = {(r["source"], r["start"]): r for r in locate(fixture())}
        # The peer has losses later on the same edge and its own counter rises.
        a = rows["system", 121]
        self.assertEqual((a["peer_state"], a["peer_rising"]), ("solo", True))
        self.assertEqual(rows["microphone", 122]["peer_state"], "joined")
        self.assertEqual(rows["system", 126]["peer_state"], "simultaneous")
        self.assertEqual(rows["microphone", 126]["peer_state"], "simultaneous")
        self.assertIsNone(rows["microphone", 138]["peer_rising"])

    def test_peer_end_is_exclusive_even_when_same_edge_has_both_routes(self):
        mix = fixture()
        mix["loss_spans"]["system"][0] = [120, 125]
        mix["events"][0]["missing"][0] += 1
        first = next(locate(mix))
        self.assertEqual((first["start"], first["peer_state"]), (120, "solo"))

    def test_read_before_first_missing_window_and_exact_edge_boundary(self):
        a, b, c = [r for r in locate(fixture()) if r["source"] == "system"]
        self.assertEqual((a["start"], a["window"], a["transition"]), (121, None, 1))
        self.assertEqual((a["kind"], a["edge"], a["rising"]), ("boundary", 1, False))
        self.assertEqual((b["start"], b["window"], b["edge"], b["rising"]), (126, 1, 2, True))
        self.assertIsNone(b["transition"])
        self.assertIsNone(c["transition"])

    def test_missing_before_observation_and_beyond_last_driver_edge(self):
        rows = [r for r in locate(fixture()) if r["source"] == "microphone"]
        self.assertEqual([r["start"] for r in rows], [118, 122, 126, 138])
        self.assertTrue(all(r["transition"] is None for r in rows))
        self.assertEqual((rows[-1]["kind"], rows[-1]["edge"], rows[-1]["rising"]),
                         ("unobserved", None, None))
        self.assertTrue(rows[0]["rising"])
        self.assertFalse(rows[2]["rising"])

    def test_read_only_gap_cannot_explain_a_later_transition(self):
        mix = fixture()
        mix["loss_spans"]["system"][:1] = [[120, 121], [122, 125]]
        rows = [r for r in locate(mix) if r["source"] == "system"]
        self.assertIsNone(rows[0]["transition"])
        self.assertEqual((rows[1]["start"], rows[1]["window"], rows[1]["transition"]), (122, 1, 1))

    def test_count_starts_not_increments_or_missing_frames(self):
        row = dict(connected_mix=fixture(), nice=19, pressure=dict(mode="shared"))
        counts = {r["source"]: r for r in summarize([row])}
        system = counts["system"]
        self.assertEqual((system["starts"], system["within_rising"], system["first_boundary"]), (3, 2, 1))
        self.assertEqual((system["in_read"], system["first_in_read"]), (1, 1))
        self.assertEqual(counts["microphone"]["boundary_rising"], 2)
        self.assertEqual(counts["microphone"]["unobserved"], 1)

    def test_reject_incomplete_and_unmerged_evidence(self):
        for key in ("loss_spans", "skipped", "overlap", "touching"):
            mix = fixture()
            if key == "loss_spans":
                del mix[key]
            elif key == "skipped":
                mix[key] = 1
            else:
                mix["loss_spans"]["system"][1][0] = 125 if key == "touching" else 124
            with self.subTest(key=key), self.assertRaises(ValueError):
                list(locate(mix))

    def test_reject_mismatched_joint_or_per_source_counts(self):
        for label, index in (("windows", 2), ("events", 0)):
            mix = fixture()
            mix[label][1]["missing"][index] -= 1
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "disagree"):
                list(locate(mix))

    def test_return_in_read_and_cutoff_do_not_share_a_recovery_time(self):
        rows = {r["start"]: r for r in locate(fixture()) if r["source"] == "microphone"}
        self.assertEqual((rows[118]["recovered_at"], rows[118]["recovery_window"]), (120, None))
        self.assertEqual((rows[122]["recovered_at"], rows[122]["recovery_window"]), (125, 1))
        last = rows[138]
        self.assertEqual(last["observed_frames"], 2)
        self.assertIsNone(last["recovered_at"])
        self.assertIsNone(last["continuation"])
        summary = summarize([dict(nice=0, connected_mix=fixture())])
        mic = next(r for r in summary if r["source"] == "microphone")
        self.assertEqual((mic["recovered"], mic["cut_off"], mic["longest_recovered"]), (3, 1, 3))
        self.assertEqual((mic["recovered_in_read"], mic["recovered_same_window"]), (1, 2))

    def test_end_at_limit_has_no_observed_first_valid_sample(self):
        mix = fixture()
        mix["loss_spans"]["microphone"][-1][1] = 140
        self.assertIsNone(list(locate(mix))[-1]["recovered_at"])

    def test_return_at_start_edge_end_does_not_count_any_later_edge(self):
        mix = fixture()
        mix["loss_spans"]["system"] = [[121, 126], [132, 135]]
        mix["windows"][1]["missing"] = [7, 8, 3]
        mix["events"][0]["missing"] = [5, 5, 3]
        mix["events"][1]["missing"] = [3, 3, 0]
        first = next(locate(mix))
        self.assertEqual(first["recovered_at"], 126)
        self.assertEqual(first["continuation"], dict(rising=0, flat=0, unobserved=0))

    def test_continuation_partitions_partial_edges_sparse_holes_and_counters_by_route(self):
        mix = fixture()
        mix["loss_spans"] = dict(system=[[121, 139]], microphone=[[121, 139]])
        mix["windows"][0]["missing"] = [0]*3
        mix["windows"][1]["missing"] = [17]*3
        mix["events"][0]["missing"] = [5]*3
        mix["events"][1]["missing"] = [10]*3
        mix["events"].append(dict(edge=4, start=137, frames=3, kind="within",
                                  missing=[2]*3, xruns=[0, 1]))
        mix["groups"]["within"]["xruns"] = [2, 1]
        mix["windows"][1].update(xruns=[2, 1], edges=2)
        system, mic = locate(mix)
        self.assertEqual(system["continuation"], dict(rising=10, flat=2, unobserved=1))
        self.assertEqual(mic["continuation"], dict(rising=2, flat=10, unobserved=1))
        self.assertEqual(mic["observed_frames"], 18)
        counts = summarize([dict(nice=19, connected_mix=mix)])
        for row in counts:
            self.assertEqual(row["continued"], 1)
            self.assertEqual(row["continued_unobserved_frames"], 1)


class WaitTests(unittest.TestCase):
    def test_multiple_runs_share_one_delta_and_clipped_spans_stay_unknown(self):
        rows = list(wait_windows(fixture()))
        self.assertEqual([w["longest"] for w in rows], [0, 4, None, None])
        self.assertEqual([w["missing"] for w in rows], [0, 8, 6, 8])
        self.assertEqual([w["wait_ns"] for w in rows], [3]*4)

    def test_single_run_across_read_uses_two_whole_deltas_with_weighted_rate(self):
        mix = fixture()
        mix["events"] = []
        mix["loss_spans"] = dict(system=[[115, 126]], microphone=[[120, 122]])
        mix["windows"][0].update(missing=[5, 0, 0], wait_ns=150)
        mix["windows"][1].update(missing=[4, 0, 0], wait_ns=10, elapsed_ns=300)
        rows = list(summarize_waits([dict(connected_mix=mix, nice=0)]))
        self.assertEqual(len(rows), 2)
        system, mic = rows
        self.assertEqual((system["longest"], system["missing"], system["windows"]), (11, 9, 2))
        self.assertEqual((mic["longest"], mic["missing"], mic["windows"]), (0, 0, 2))
        for row in rows:
            self.assertEqual((row["wait_ns"], row["elapsed_ns"], row["wait_ms_per_s"]), (160, 400, 400))

    def test_exact_last_boundary_does_not_confirm_recovery(self):
        mix = fixture()
        mix["loss_spans"]["microphone"][-1][1] = 140
        self.assertIsNone(list(wait_windows(mix))[-1]["longest"])

    def test_invalid_sample_totals_are_not_grouped(self):
        mix = fixture()
        mix["windows"][0]["missing"][1] += 1
        with self.assertRaisesRegex(ValueError, "disagree"):
            list(wait_windows(mix))
