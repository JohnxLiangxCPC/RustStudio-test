"""Do not count overlapping context windows as separate xruns."""
from unittest import TestCase

from numbered_route import ROLES
from numbered_silence import link_returns, summarize


def fixture():
    def edge(delta):
        return {n: [delta, delta] if n == "playback" else [0, 0] for n in ROLES}

    packets = [dict(packet=p, offset=0, cycle_step=128) for p in (1, 2)]
    runs = [dict(packet=1, start=28, count=2, mask=3, read=dict(both=256))]
    data = dict(packets=4, verified=2, runs=[[0, 1024, 1], [3, 1152, 1]],
                zero_reads=dict(packets=packets, runs=runs))
    events = [dict(packet=p, zero=True, rejected=False, step=128,
                   before=edge(p-1), delivery=edge(p), after=edge(p+1)) for p in (1, 2)]
    return data, dict(status="observed", totals={n: 6 for n in ROLES}, events=events)


class Silence(TestCase):
    def test_silent_return_keeps_only_the_contiguous_missing_tail(self):
        data, route = fixture()
        data["zero_reads"]["packets"][0].update(offset=256, wait_ns=0)
        data["zero_reads"]["runs"][0]["start"] = 512
        gap = dict(packet=1, start=256, frames=256, wait_ns=0, rejected=[False, False])
        tracks = dict(system=dict(losses=[dict(start=256, frames=10), dict(start=340, frames=50),
                                         dict(start=390, frames=122)]),
                      microphone=dict(losses=[dict(start=384, frames=128)]))
        runs = summarize(data, set(), dict(status="discontinuous"))
        link_returns(runs, data, [gap], tracks)
        self.assertEqual(runs[0]["preceding_gap"], dict(start=256, frames=256, wait_ns=0,
                                                       system_missing_tail=172, shared_missing_tail=128,
                                                       fully_received=True))
        tracks["system"]["losses"][-1]["frames"] -= 1
        runs[0]["read"]["both"] -= 1
        link_returns(runs, data, [gap], tracks)
        self.assertEqual(runs[0]["preceding_gap"]["system_missing_tail"], 0)
        self.assertFalse(runs[0]["preceding_gap"]["fully_received"])
        for change in (dict(start=255), dict(frames=257), dict(rejected=[False, True]),
                       dict(wait_ns=None), dict(packet=2)):
            with self.assertRaises(ValueError):
                link_returns(runs, data, [gap | change], tracks)

    def test_matching_positions_do_not_identify_a_delivery(self):
        data, route = fixture()
        runs = summarize(data, set(), route)
        link_returns(runs, data, [dict(packet=3, start=-100, frames=128)], {})
        self.assertNotIn("preceding_gap", runs[0])

    def test_disjoint_delivery_windows_and_source_order(self):
        data, route = fixture()
        row, = summarize(data, set(), route)
        self.assertEqual(row["source_skip"], 0)
        self.assertEqual(row["xruns"]["deliveries"]["playback"], 3)
        self.assertEqual(row["xruns"]["after"]["playback"], [3, 3])
        self.assertIsNone(summarize(data, {3}, route)[0]["source_skip"])
        data["runs"][1][1] += 256
        self.assertEqual(summarize(data, set(), route)[0]["source_skip"], 256)
        data["zero_reads"]["runs"][0]["mask"] = 2
        self.assertEqual(summarize(data, set(), route), [])

    def test_ambiguous_and_discontinuous_edges(self):
        data, route = fixture()
        self.assertIsNone(summarize(data, set(), dict(status="discontinuous"))[0]["xruns"])
        a, b = route["events"]
        a["delivery"]["playback"] = b["before"]["playback"] = [0, 1]
        result = summarize(data, set(), route)[0]["xruns"]["deliveries"]
        self.assertIsNone(result["playback"])
        self.assertEqual(result["system"], 0)
        a["after"] = b["delivery"] = None
        self.assertIsNone(summarize(data, set(), route)[0]["xruns"]["deliveries"])

    def test_require_consistent_overlapping_counter_windows(self):
        data, route = fixture()
        route["events"][0]["after"]["monitor"] = [0, 1]
        with self.assertRaises(ValueError):
            summarize(data, set(), route)
        data, route = fixture()
        route["totals"]["playback"] = 2
        with self.assertRaises(ValueError):
            summarize(data, set(), route)
