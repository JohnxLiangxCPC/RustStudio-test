import unittest

from preview_watch import NODES, ROLES, Series, analyze, readings, timeline


def traces():
    graph = {n: (k, 100 + k) for k, n in enumerate(ROLES.values(), 1)}
    records = []
    for i in range(9):
        records.extend([dict(type="info", count=i),
                        dict(type="clock", nsec=10 * i, rate="1/48000", id=10, duration=128)])
        for name in graph:
            records.append(dict(type="follower", name=name, id=graph[name][0], xrun_count=int(i >= 4)))
    return graph, records


class PreviewWatch(unittest.TestCase):
    def test_bracket_including_equal_stamps(self):
        series = Series([(t, t, (n,)) for n, t in enumerate([0, 1, 1, 3, 5, 6, 7])])
        self.assertEqual(series.bounds((1, 1), (6, 6)), [1, 6])
        self.assertEqual(series.bounds((1, 3), (5, 6)), [0, 6])
        with self.assertRaisesRegex(ValueError, "outside"):
            series.bounds((0, 0), (6, 6))

    def test_reject_counter_reset_and_overlapping_reads(self):
        for bad in [[(0, 1, (1,)), (2, 3, (0,))], [(0, 2, (1,)), (1, 3, (1,))]]:
            with self.assertRaisesRegex(ValueError, "non-monotonic"):
                Series(bad)

    def test_optional_upstream_and_required_capture(self):
        graph, records = traces()
        for name in [NODES[1], "pw-play"]:
            sample = records.copy()
            sample.remove(next(r for r in sample if r.get("name") == name))
            if name == "pw-play":
                self.assertIsNone(timeline(sample, graph, 0, 80, 128)[0]["playback"])
            else:
                with self.assertRaisesRegex(ValueError, "input counter"):
                    timeline(sample, graph, 0, 80, 128)
        for field, new in [("id", 44), ("duration", 512), ("rate", "1/44100")]:
            with self.assertRaisesRegex(ValueError, "clock"):
                timeline([*records[:8], records[8] | {field: new}, *records[9:]], graph, 0, 80, 128)

    def test_only_count_new_missing_frames(self):
        graph, records = traces()
        points = [(n, n + 1, (n, n * 2, n)) for n in range(0, 81, 5)]
        rows = [(12, 13, 128, 128, 512, 64), (22, 23, 128, 128, 512, 64),
                (66, 67, 128, 128, 512, 320)]
        workers = dict(capture=points, server=points)
        out = analyze(rows, 128, graph, records, workers)
        self.assertEqual(out["missing"], [0, 256])
        self.assertEqual(out["intervals"][0]["missing"], [0, 0])
        self.assertEqual(out["intervals"][1]["xruns"]["mic"], [1, 1])
        self.assertEqual(out["runnable_wait_ns"]["capture"], [90, 120])
        with self.assertRaisesRegex(ValueError, "decreased"):
            analyze([*rows, (71, 72, 128, 128, 512, 0)], 128, graph, records, workers)

    def test_reselection_needs_two_complete_timelines(self):
        text = "\n".join(f"Preview watch {i // 121 + 1} {i * 2} {i * 2 + 1} 128 128 0 0" for i in range(242))
        self.assertEqual(len(readings(text)[1]), 121)
        for bad in (text.split("\n", 1)[1], text.replace("1 0 1 ", "1 2 1 ", 1)):
            with self.assertRaises(ValueError):
                readings(bad)
