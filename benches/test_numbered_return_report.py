"""Synthetic labels separate source overlap from missing mixer positions."""
from unittest import TestCase

from numbered_return_report import compare, signal
from test_capture_slice_xruns import cycle_take


def example():
    take = cycle_take()
    take["input_sizes"]["system"].update(packets=10, rejected_frames=128)
    row = dict(packet=3, frames=128, start=628, start_step=0, reasons=[], mix_overlap=0,
               neighbors=[dict(gap=0, role="following")])
    pcm = dict(equal=0, different=128, unavailable=0)
    repeated = dict(reported=1, located=1, upper=1, positions=pcm)
    take["rejections"] = dict(system=dict(omitted=0, omitted_frames=0, rows=[row], repeated_returns=repeated))
    take["numbered_returns"] = dict(packets=10, verified=10, events=[dict(packet=3, labels=[0, 128, 256, 384])])
    return take


class SourceOrder(TestCase):
    def test_both_orders_duplicates_missing_and_partial_overlap(self):
        for a, b, expected in [(128, 256, (128, 0, 0, 0)), (256, 128, (0, 128, 128, 0)),
                              (128, 128, (128, 128, 0, 128)), (384, 256, (0, 0, 0, 0)),
                              (96, 160, (96, 96, 32, 64)), (192, 224, (64, 32, 0, 96)),
                              (None, 128, (None, 128, None, None))]:
            with self.subTest(returned=a, rejected=b):
                s = signal([0, a, b, None])
                self.assertEqual((*s["next_labels"].values(), s["pair_overlap"]), expected)
                self.assertIsNone(s["return_to_following"])
        s = signal([None, 384, 256, 512])
        self.assertEqual(s["steps"], [None, -128, 256])
        self.assertEqual(s["return_to_following"], 128)
        self.assertEqual(list(s["next_labels"].values()), [None]*3)

    def test_source_and_mixer_are_independent(self):
        take = example()
        event, = compare(take)["events"]
        self.assertEqual(event["steps"], [128]*3)
        self.assertEqual(event["gap_mix"], dict(input_only=0, shared=128))
        self.assertEqual(event["mix_overlap"], 0)
        self.assertEqual(event["next_labels"]["rejected_only_in_pair"], 0)
        data = take["numbered_returns"]
        data["events"][0]["labels"][1:3] = [256, 128]
        event, = compare(take)["events"]
        self.assertEqual(event["steps"], [256, -128, 256])
        self.assertEqual(event["next_labels"]["rejected_only_in_pair"], 128)
        self.assertEqual(event["gap_mix"]["shared"], 128)

    def test_reject_mismatched_history(self):
        for change in (dict(packet=2), dict(labels=[0, 1, None, 3]), dict(labels=[0, 1, 2]),
                       dict(labels=[0, False, 2, 3]), dict(labels=[0, 1, 2, 4_800_000])):
            take = example()
            take["numbered_returns"]["events"][0].update(change)
            with self.assertRaises(ValueError):
                compare(take)
        for change in (dict(packets=11), dict(verified=3), dict(events=[])):
            take = example()
            take["numbered_returns"].update(change)
            with self.assertRaises(ValueError):
                compare(take)
        take = example()
        take["rejections"]["system"]["repeated_returns"].pop("positions")
        with self.assertRaises(ValueError):
            compare(take)

    def test_adjacent_events_share_the_same_delivery(self):
        take = example()
        take["input_sizes"]["system"]["rejected_frames"] = 256
        hist = take["rejections"]["system"]
        hist["rows"].append(hist["rows"][0] | dict(packet=6, start=1628,
                                                  neighbors=[dict(gap=1, role="following")]))
        hist["repeated_returns"].update(reported=2, located=2, upper=2)
        hist["repeated_returns"]["positions"]["different"] = 256
        gaps = take["cycles"]["system"]["gaps"]
        gaps.append(gaps[0] | dict(start=1500))
        labels = [384, 512, 640, 768]
        take["numbered_returns"]["events"].append(dict(packet=6, labels=labels))
        self.assertEqual(len(compare(take)["events"]), 2)
        labels[0] += 1
        with self.assertRaises(ValueError):
            compare(take)
