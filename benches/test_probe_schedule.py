import unittest

from probe_schedule import NODES, NS, followers, mix_rows, scheduling


GRAPH = {"Dummy-Driver": (1, 7), NODES[0]: (2, 8), NODES[1]: (3, 9)}


def cycle(index, timestamp, system, mic):
    return [dict(type="info", count=index),
            dict(type="clock", id=1, duration=256, nsec=timestamp, rate="1/48000"),
            dict(type="follower", id=2, name=NODES[0], xrun_count=system),
            dict(type="follower", id=3, name=NODES[1], xrun_count=mic)]


class SeriesTests(unittest.TestCase):
    def test_carry_unconfirmed_loss_and_round_epoch_once(self):
        text = ("Mix series: 2 seconds, origin -1 frames from reference\n"
                "Mix second 0: 1 system, 0 microphone, 0 both missing, 1 starts, 0 confirmed, 0 wait frames\n"
                "Mix second 1: 0 system, 0 microphone, 0 both missing, 0 starts, 1 confirmed, 1 wait frames")
        row = dict(seconds=2, system=dict(missing=1), microphone=dict(missing=0), shared=0,
                   interruptions=dict(confirmed=1, unconfirmed=0, wait_frames=1))
        self.assertEqual(mix_rows(text, 31250, row), (1, [[1, 0, 0, 1, 0, 0], [0, 0, 0, 0, 1, 1]]))
        for bad in [text*2, text.replace("1 system", "2 system"), text.replace("second 1", "second 0"),
                    text.replace("1 starts", "0 starts"), text.replace("1 wait", "0 wait")]:
            with self.assertRaises(ValueError):
                mix_rows(bad, 31250, row)

    def test_assign_boundary_delta_once_and_exclude_endpoint(self):
        records = (cycle(0, NS-1, 20, 5) + cycle(1, NS, 21, 6) + cycle(2, 2*NS-1, 23, 6)
                   + cycle(3, 2*NS, 25, 8) + cycle(4, 3*NS-1, 25, 8) + cycle(5, 3*NS, 52, 12))
        self.assertEqual(followers(records, 0, 3, GRAPH, 256),
                         [[1, None, None], [2, 3, 1], [2, 2, 2]])

    def test_drop_unobserved_intervals_without_making_zeroes(self):
        records = cycle(0, NS-1, 0, 0) + cycle(2, NS, 1, 0) + cycle(3, NS+1, 2, 0)
        self.assertEqual(followers(records, 0, 2, GRAPH, 256)[1], [2, None, None])
        records[4]["count"] = 1
        records[8]["count"] = 2
        self.assertEqual(followers(records, 0, 2, GRAPH, 256)[1], [2, 2, 0])
        del records[7]
        self.assertEqual(followers(records, 0, 2, GRAPH, 256)[1], [2, None, None])

    def test_reject_replaced_nodes_counter_rollbacks_and_wrong_quantum(self):
        for records in [cycle(0, NS-1, 1, 2) + cycle(1, NS, 0, 2),
                        cycle(0, NS, 0, 0) + [dict(type="follower", name=NODES[1], id=9, xrun_count=0)]]:
            with self.assertRaises(ValueError):
                followers(records, 0, 2, GRAPH, 256)
        with self.assertRaises(ValueError):
            followers(cycle(0, NS, 0, 0), 0, 2, GRAPH, 128)

    def test_do_not_interpolate_worker_counters_across_boundary(self):
        reads = [(0, 1000, (0, 0, 0)), (990001000, 990002000, (2000, 3000, 4)),
                 (NS-1, NS, (2000, 8000, 5)), (NS+1, NS+2, (3000, 9000, 6))]
        self.assertEqual(scheduling(reads, 0, 2), [[990000, 2, 3, 4], [None]*4])
        with self.assertRaises(ValueError):
            scheduling(reads + [(NS+3, NS+4, (0, 0, 0))], 0, 2)


class CollectionTests(unittest.TestCase):
    @staticmethod
    def trial(binary, row):
        row.update(load="synthetic", series=[], private="never emit")

    def test_balance_order_and_tag_one_batch(self):
        from probe_schedule import collect
        rows = list(collect(None, self.trial, batch="a"*32))
        self.assertEqual([r["index"] for r in rows], list(range(8)))
        self.assertTrue(all(r["batch"] == "a"*32 and "private" not in r for r in rows))
        self.assertEqual([r["slot"] for r in rows], [0]*4 + [1]*4)
        cases = [(r["shared_cpu"], r["pressure_quantum"]) for r in rows]
        self.assertEqual(cases[:4], [(False, 128), (False, 256), (True, 256), (True, 128)])
        self.assertEqual(cases[4:], cases[:4][::-1])

    def test_preserve_single_period_output(self):
        from probe_schedule import collect
        for slot in (0, 1):
            rows = list(collect(None, self.trial, slot=slot, quantum=128))
            self.assertEqual([r["shared_cpu"] for r in rows], [bool(slot), not slot])
            self.assertTrue(all(r["pressure_quantum"] == 128 and "batch" not in r
                                and "index" not in r for r in rows))
