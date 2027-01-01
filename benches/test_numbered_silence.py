"""Do not count overlapping context windows as separate xruns."""
from unittest import TestCase

from numbered_route import ROLES
from numbered_silence import summarize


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
