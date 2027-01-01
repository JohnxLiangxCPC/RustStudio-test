"""Reject cross-take profiler and packet evidence before attributing shared losses."""
from unittest import TestCase

from lite_player_trace import INPUTS, NODES, Trace, check_period, check_totals
from lite_player_return import run


class PlayerTrace(TestCase):
    def test_driver_period_order_and_follower_identity(self):
        graph = {"Dummy-Driver": (1, 10), NODES[0]: (3, 11)}
        clocks = [dict(type="clock", id=1, rate="1/48000", duration=n, nsec=i)
                  for i, n in enumerate([512, 256, 128, 128, 256, 512])]
        clocks.append(dict(type="follower", name=NODES[0], id=3))
        check_period(clocks, graph, 1, 4, [256, 128, 256])
        check_period(clocks, graph, 2, 3, [128])
        for wrong in ([256], [128, 256], [256, 128]):
            with self.assertRaisesRegex(ValueError, "periods"):
                check_period(clocks, graph, 1, 4, wrong)
        clocks[-1]["id"] = 4
        with self.assertRaisesRegex(ValueError, "follower"):
            check_period(clocks, graph, 1, 4, [256, 128, 256])
        clocks[2]["id"] = 7
        with self.assertRaisesRegex(ValueError, "driver"):
            check_period(clocks, graph, 1, 4, [256, 128, 256])

    def test_packet_totals_and_buffer_holes_are_per_input(self):
        sizes = {key: dict(packets=n, raw=256*n) for n, key in enumerate(INPUTS, 800)}
        take = dict(decoded=dict(pictures=126), holes=[256, 0, 0],
                    lengths=[dict(packets=s["packets"], raw_frames=s["raw"]) for s in sizes.values()])
        text = ("system missing frames: expired 0, holes 256, underrun 1\n"
                "microphone missing frames: expired 5, holes 0, underrun 0\n"
                "Both inputs missing: 0 stereo frames\n")
        self.assertEqual(check_totals(text, take, sizes), 201600)
        for holes in ([0, 256, 0], [256, 0, 1], [257, 5, 0]):
            with self.assertRaisesRegex(ValueError, "holes"):
                check_totals(text, dict(take, holes=holes), sizes)
        take["lengths"].reverse()
        with self.assertRaisesRegex(ValueError, "different Lite save"):
            check_totals(text, take, sizes)

    def test_need_two_separate_observations(self):
        with self.assertRaisesRegex(ValueError, "extended"):
            run(None, None, 256, 128, trace=True)
        with self.assertRaisesRegex(ValueError, "two separate"):
            Trace(None, None, None).review("Lite length report end\n"*2, dict(takes=[{}, {}]))
