"""Simulated upstream counter activity while the system input remains flat."""
from copy import deepcopy
from unittest import TestCase

from numbered_route import ROLES, capture, gap_context, summarize
from test_numbered_zero_reads import TEXT, SIZES

LOG = TEXT + "\nsystem gap trace: 0 intervals, 0 omitted\n"
GRAPH = {name: (i, 20+i) for i, name in enumerate(["Dummy-Driver", *ROLES.values()])}


def records(steps=(0, 1, 2, 3)):
    result = []
    for i, tick in enumerate(steps):
        ns = round(tick*128*10**9/48000)
        result.extend([dict(type="info", count=i), dict(type="clock", id=0, nsec=ns, rate="1/48000")])
        for role, node in ROLES.items():
            xrun = int(role == "playback" and i >= 2 or role == "monitor" and i >= 3)
            result.append(dict(type="follower", name=node, id=GRAPH[node][0], xrun_count=xrun))
    return result


def example(raw=None, log=LOG, gaps=None):
    data = dict(gap_packets=gaps or [], zero_reads=dict(packets=[dict(
        packet=3, cycle_step=128, xruns=dict(minimum=0, maximum=0, observations=[1, 1]))]))
    data["route"] = capture(log, data, SIZES, records() if raw is None else raw, GRAPH, 0, 10**7)
    return dict(numbered_returns=data, stage="complete", worker=dict(xruns=[0, 0]),
                rejections=dict(system=dict(rows=[])))


class Route(TestCase):
    def test_before_interval_and_neighboring_ticks(self):
        take = example()
        route = summarize(take, [])
        item, = route["events"]
        self.assertIsNone(item["before"])
        self.assertEqual(item["delivery"]["playback"], [1, 1])
        self.assertEqual(item["delivery"]["system"], [0, 0])
        self.assertEqual(item["after"]["monitor"], [1, 1])
        self.assertEqual(route["totals"]["monitor"], 1)
        self.assertNotIn("cycle", item)

    def test_repeated_endpoint_and_skipped_sample(self):
        take = example(records([0, 1, 1, 2, 3]))
        data = take["numbered_returns"]
        data["zero_reads"]["packets"][0]["xruns"]["observations"] = [2, 1]
        self.assertEqual(summarize(take, [])["events"][0]["delivery"]["playback"], [0, 1])
        rows = records()
        rows[-7]["count"] += 1
        take = example(rows)
        with self.assertRaises(ValueError):
            summarize(take, [])
        take["stage"] = "profile"
        self.assertEqual(summarize(take, []), dict(status="discontinuous", unavailable=1))

    def test_same_delivery_requires_same_clocks(self):
        log = LOG.replace("0 intervals", "1 intervals")+"system gap cycles: 128 to 256, missing 128 input frames\n"
        take = example(log=log, gaps=[3])
        take["cycles"] = dict(system=dict(gaps=[dict(driver_step=128)]), microphone=dict(gaps=[]))
        take["numbered_returns"].update(packets=4)
        take["numbered_returns"]["zero_reads"]["packets"][0]["mask"] = 3
        gap = dict(packet=3, xruns=[0, 0], frames=128, start=200, shared=0, system_only=0,
                   following_rejected=False)
        event, = summarize(take, [gap])["events"]
        self.assertIsNone(event["context"]["following_mask"])
        with self.assertRaises(ValueError):
            example(log=log.replace("128 to", "127 to"), gaps=[3])
        with self.assertRaises(ValueError):
            summarize(take, [dict(gap, xruns=[1, 1])])

        take["cycles"]["system"]["gaps"][0]["driver_step"] = 256
        with self.assertRaises(ValueError):
            summarize(take, [gap])

    def test_match_by_position_not_gap_ordinal_or_admission(self):
        take = example()
        trace = take["numbered_returns"]
        trace["packets"] = 6
        trace["zero_reads"]["packets"][0].update(mask=2, rejected=True)
        peer = dict(start=0, frames=128)
        take["cycles"] = dict(microphone=dict(gaps=[dict(peer, start=256), peer, peer]))
        gaps = [dict(peer, packet=2, shared=64, system_only=32, following_rejected=True),
                dict(peer, start=128, packet=3, shared=0, system_only=0, following_rejected=False)]
        rows = gap_context(take, gaps)
        self.assertEqual(rows[2], dict(frames=128, shared=64, system_only=32, microphone_candidates=[1, 2],
                                       return_mask=0, following_mask=2, following_rejected=True))
        self.assertEqual(rows[3]["microphone_candidates"], [])
        self.assertEqual((rows[3]["return_mask"], rows[3]["following_mask"]), (2, 0))

    def test_refused_repeat_at_zero_step_preserves_only_context(self):
        log = LOG.replace("rejected 0", "rejected 1").replace("0 retained", "1 retained")
        log = log.replace("previous 128 offset 0", "previous 256 offset -128").replace(
            "clock accepted", "clock rejected")
        log += ("system clock rejection: packet 3 starts 384 for 128 frames, "
                "cycle 256, steps start 0 cycle 0, reasons none, empty none\n")
        data = dict(gap_packets=[], zero_reads=dict(packets=[dict(packet=3, cycle_step=0, xruns=None)]))
        data["route"] = capture(log, data, dict(SIZES, rejected_frames=128), records(), GRAPH, 0, 10**7)
        row = dict(packet=3, cycle_step=0)
        take = dict(numbered_returns=data, stage="profile", rejections=dict(system=dict(rows=[row])),
                    discontinuity=dict(unaligned=dict(xruns=dict(system=0, microphone=0))))
        item, = summarize(take, [])["events"]
        self.assertTrue(item["rejected"] and item["zero"])
        self.assertIsNone(item["delivery"])
        self.assertEqual(item["before"]["playback"], [1, 1])
        self.assertEqual(item["after"]["monitor"], [1, 1])
        take["discontinuity"]["unaligned"]["xruns"]["system"] = 1
        with self.assertRaises(ValueError):
            summarize(take, [])

    def test_require_same_observation_count_even_when_flat(self):
        take = example()
        take["numbered_returns"]["zero_reads"]["packets"][0]["xruns"]["observations"] = [2, 1]
        with self.assertRaises(ValueError):
            summarize(take, [])

    def test_reject_inconsistent_graph_and_export(self):
        rows = records()
        rows[-4]["id"] += 1
        with self.assertRaises(ValueError):
            example(rows)
        take = example()
        for key in ("packet", "step"):
            bad = deepcopy(take)
            bad["numbered_returns"]["route"]["events"][0][key] = True
            with self.assertRaises(ValueError):
                summarize(bad, [])
        take["numbered_returns"]["route"]["totals"]["playback"] = 0
        with self.assertRaises(ValueError):
            summarize(take, [])
