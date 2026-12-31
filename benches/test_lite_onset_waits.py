from unittest import TestCase

from lite_onset_waits import _stamp, compare
from lite_paired_schedule import Timeline


def trial(runs, server=(), capture=(), origin=0, load=(0, 40_000_000), frames=1920):
    def stats(i, charges):
        return (i, 1_000_000*sum(i >= change for change in charges), i)

    readings = [(i*100_000, i*100_000+1, stats(i, server), stats(i, capture)) for i in range(401)]
    return compare(runs, origin, Timeline(readings), load, 48, frames)


class MatchedWaits(TestCase):
    def test_enclose_anchor_rounding(self):
        self.assertEqual(_stamp(1), (10416, 31250))
        self.assertEqual(_stamp(48), (989583, 1010417))

    def test_same_period_controls_and_two_independent_workers(self):
        # Center at 10 ms, first intact window at 6 ms. Three periods
        # apart would reuse the outer reads, even without shared audio.
        result = trial([(480, 500)], server=(95,), capture=(65, 115))
        self.assertEqual((result["earlier"], result["later"], result["farthest_frames"]), (1, 0, 192))
        a, b = result["counts"].values()
        self.assertEqual(a["before"][6], 1)
        self.assertEqual(a["start"][0], 1)
        self.assertEqual(b["start"][2], 1)
        self.assertEqual(b["after"][6], 1)
        self.assertEqual(b["whole"][8], 1)

    def test_ambiguous_boundary_does_not_hide_a_definite_full_span(self):
        result = trial([(480, 490)], server=(100,))
        worker = result["counts"]["server"]
        self.assertEqual(worker["before"][3], 1)
        self.assertEqual(worker["start"][3], 1)
        self.assertEqual(worker["whole"][6], 1)

    def test_distinct_reads_are_reserved_for_all_cases_before_matching(self):
        result = trial([(480, 489), (624, 630), (864, 880)])
        self.assertEqual(result["omitted"], {"shared": 1})
        self.assertEqual((result["pairs"], result["earlier"], result["later"]), (2, 1, 1))
        for worker in result["counts"].values():
            self.assertEqual([sum(v) for v in worker.values()], [2]*4)

    def test_nearby_loss_and_long_tails_cannot_supply_a_control(self):
        result = trial([(48, 408), (480, 1800)])
        self.assertEqual(result["omitted"], {"outside": 1, "unmatched": 1})
        self.assertEqual(result["pairs"], 0)
        self.assertEqual(trial([(480, 510), (520, 521)])["omitted"], {"cluster": 2})
        # The tail covers the whole nearest earlier candidate.
        self.assertEqual(trial([(1, 402), (480, 481)])["later"], 1)

    def test_selection_separates_no_intact_window_from_reserved_reads(self):
        loss = [(480, 500)]
        narrow = trial(loss, load=(8_500_000, 12_500_000), server=(105,))
        self.assertEqual(narrow["selection"], {
            "no_intact": dict(runs=1, frames=20, server=[0, 0, 1], capture=[1, 0, 0])})
        # Windows at +/-3 periods have intact samples but reuse boundary reads.
        wider = trial(loss, load=(5_800_000, 15_200_000))
        self.assertEqual(wider["selection"]["case_overlap"]["frames"], 20)
        self.assertEqual(narrow["omitted"], wider["omitted"])

    def test_only_one_intact_control_for_two_disjoint_starts(self):
        result = trial([(480, 500), (864, 935)], load=(8_500_000, 20_500_000), capture=(185,))
        self.assertEqual(result["pairs"], 1)
        self.assertEqual(result["omitted"], {"unmatched": 1})
        self.assertEqual(result["selection"]["paired"]["frames"], 20)
        self.assertEqual(result["selection"]["control_overlap"], dict(
            runs=1, frames=71, server=[1, 0, 0], capture=[0, 0, 1]))

    def test_excluded_runs_keep_lengths_without_recounting_scheduling_samples(self):
        runs = [(1, 12), (480, 490), (500, 514), (960, 968), (1104, 1120)]
        selection = trial(runs)["selection"]
        for reason, n, length in (("outside", 1, 11), ("cluster", 2, 24), ("shared", 1, 16)):
            self.assertEqual(selection[reason], dict(runs=n, frames=length))
        self.assertEqual(selection["paired"]["frames"], 8)
        self.assertEqual(trial(runs, origin=None)["selection"], {"unanchored": dict(runs=5, frames=59)})
        self.assertEqual(trial([])["selection"], {})

    def test_control_order_can_swap_the_only_matched_onset(self):
        result = trial([(480, 500), (864, 935)], load=(8_500_000, 20_500_000), capture=(185,))
        groups = result["order"]
        self.assertEqual(set(groups), {"forward_only", "reverse_only"})
        first, last = groups["forward_only"], groups["reverse_only"]
        self.assertEqual((first["frames"], last["frames"]), (20, 71))
        self.assertEqual(first["forward"]["capture"][0], 1)
        self.assertEqual(last["reverse"]["capture"][6], 1)
        self.assertNotIn("reverse", first)
        self.assertNotIn("forward", last)

    def test_order_can_change_a_control_while_preserving_the_same_onsets(self):
        # The first visited start uses the earlier side of a tie. The
        # second uses the later side. Only the 6 ms control has a wait.
        groups = trial([(480, 496), (1152, 1172)], server=(60,))["order"]
        self.assertEqual(set(groups), {"changed"})
        changed = groups["changed"]
        self.assertEqual((changed["runs"], changed["frames"]), (2, 36))
        self.assertEqual(changed["forward"]["server"][2], 1)
        self.assertEqual(changed["reverse"]["server"][0], 2)
        self.assertEqual(changed["forward"]["capture"], changed["reverse"]["capture"])

    def test_second_start_can_use_a_more_distant_control(self):
        # Two controls at 14 and 22 ms. Visiting 18 ms first takes
        # 14 ms, but 22 ms is also reachable from 10 ms.
        runs = [(480, 500), (864, 935)]
        groups = trial(runs, load=(8_500_000, 24_500_000))["order"]
        self.assertEqual(sum(g["runs"] for g in groups.values()), 2)
        self.assertEqual(groups["changed"]["runs"], 2)

    def test_order_does_not_recover_shared_or_unanchored_starts(self):
        runs = [(480, 489), (624, 630)]
        self.assertEqual(trial(runs, origin=None)["order"], {})
        same = trial(runs)["order"]
        self.assertEqual(set(same), {"same"})
        self.assertEqual(same["same"]["forward"], same["same"]["reverse"])
        narrow = trial([(480, 500)], load=(8_500_000, 12_500_000))
        self.assertEqual(narrow["order"], {"neither": dict(runs=1, frames=20)})

    def test_bounds_anchor_and_invalid_runs(self):
        self.assertEqual(trial([(480, 500)], origin=None)["omitted"], {"unanchored": 1})
        self.assertEqual(trial([(480, 500)], load=(9_000_000, 20_000_000))["omitted"], {"outside": 1})
        self.assertEqual(trial([(480, 500)], frames=575)["omitted"], {"outside": 1})
        self.assertEqual(trial([])["pairs"], 0)
        for runs in ([(2, 3), (3, 9)], [(5, 4)], [(9, 2000)]):
            with self.assertRaisesRegex(ValueError, "intervals"):
                trial(runs)
