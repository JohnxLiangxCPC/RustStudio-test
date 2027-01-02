from unittest import TestCase

from fixture_zero_neighbors import compare


def example():
    return dict(input_sizes=dict(system=dict(packets=4)),
                source_blocks=dict(runs=[[128, 1, 0], [128, 2, "zero"], [128, 1, 384]]),
                stereo_returns=dict(system=dict(complete=True, raw_stereo=2, rejected_stereo=0,
                                                returns=[], other_runs=[dict(packet=1, count=2)])),
                rejections=dict(system=dict(omitted=0, rows=[])),
                fixture_steps=dict(system=dict(edges=[])))


class Neighbors(TestCase):
    def test_silence_with_and_without_source_advance(self):
        take = example()
        row, = compare(take)
        self.assertEqual((row["source"], row["timestamp"], row["difference"]), (256, 256, 0))
        take["source_blocks"]["runs"][-1][-1] = 128
        self.assertEqual(compare(take)[0]["difference"], -256)

    def test_both_boundary_edges_and_rejected_zero(self):
        take = example()
        take["fixture_steps"]["system"]["edges"] = [
            dict(packet=p, offset=v, prior=128, width=128) for p, v in [(1, 256), (2, 128), (3, -128)]]
        take["rejections"]["system"]["rows"] = [dict(packet=2), dict(packet=3)]
        stereo = take["stereo_returns"]["system"]
        stereo["rejected_stereo"] = 1
        stereo["other_runs"][0]["count"] = 1
        row, = compare(take)
        self.assertEqual((row["timestamp"], row["rejected"], row["refused_neighbor"]), (512, 1, True))

    def test_unknown_label_and_recording_boundary(self):
        take = example()
        take["source_blocks"]["runs"][0][-1] = "unknown"
        row, = compare(take)
        self.assertEqual((row["source"], row["timestamp"], row["difference"]), (None, 256, None))
        take["source_blocks"]["runs"] = [[128, 2, "zero"], [128, 2, 512]]
        take["stereo_returns"]["system"]["other_runs"][0]["packet"] = 0
        self.assertIsNone(compare(take)[0]["timestamp"])

    def test_incomplete_or_duplicate_evidence(self):
        take = example()
        stereo = take["stereo_returns"]["system"]
        stereo["returns"] = stereo["other_runs"]
        with self.assertRaises(ValueError):
            compare(take)
        stereo["returns"] = []
        take["rejections"]["system"]["omitted"] = 1
        with self.assertRaises(ValueError):
            compare(take)
