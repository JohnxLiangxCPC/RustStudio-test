import unittest
from unittest.mock import patch

import compact_xruns as compact
import full_hd_capture as hd


class CompactXruns(unittest.TestCase):
    def setUp(self):
        self.cycles = [dict(sequence=i, stamp=i*3000000, duration=144, inputs=dict(node=c))
                       for i, c in enumerate([0, 1, 2, 4])]
        self.edges = [dict(packet_index=10+i, before=i*144, after=(i+1)*144, wait_class=k)
                      for i, k in enumerate("LS")]
        self.ranges = [dict(system=dict(gaps=g), frames=i)
                       for i, g in enumerate([[0], [1], [0, 1], []], 1)]

    def read(self):
        return compact.compare("system", "node", self.cycles, self.edges, 30, self.ranges)

    def test_callback_uses_the_local_input_and_preserves_rounding_uncertainty(self):
        text = """system gap buffer: 0 prior 128 frames held 5 ns, next dequeue 1000600 ns after return
system gap handoff: 0 prior producer 0 ns consumer 1 ns, next held 1 ns producer 0 ns consumer 2 ns
system gap poll: 0 0 intervening, before final poll 100 ns, until dequeue 1000500 ns, first callback 400 ns, callback relative to cycle 1700000 to 1700002 ns, input after first 1000000 ns"""
        def read(value):
            edges = [dict(wait_ns=0), dict(wait_class="L")]
            compact.wait_classes(value, "system", edges, 1)
            self.assertEqual(edges[0]["wait_class"], "S")
            self.assertNotIn("callback", edges[1])
            return edges[0].get("callback")
        self.assertEqual(read(text), dict(from_cycle_ns=[2689582, 2710420], from_reference_ns=[2700000, 2700002],
                                          after_first_ns=1000000,
                                          to_dequeue_ns=100, prior_frames=128, period="reached"))
        self.assertEqual(read(text.replace("1000000 ns", "0 ns"))["period"], "below")
        self.assertEqual(read(text.replace("1000000 ns", "966667 ns"))["period"], "uncertain")
        self.assertIsNone(read(text.replace("1000000 ns", "unavailable")))
        self.assertIsNone(read(text.split("system gap poll:")[0]))
        for bad in (text.replace("1000000 ns", "1000101 ns"), text.replace("poll: 0", "poll: 1"),
                    text.replace("1700000 to", "1800000 to"), text+"\n"+text.splitlines()[-1]):
            with self.assertRaises(ValueError):
                read(bad)

    def test_return_callback_uses_valid_driver_wake_and_ordered_input_execution(self):
        stamp = 12_000_000
        def observed(start, stop):
            return dict(signal=stamp+start-1, awake=stamp+start, finish=stamp+stop, status="finished")
        cycle = dict(stamp=stamp, flags=0, driver_observation=observed(100_000, 110_000),
                     followers=dict(node=observed(125_000, 250_000)))
        def read(lo, hi, current=cycle):
            edge = dict(after=576, callback=dict(from_cycle_ns=[lo, hi], prior_frames=144))
            return compact.return_wake(current, "node", edge)
        for lo, hi, delay, follower in (
                (0, 99_999, "early", "before"), (99_999, 100_000, "uncertain", "before"),
                (100_000, 130_000, "below", "uncertain"), (125_000, 250_000, "below", "inside"),
                (250_001, 3_099_999, "below", "after"), (250_001, 3_100_000, "uncertain", "after"),
                (3_100_000, 3_100_001, "reached", "after")):
            self.assertEqual(read(lo, hi), (delay, follower))
        self.assertEqual(read(1, 2, None), ("unmatched", None))
        self.assertEqual(read(1, 2, dict(cycle, flags=2)), ("recovery", None))
        self.assertEqual(read(1, 2, dict(cycle, flags=None)), ("unknown_flags", None))
        self.assertEqual(compact.return_wake(cycle, "node", {}), ("no_callback", None))
        cycle["driver_observation"]["status"] = "triggered"
        cycle["followers"]["node"]["finish"] = stamp
        self.assertEqual(read(150_000, 200_000), ("no_wake", "unavailable"))
        with self.assertRaises(ValueError):
            read(10, 9)
        with self.assertRaises(ValueError):
            read(1, 2, dict(cycle, stamp=stamp+30_000))

    def test_restore_the_clock_anchor_before_comparing_unrounded_profiler_wakes(self):
        from pipewire_cycles import cycle_reference_ns
        from random import Random
        random = Random(71)
        for _ in range(200):
            # Emulate the integer frame reference subtracted by the Rust probe.
            stamp = random.randrange(100_000_000, 9_000_000_000)
            tick = compact.ticks(stamp)
            reference = (tick*10**9+24000)//48000
            self.assertEqual(reference, cycle_reference_ns(tick))
            def phase(a, b):
                return dict(signal=stamp+a-1, awake=stamp+a, finish=stamp+b, status="finished")
            cycle = dict(stamp=stamp, flags=0, driver_observation=phase(10, 20),
                         followers=dict(node=phase(100, 300)))
            def read(a, b):
                poll = dict(input_after_first_ns=50, input_to_dequeue_ns=17,
                            callback_cycle_ns=[stamp-reference+a-50, stamp-reference+b-50])
                sample = compact.callback_window(poll, 128)
                return compact.return_wake(cycle, "node", dict(after=tick, callback=sample))
            self.assertEqual(read(101, 299), ("below", "inside"))
            self.assertEqual(read(99, 101), ("below", "uncertain"))
            self.assertEqual(read(301, 350), ("below", "after"))
            self.assertEqual(read(9, 11), ("uncertain", "before"))

    def test_pending_execution_requires_the_same_signal_and_consistent_wake(self):
        stamp = 12_000_000
        done = dict(status="finished", signal=stamp+1, awake=stamp+20, finish=stamp+80)
        pending = dict(done, status="triggered", awake=stamp-5, finish=stamp-1)
        def read(first=pending, second=done, seq=5, flags=0, bounds=(25, 75)):
            history = [dict(sequence=4, stamp=stamp, flags=0, followers=dict(node=first)),
                       dict(sequence=seq, stamp=stamp+3_000_000, flags=flags, followers=dict(node=second))]
            sample = dict(from_cycle_ns=[-999, 999], from_reference_ns=bounds) if bounds else None
            return compact.follow_return(history, 0, "node", dict(after=576, callback=sample))

        self.assertEqual(read(), ("triggered", "at_or_after", "finished", "inside", None))
        self.assertEqual(read(bounds=(-1, 0)), ("triggered", "before", "finished", "before", None))
        self.assertEqual(read(bounds=(0, 2)).signal, "uncertain")
        self.assertEqual(read(bounds=None), ("triggered", None, "finished", None, None))
        self.assertEqual(read(first=done).next_state, "current_finished")
        self.assertEqual(read(second=pending).next_state, "pending")
        self.assertEqual(read(second=dict(done, signal=stamp+2)).next_state, "changed")
        self.assertEqual(read(first=dict(done, status="awake", awake=stamp+19)).next_state, "conflict")
        self.assertEqual(read(second=dict(done, finish=stamp)).next_state, "invalid")
        self.assertEqual(read(seq=6).next_state, "disconnected")
        self.assertEqual(read(flags=2).next_state, "unavailable")
        self.assertEqual(read(first=dict(done, awake=stamp)).clock_issue, "wake_before_signal")
        self.assertIsNone(read(second=dict(done, finish=stamp)).clock_issue)

    def test_activation_rejects_only_fields_reported_for_the_observed_state(self):
        stamp = 2_000_000_000
        def read(**changes):
            record = dict(status="finished", signal=stamp, awake=stamp+10, finish=stamp+20)
            record.update(changes)
            return compact.inspect_activation(dict(stamp=stamp, flags=0, followers=dict(node=record)), "node")

        for field in ("signal", "awake", "finish"):
            for value, problem in ((None, "missing"), (0, "missing"), (False, "invalid"),
                                   (-1, "invalid"), (2**64, "invalid"),
                                   (stamp+10**9+1, "out_of_window"), (stamp-10**9-1, "out_of_window")):
                row = read(**{field: value})
                key = "wake" if field == "awake" else field
                self.assertEqual(row[3:], (None, None, key+"_"+problem))
        self.assertEqual(read(finish=stamp+9)[3:], (None, None, "finish_before_wake"))
        self.assertEqual(read(awake=stamp-1)[3:], (None, None, "wake_before_signal"))
        self.assertEqual(read(status="triggered", awake=0, finish=0)[3:], (None, None, None))
        self.assertEqual(read(status="awake", finish=0)[3:], (stamp+10, None, None))
        self.assertEqual(read(awake=stamp, finish=stamp)[3:], (stamp, stamp, None))

    def test_return_wakes_do_not_merge_equal_counter_and_wait_states(self):
        a = dict(before=144, after=432, wait_class="S", xrun_change="rise",
                 return_wake=compact.ReturnWake("below", "inside"))
        b = dict(a, return_wake=compact.ReturnWake("no_callback", None))
        tracks = dict(system=dict(gaps=[a, b]), microphone=dict(gaps=[a]))
        parts = [dict(frames=4, system=dict(gaps=[i]), microphone=dict(gaps=[0])) for i in (0, 1)]
        x, y = compact.shared_losses(tracks, parts)
        self.assertEqual(x["system"]["return_wake"]["driver_to_callback"], "below")
        self.assertEqual(y["system"]["return_wake"]["driver_to_callback"], "no_callback")
        self.assertEqual(y["microphone"]["return_wake"]["follower"], "inside")

    def test_prior_execution_is_separate_from_retained_current_fields(self):
        stamp = 6_000_000
        first = dict(status="finished", signal=stamp-30, awake=stamp-20, finish=stamp-5)
        next_row = dict(first, status="triggered", signal=stamp+1)
        def read(previous=first, current=next_row, flags=0, step=1, bounds=(-18, -11)):
            history = [dict(stamp=stamp-3_000_000, flags=flags, sequence=1, followers=dict(node=previous)),
                       dict(stamp=stamp, flags=0, sequence=1+step, followers=dict(node=current))]
            sample = dict(from_cycle_ns=[-99, 99], from_reference_ns=bounds, prior_frames=144) if bounds else None
            edge = dict(after=288, callback=sample)
            return compact.prior_activation(history, 1, "node", edge)

        self.assertEqual(read(), ("ordered", "inside", "both"))
        self.assertEqual(read(current=dict(next_row, finish=0), bounds=None), ("ordered", None, "wake"))
        self.assertEqual(read(current=dict(next_row, awake=0), bounds=(-5, 0)), ("ordered", "uncertain", "finish"))
        self.assertEqual(read(current=dict(next_row, awake=0, finish=0), bounds=(0, 5)), ("ordered", "after", "none"))
        self.assertEqual(read(previous=dict(first, finish=stamp+2)).state, "overlap")
        self.assertEqual(read(current=first).state, "same")
        self.assertEqual(read(current=dict(next_row, signal=stamp-40)).state, "reversed")
        self.assertEqual(read(previous=dict(first, status="triggered")).state, "pending")
        self.assertEqual(read(previous=dict(first, finish=stamp-25)).state, "invalid")
        self.assertEqual(read(step=2).state, "disconnected")
        self.assertEqual(read(flags=2).state, "unavailable")

    def test_gap_start_uses_prior_dispatch_and_the_input_specific_callback(self):
        text = """system gap buffer: 0 prior 144 frames held 50 ns, next dequeue 6000550 ns after return
system gap handoff: 0 prior producer 50 ns consumer 0 ns, next held 0 ns producer 0 ns consumer 0 ns
system gap poll: 0 0 intervening, before final poll 100 ns, until dequeue 6000400 ns, first callback 6000200 ns, callback relative to cycle 200 to 202 ns, input after first 100 ns, CPU before callback 100 ns, SPA before/wait/after 10/6000180/10 ns, CPU 10/80/10 ns"""
        edge = dict(before=144, after=432, wait_ns=0)
        compact.wait_classes(text, "system", [edge], 1)
        cycles = [dict(sequence=i, stamp=i*3_000_000, flags=0) for i in range(5)]
        def at(i, driver, source):
            cycles[i].update(driver_observation=dict(status="triggered", signal=driver),
                             followers=dict(node=dict(status="triggered", signal=source)))
        at(1, 1, 2)
        def observe(offset, other=3_000_000):
            at(2, 3_000_000+offset, 3_000_000+other)
            return compact.gap_start(cycles, (1, 1, 3, 3), "node", edge)
        for delay, stage in ((-101, "before_dispatch"), (-100, "uncertain"), (-98, "before_poll"),
                             (0, "uncertain"), (2, "before_wait"), (12, "in_wait"),
                             (6000192, "after_wait"), (6000202, "before_input"),
                             (6000302, "in_callback"), (6000402, "after_dequeue")):
            self.assertEqual(observe(delay)[:2], (stage, "in_wait"))
            if stage != "in_wait":
                self.assertIsNone(observe(delay).wait_remaining)
        # End of wait is at 6000190..6000192 ns, and 144 frames take 3 ms.
        self.assertEqual(observe(3000190).wait_remaining, "reached")
        self.assertEqual(observe(3000191).wait_remaining, "uncertain")
        self.assertEqual(observe(3000192).wait_remaining, "uncertain")
        self.assertEqual(observe(3000193).wait_remaining, "below")
        self.assertEqual(observe(2, -2999998).input, "same")
        self.assertEqual(observe(2, -2999999).input, "reversed")
        # The compact representation has no full pair of delivery intervals.
        from compact_gaps import tail_callbacks
        edge = dict(before=144, after=432, packet_index=65, event_class="L", wait_class="S")
        tail_callbacks("Private tail callbacks system: 1 polls\n"
                       "Private tail callback system: 64 65 144 200 202 100 100 poll 100 6000200 6000400 spa 10 6000180 10",
                       "system", [edge], dict(min_frames=144, max_frames=144))
        self.assertEqual(observe(-98).driver, "before_poll")
        self.assertEqual(observe(3000190).wait_remaining, "reached")
        self.assertEqual(observe(3000191).wait_remaining, "uncertain")
        self.assertEqual(observe(3000193).wait_remaining, "below")
        prior = dict(wait_ns=0, callback_to_dequeue_ns=100, dequeue_ns=6000500)
        compact.check_return_transfer(dict(edge, frames=144), prior)
        with self.assertRaises(ValueError):
            compact.check_return_transfer(dict(edge, frames=144), dict(prior, dequeue_ns=6000499))
        del edge["return_poll"]["spa_phases"]
        self.assertEqual(observe(100).input, "in_poll")
        cycles[2]["flags"] = 2
        self.assertEqual(observe(100).driver, "unavailable")
        cycles[2]["stamp"] += 30_000
        self.assertEqual(observe(100).driver, "no_start")
        del edge["return_poll"]
        self.assertEqual(observe(100).driver, "no_timing")
        self.assertEqual(compact.gap_start(cycles, None, "node", edge).driver, "unmatched")

    def test_remaining_wait_does_not_round_a_128_frame_packet_to_whole_ns(self):
        self.assertEqual(compact.wait_remaining(1, 2666666, 128), "below")
        self.assertEqual(compact.wait_remaining(2666667, 2666667, 128), "reached")
        self.assertEqual(compact.wait_remaining(2666666, 2666667, 128), "uncertain")
        for values in ((0, 1, 1), (2, 1, 1), (1, 1, 0), (1, True, 1)):
            with self.assertRaises(ValueError):
                compact.wait_remaining(*values)

    def test_next_signal_uses_both_clock_bounds_and_separate_driver_and_input_times(self):
        stamp = 6_000_000
        def cycle(i, time):
            return dict(stamp=time, flags=0, sequence=i,
                        driver_observation=dict(status="triggered", signal=time),
                        followers=dict(node=dict(status="triggered", signal=time+30)))
        history = [cycle(1, stamp), cycle(2, stamp+3_000_000)]
        def read(lo, hi, delay):
            callback = dict(from_cycle_ns=[-1, 1], from_reference_ns=[lo, hi], to_dequeue_ns=delay)
            return compact.next_signal(history, 0, "node", dict(after=288, callback=callback))
        self.assertEqual(read(2_999_980, 2_999_990, 20), ("during_transfer", "dequeued_before"))
        self.assertEqual(read(2_999_980, 2_999_990, 10).driver, "uncertain")
        self.assertEqual(read(2_999_999, 3_000_000, 40), ("uncertain", "during_transfer"))
        self.assertEqual(read(3_000_000, 3_000_000, 0), ("callback_at_or_after", "dequeued_before"))
        self.assertEqual(read(1, 1, None).driver, "no_callback")
        for args in ((2, 1, 5), (1, 2, -1), (1, 2, True)):
            with self.assertRaises(ValueError):
                read(*args)
        history[1]["followers"]["node"]["signal"] = stamp+30
        self.assertEqual(read(1, 1, 1), ("dequeued_before", "same"))
        history[1]["followers"]["node"]["signal"] -= 1
        self.assertEqual(read(1, 1, 1).input, "reversed")
        history[1]["flags"] = 2
        self.assertEqual(read(1, 1, 1).driver, "unavailable")
        history[1]["sequence"] += 1
        self.assertEqual(read(1, 1, 1).driver, "disconnected")

    def test_rejected_callback_uses_the_correct_graph_reference_and_transfer(self):
        def cycle(t):
            stamp = t*3_000_000
            driver = dict(status="finished", signal=stamp, awake=stamp+10, finish=stamp+20)
            follower = dict(status="finished", signal=stamp+30, awake=stamp+40, finish=stamp+90)
            return dict(stamp=stamp, flags=0, sequence=t, driver_observation=driver, followers=dict(node=follower))
        history = [cycle(t) for t in range(1, 5)]
        times = {144*t: [t-1] for t in range(1, 5)}
        callback = dict(from_cycle_ns=[40, 50], prior_frames=144, to_dequeue_ns=20)
        edge = dict(after=288, unique_clock=True, callback=callback)
        def read(step, elapsed, same=False, prior=False, *, following=False, delay=20):
            transfers = dict(steps=dict(callback_ns=elapsed), prior=dict(callback_to_dequeue_ns=20),
                             current=dict(dequeue_ns=(elapsed or 0)+delay-20, callback_to_dequeue_ns=delay,
                                          same_dispatch=same))
            row = dict(deliveries=dict(rejected_step=step), transfers=transfers)
            observations = compact.rejection_observations(history, times, "node", edge, row)
            return observations[2 if following else int(prior)]
        self.assertEqual(read(0, 2_999_900, following=True, delay=60), ("during_transfer", "dequeued_before"))
        self.assertEqual(read(144, 2_999_900, following=True, delay=60), ("dequeued_before", "dequeued_before"))
        self.assertEqual(read(288, 100, following=True), ("unmatched", "unmatched"))
        self.assertEqual(read(144, 15, prior=True), ("ordered", "inside", "none"))
        self.assertEqual(read(0, 15, prior=True), ("ordered", "after", "none"))
        self.assertEqual(read(144, None, prior=True), ("ordered", None, "none"))
        self.assertEqual(read(0, 15), ("below", "inside"))
        callback.update(from_reference_ns=[40, 50], from_cycle_ns=[-10378, 10468])
        self.assertEqual(read(0, 15), ("below", "inside"))
        self.assertEqual(read(0, 3_000_015), ("reached", "after"))
        self.assertEqual(read(144, 3_000_015), ("below", "inside"))
        self.assertEqual(read(144, 15), ("early", "before"))
        self.assertEqual(read(144, None), ("no_callback", None))
        self.assertEqual(read(288, 10), ("unmatched", None))
        self.assertEqual(read(-144, 10), ("unmatched", None))
        with self.assertRaises(ValueError):
            read(0, 15, True)
        times[432].append(3)
        self.assertEqual(read(144, 15), ("unmatched", None))
        times[432].pop()
        history[-1]["sequence"] += 1
        self.assertEqual(read(144, 15), ("unmatched", None))

    def test_return_transfer_checks_detailed_callback_and_compact_wait(self):
        prior = dict(dequeue_ns=100, delivery_ns=151, wait_ns=0, callback_to_dequeue_ns=37)
        edge = dict(intervals_ns=(100, 151), wait_ns=0, callback=dict(to_dequeue_ns=37))
        compact.check_return_transfer(edge, prior)
        for key in prior:
            with self.assertRaises(ValueError):
                compact.check_return_transfer(edge, dict(prior, **{key: prior[key]+1}))
        tail = dict(frames=128, wait_class="S")
        compact.check_return_transfer(tail, prior)
        compact.check_return_transfer(dict(tail, callback=edge["callback"]), prior)
        for bad in (None, dict(to_dequeue_ns=38)):
            with self.assertRaisesRegex(ValueError, "callback disagrees"):
                compact.check_return_transfer(dict(tail, callback=bad), prior)
        for wait in (None, 2666667):
            with self.assertRaises(ValueError):
                compact.check_return_transfer(tail, dict(prior, wait_ns=wait))

    def test_shared_increments_and_ambiguous_losses_never_double_count(self):
        result = self.read()
        self.assertEqual(result["increments"], dict(interval_only=1, shared=1, following_only=2, remainder=0))
        self.assertEqual(result["windows"]["reached"]["both"], dict(gaps=1, missing=1))
        self.assertEqual(result["windows"]["below"]["both"], dict(gaps=1, missing=2))

    def test_do_not_interpolate_missing_or_ambiguous_cycles(self):
        self.cycles[3]["sequence"] += 1
        result = self.read()
        self.assertEqual(result["scopes"], dict(matched=1, skipped=1))
        self.assertEqual(result["windows"]["below"]["unknown"]["missing"], 2)
        self.cycles.insert(2, dict(self.cycles[1]))
        for i, cycle in enumerate(self.cycles):
            cycle["sequence"] = i
        self.assertEqual(self.read()["scopes"], dict(ambiguous=2))
        self.cycles[1]["sequence"] = 0
        with self.assertRaises(ValueError):
            self.read()

    def test_pair_uses_delivery_identity_and_separate_rejection_cycle(self):
        def joined(events):
            return compact.compare("system", "node", self.cycles, self.edges, 30,
                                   self.ranges, events)["repeat_windows"]

        self.assertEqual(joined({}), [])
        self.assertIsNone(joined(None))
        event = dict(gap=1, cycle=288, intact=True, prior=2, repeated=0, dispatch=None, channels={}, alignment={})
        clock = dict(packet=12, return_step=144, rejected_step=0, observations=[1, 1, 1])
        self.assertEqual(joined({12: event}), [dict(gap=1, deliveries=clock, wait="below", scope="matched", during=1,
                                                  following=2, intact=True, rejection_tick="same", dispatch=None, channels={},
                                                  alignment={}, prior_missing=2, repeated_missing=0)])
        for cycle, expected in [(432, "next"), (144, "earlier"), (700, "unknown")]:
            pair, = joined({12: dict(event, cycle=cycle)})
            self.assertEqual(pair["rejection_tick"], expected)
            self.assertEqual(pair["deliveries"]["rejected_step"], cycle-288)
            self.assertEqual(pair["deliveries"]["observations"], [1, 1, int(cycle != 700)])
        for packet in (11, 13):
            with self.assertRaises(ValueError):
                joined({packet: event})
        self.cycles[3]["sequence"] += 1
        pair, = joined({12: event})
        self.assertEqual((pair["scope"], pair["rejection_tick"]), ("skipped", "unknown"))
        self.assertIsNone(pair["during"])
        self.assertIsNone(pair["following"])

    def test_duplicate_replay_crosses_driver_before_input_signal(self):
        from compact_gaps import rejection_transfers
        from capture_slice_report import repeat_signal_counts

        node, peer = compact.NODES
        history = []
        for i in range(1, 7):
            stamp = i*3_000_000
            history.append(dict(sequence=i, stamp=stamp, duration=144, flags=0,
                                inputs={node: int(i >= 4), peer: 0},
                                driver_observation=dict(status="finished", signal=stamp,
                                                        awake=stamp+1, finish=stamp+10),
                                followers={node: dict(status="triggered", signal=stamp+100)}))
        # Raw trace durations. The return starts 60 ns before the next
        # driver signal, is dequeued 20 ns after it, then rejected on repeat.
        def sample(n, delay):
            return (f"dequeue {n} delivery {n} hold 1 producer 1 consumer 0 "
                    f"same dispatch false callback {delay} wait 0")
        text = f"system rejection transfers ns: packet 12, prior {sample(999, 80)}, current {sample(120, 50)}"
        transfers = rejection_transfers(text, "system", [12])[12]
        self.assertEqual(transfers["steps"]["callback_ns"], 150)

        def replay(tick):
            callback = dict(from_cycle_ns=[2_999_940]*2, to_dequeue_ns=80, prior_frames=144)
            edge = dict(packet_index=11, before=288, after=576, frames=144, wait_class="S", callback=callback)
            event = dict(gap=0, cycle=tick, intact=True, prior=144, repeated=0, dispatch=None,
                         channels={}, alignment={}, transfers=transfers)
            view = compact.compare("system", node, history, [edge], 30, [], {12: event})
            windows = view["repeat_windows"]
            compact.loss_phases("system", node, history, history, [edge], [], windows=windows)
            self.assertEqual(windows[0]["deliveries"]["packet"], 12)
            return repeat_signal_counts(windows)

        same = replay(576)
        self.assertEqual(same["repeat_next_return_driver_during_transfer"], 1)
        self.assertEqual(same["repeat_next_return_input_dequeued_before"], 1)
        self.assertEqual(same["repeat_next_rejected_driver_callback_at_or_after"], 1)
        self.assertEqual(same["repeat_next_rejected_input_during_transfer"], 1)
        moved = replay(720)
        self.assertEqual(moved["repeat_next_rejected_driver_dequeued_before"], 1)
        self.assertEqual(moved["repeat_next_rejected_input_dequeued_before"], 1)
        history[-1]["sequence"] += 1
        self.assertEqual(replay(720)["repeat_next_rejected_driver_unmatched"], 1)

    def test_zero_windows_follow_deliveries_and_keep_missing_separate(self):
        info = dict(empty="sized", count=2, following="verified", source="gap_plus_zeros")
        self.edges[0].update(wait_ns=3100000, frames=144)
        self.edges[1].update(frames=288)
        self.ranges[0]["microphone"] = dict(gaps=[0])
        self.ranges[2]["microphone"] = dict(gaps=[0])
        def read(zeros):
            return compact.compare("system", "node", self.cycles, self.edges, 30, self.ranges,
                                   zero_returns=zeros)["zero_windows"]
        self.assertIsNone(read(None))
        self.assertEqual(read({}), [])
        with self.assertRaisesRegex(ValueError, "unmatched zero"):
            read({12: info})
        zero, = read({10: info})
        self.assertEqual(zero, dict(gap=0, empty="sized", packets=2, successor="verified",
                                   source="gap_plus_zeros", gap_frames=144, missing=1, shared=1,
                                   wait="reached", wait_ns=3100000, scope="matched",
                                   during=1, following=1, change="rise", irregularity=None))
        self.cycles[2]["inputs"]["node"] = 1
        compact_row, = read({11: dict(info, count=1, following="rejected", source="unknown")})
        self.assertEqual((compact_row["wait"], compact_row["wait_ns"]), ("below", None))
        self.assertEqual((compact_row["change"], compact_row["following"]), ("flat", 3))
        self.assertEqual((compact_row["missing"], compact_row["shared"]), (2, 0))

    def test_repeated_zero_return_endpoint_never_selects_one_xrun_delta(self):
        history = [dict(sequence=i, stamp=t*3000000, duration=144, inputs=dict(node=c))
                   for i, (t, c) in enumerate(zip([0, 1, 2, 2, 3], [0, 0, 0, 1, 2]))]
        edge = dict(packet_index=11, before=144, after=288, frames=128, wait_class="U")
        info = dict(empty="unavailable", count=1, following="end", source="unknown")
        def read():
            row, = compact.compare("system", "node", history, [edge], 12, [],
                                   zero_returns={11: info})["zero_windows"]
            self.assertIsNone(row["during"])
            self.assertIsNone(row["following"])
            return row["change"], row["irregularity"]
        self.assertEqual(read(), ("possible", "repeated_endpoint"))
        history[-1]["sequence"] += 1
        self.assertEqual(read(), ("unknown", "unbounded"))

    def test_same_clock_route_splits_driver_and_peer_at_the_actual_return(self):
        for i, cycle in enumerate(self.cycles):
            cycle["inputs"]["mic"] = (7, 7, 8, 11)[i]
            cycle["driver_xruns"] = (2, 4, 4, 5)[i]
        route = compact.route_counters(self.cycles, "mic")
        expected = dict(peer=dict(during=1, following=3), driver=dict(during=2, following=1))
        self.assertEqual(compact.route_window(route, (0, 2)), expected)
        edge = dict(self.edges[0], after=288, frames=144)
        event = dict(gap=0, cycle=432, intact=True, prior=144, repeated=0, dispatch=None,
                     channels={}, alignment={})
        zero = dict(empty="sized", count=1, following="rejected", source="unknown")
        def read():
            view = compact.compare("system", "node", self.cycles, [edge], 30, [], {11: event},
                                   {10: zero}, route)
            repeat, = view["repeat_windows"]
            accepted, = view["zero_windows"]
            self.assertEqual(repeat["route"], accepted["route"])
            return accepted["route"]
        self.assertEqual(read(), expected)
        self.cycles[2]["sequence"] += 1
        self.cycles[3]["sequence"] += 1
        self.assertIsNone(read())

    def test_repeat_peer_distinguishes_mix_overlap_from_equal_driver_ticks(self):
        edge = dict(start=-10, frames=128, before=80, after=336)
        peer = dict(edge, start=6, frames=64, packet_index=8, wait_class="U")
        track = dict(gaps=[peer], events={}, packets=12, rejected=set())
        ranges = [dict(start=0, frames=20, microphone={}, system={}),
                  dict(start=30, frames=12, system={}), dict(start=110, frames=40, microphone={})]

        def read(n=32):
            return compact.repeat_peer("system", "microphone", track, edge, dict(prior_missing=n), ranges)

        expected = dict(index=0, frames=64, wait="unavailable", packets=("accepted", "accepted"))
        self.assertEqual(read(), dict(missing=28, shared=20, matches=1, gap=expected))
        with self.assertRaises(ValueError):
            read(19)
        track.update(events={9: {}}, rejected={9})
        self.assertEqual(read()["gap"]["packets"], ("accepted", "repeat"))
        track["events"] = None
        self.assertIsNone(read()["gap"]["packets"])
        track["gaps"].append(dict(peer, packet_index=10))
        self.assertEqual(read(), dict(missing=28, shared=20, matches=2, gap=None))
        track["gaps"] = [dict(peer, after=465)]
        self.assertEqual(read(), dict(missing=28, shared=20, matches=0, gap=None))

    def test_pair_repeats_requires_reciprocal_unique_gaps_and_clips_common_loss(self):
        def row(gap, peer, packet, step):
            match = dict(index=peer, packets=("accepted", "repeat"))
            return dict(gap=gap, peer=dict(gap=match, shared=40),
                        deliveries=dict(packet=packet, rejected_step=step))

        a, b = row(0, 1, 21, 0), row(1, 0, 42, 128)
        result = dict(system=dict(repeat_windows=[a]), microphone=dict(repeat_windows=[b]))
        tracks = dict(system=dict(gaps=[dict(start=-20, frames=128, packet_index=20)]),
                      microphone=dict(gaps=[{}, dict(start=80, frames=64, packet_index=41)]))
        both = [dict(start=70, frames=42, system={}, microphone={}),
                dict(start=112, frames=8, system={})]
        compact.pair_repeats(result, tracks, both)
        self.assertEqual(a["peer"].pop("repeat"), dict(packet=42, start_offset=100, tick_offset=128,
                                                     overlap=28, shared=28))
        self.assertEqual(b["peer"].pop("repeat"), dict(packet=21, start_offset=-100, tick_offset=-128,
                                                     overlap=28, shared=28))
        match = b["peer"]["gap"]
        b["peer"]["gap"] = None
        compact.pair_repeats(result, tracks, both)
        self.assertNotIn("repeat", a["peer"])
        self.assertNotIn("repeat", b["peer"])
        b["peer"]["gap"] = match
        b["peer"]["shared"] = 0
        with self.assertRaises(ValueError):
            compact.pair_repeats(result, tracks, both)
        tracks["microphone"]["gaps"][1]["start"] = 128
        compact.pair_repeats(result, tracks, both)
        self.assertEqual(a["peer"]["repeat"]["overlap"], 0)
        self.assertEqual(a["peer"]["repeat"]["shared"], 0)
        match["packets"] = ("accepted", "accepted")
        with self.assertRaises(ValueError):
            compact.pair_repeats(result, tracks, both)

    def test_absent_driver_counters_never_become_zero_or_hide_resets(self):
        route = compact.route_counters(self.cycles, "node")
        self.assertEqual(compact.route_window(route, (0, 2))["driver"], dict(during=None, following=None))
        self.cycles[0]["driver_xruns"] = 5
        self.cycles[2]["driver_xruns"] = 6
        self.cycles[3]["driver_xruns"] = 6
        route = compact.route_counters(self.cycles, "node")
        self.assertEqual(compact.route_window(route, (0, 2))["driver"], dict(during=None, following=0))
        self.assertEqual(compact.route_window(route, (0, 2))["peer"], dict(during=2, following=2))
        self.cycles[0]["driver_xruns"] = 7
        with self.assertRaisesRegex(ValueError, "reset"):
            compact.route_counters(self.cycles, "node")

    def test_outer_counts_are_relative_to_each_followers_lifetime(self):
        system, mic = compact.NODES
        graph = {"Dummy-Driver": (5,), system: (6,), mic: (7,)}
        records = []
        for i in range(10):
            records.extend([dict(type="info", count=i), dict(type="clock", id=5, rate="1/48000",
                            duration=144, nsec=3_000_000*i), dict(type="driver", id=5)])
            if i < 9:
                records.append(dict(type="follower", id=6, name=system, xrun_count=11+i))
            if i > 0:
                records.append(dict(type="follower", id=7, name=mic, xrun_count=4))
        history = compact.observed_clocks(records, graph)
        inner = compact.clock_history(records, 9_000_000, 15_000_000, graph, dict(separate="shared"))
        for name, node, start, counts in (("system", system, 3, [3, 2, 3]), ("microphone", mic, 2, [0, 0, 0])):
            samples = history[name]
            self.assertEqual(len(samples), 9)
            worker = inner[name]
            self.assertEqual(worker, samples[start:start+3])
            self.assertIn("driver_observation", worker[0])
            view = compact.loss_phases(name, node, samples, worker, [], [])
            self.assertEqual(view["extra_cycles"], dict(before=start, after=6-start))
            self.assertEqual(list(view["deltas"].values()), counts)
            self.assertEqual(view["loss"], {})
            with self.assertRaisesRegex(ValueError, "disagrees"):
                compact.loss_phases(name, node, samples, worker[::2], [], [])
        for change in (dict(id=9), dict(xrun_count=0)):
            with self.assertRaises(ValueError):
                compact.observed_clocks(records[:-1]+[dict(records[-1], **change)], graph)

    def test_missing_frames_partition_by_both_counter_transitions(self):
        counts = [2, 2, 3, 3, 3, 3, 6, 6]
        history = [dict(sequence=i, stamp=i*3000000, duration=144, inputs=dict(node=c))
                   for i, c in enumerate(counts)]
        edges = [dict(before=i*144, after=(i+1)*144) for i in range(7)]
        ranges = [dict(system=dict(gaps=[i]), frames=i+1) for i in range(7)]
        ranges[2]["microphone"] = dict(gaps=[])
        ranges += [dict(system=dict(gaps=g), frames=9) for g in ([], [0, 1])]
        def read():
            return compact.loss_phases("system", "node", history, history[2:6], edges, ranges)
        result = read()
        self.assertEqual(result["deltas"], dict(before=1, worker=0, after=3))
        self.assertEqual(result["loss"], dict(
            before=dict(rise=dict(missing=1, shared=0)), after=dict(rise=dict(missing=6, shared=0)),
            crossing=dict(rise=dict(missing=7, shared=0)), worker=dict(flat=dict(missing=7, shared=3)),
            unassigned=dict(outside=dict(missing=7, shared=0), multiple=dict(missing=9, shared=0),
                            no_gap=dict(missing=9, shared=0))))
        history[-1]["sequence"] += 1
        self.assertEqual(read()["loss"]["unassigned"]["skipped"]["missing"], 6)
        history[1]["sequence"] = 0
        with self.assertRaisesRegex(ValueError, "unordered"):
            read()

    def test_full_capture_bounds_include_outer_cycles_but_never_extrapolate(self):
        node, peer = compact.NODES
        history = [dict(sequence=i, stamp=t*3000000, duration=144, driver_xruns=i,
                        inputs={node: int(i >= 3), peer: int(i >= 4)})
                   for i, t in enumerate([0, 1, 1, 2, 3, 3, 4, 5, 6, 7])]
        edges = [dict(before=a*144, after=b*144) for a, b in [(1, 3), (2, 4), (4, 5), (5, 6), (6, 7)]]
        def read():
            rows = [dict(gap=i, scope="outside") for i in range(len(edges))]
            compact.loss_phases("system", node, history, history[6:8], edges, [], windows=rows)
            self.assertTrue(all(r["scope"] == "outside" for r in rows))
            return [r["capture_bounds"] for r in rows]
        head, across, worker, tail, unknown = read()
        self.assertEqual(head, dict(phase="before", repeated=True, capture=[1, 1], peer=[1, 1], driver=[2, 4]))
        self.assertEqual(across["phase"], "before")
        self.assertEqual(worker["phase"], "worker")
        self.assertEqual(tail["phase"], "after")
        self.assertIsNone(unknown)
        edges[1]["after"] = 5*144
        self.assertEqual(read()[1]["phase"], "crossing")
        del history[2]["inputs"][peer]
        del history[3]["driver_xruns"]
        self.assertEqual(read()[0], dict(phase="before", repeated=True, capture=[1, 1], peer=None, driver=None))
        history[4]["driver_xruns"] = 0
        with self.assertRaisesRegex(ValueError, "counter reset"):
            read()
        history[4]["driver_xruns"] = 4
        for sample in history[5:]:
            sample["sequence"] += 1
        self.assertIsNone(read()[0])

    def test_counter_bounds_require_both_flanks_and_include_every_boundary_choice(self):
        history = [dict(sequence=i, stamp=t*3_000_000, duration=144)
                   for i, t in enumerate((0, 1, 1, 2, 3, 3, 4))]
        by_frame = {144: [1, 2], 432: [4, 5]}
        edge = dict(before=144, after=432)
        def check(counts):
            return compact.endpoint_change(history, counts, by_frame, edge)
        self.assertEqual(check([0, 0, 1, 1, 2, 2, 4]), ("rise", "repeated_endpoint"))
        self.assertEqual(check([0, 0, 1, 1, 1, 2, 4]), ("possible", "repeated_endpoint"))
        self.assertEqual(check([0, 1, 1, 1, 1, 1, 4]), ("flat", "repeated_endpoint"))
        for split in range(1, len(history)):
            for c in history[split:]:
                c["sequence"] += 1
            self.assertEqual(check([0]*7), ("unknown", "unbounded"))
            for c in history[split:]:
                c["sequence"] -= 1

    def test_irregular_intervals_do_not_become_matched_cycles(self):
        for offset, step, kind in [(3, 1, "wide"), (0.5, 1, "short"), (1, 3, "following")]:
            history = [dict(sequence=i, stamp=int(t*3000000), duration=144, inputs=dict(node=int(i >= 2)))
                       for i, t in enumerate([0, 1, 1+offset, 1+offset+step, 3+offset+step])]
            edges = [dict(before=144, after=int((1+offset)*144))]
            ranges = [dict(system=dict(gaps=[0]), frames=n) for n in (64, 32)]
            ranges[0]["microphone"] = dict(gaps=[])
            result = compact.loss_phases("system", "node", history, history[1:4], edges, ranges)
            self.assertEqual(result["loss"], {"unassigned": {"irregular": dict(missing=96, shared=64)}})
            self.assertEqual(result["endpoint_change"], {kind: {"rise": dict(missing=96, shared=64)}})

    def test_mixed_clock_steps_and_audio_labels_are_independent(self):
        for width, label, progress in [(144, "continuous", "equal_gap"),
                                       (288, "unknown", "longer"), (0, "equal_gap", "balanced")]:
            # Two 144-frame steps first shorten then lengthen.
            stamps = [0, 144, 216, 432+width, 576+width]
            history = [dict(sequence=i, stamp=t*10**9//48000, duration=144, inputs=dict(node=0))
                       for i, t in enumerate(stamps)]
            edge = dict(before=144, after=432+width, frames=144, source_step=label)
            if label == "unknown":
                edge["source_channels"] = ("left_zero", "invalid")
            ranges = [dict(system=dict(gaps=[0]), frames=112), dict(system=dict(gaps=[0]), frames=32)]
            result = compact.loss_phases("system", "node", history, history[1:4], [edge], ranges)
            self.assertEqual(result["progress"], [dict(change="flat", clock=progress, source=label,
                                                       missing=144, shared=0)])

            expected = dict(period="mixed", prior="left_zero", returned="invalid", missing=144, shared=0)
            self.assertEqual(result["channel_edges"], [expected] if label == "unknown" else [])

    def test_only_unique_unknown_edges_contribute_channel_loss(self):
        history = [dict(sequence=i, stamp=i*3000000, duration=144, inputs=dict(node=0))
                   for i in range(5)]
        edge = dict(before=144, after=432, frames=144, source_step="unknown",
                    source_channels=("verified", "partial_zero"))
        ranges = [dict(system=dict(gaps=[0]), microphone={}, frames=48),
                  dict(system=dict(gaps=[0]), frames=32), dict(system=dict(gaps=[0, 1]), frames=64)]
        result = compact.loss_phases("system", "node", history, history, [edge, edge], ranges)
        self.assertEqual(result["channel_edges"], [dict(period="other", prior="verified",
                                                        returned="partial_zero", missing=80, shared=48)])

    def test_mix_positions_split_each_read_and_preserve_shared_groups(self):
        # The read brackets fall at 48..96 and 192..240 relative frames.
        points = [(2_000_000, 3_000_000, ()), (5_000_000, 6_000_000, ())]
        owner = dict(gaps=[])
        parts = [dict(start=0, frames=36, system=owner),
                 dict(start=40, frames=210, system=owner, microphone=owner),
                 dict(start=260, frames=12, system=owner, microphone=owner)]
        result = compact.mix_positions(parts, 48, points)
        self.assertEqual(result["system"]["before"], dict(missing=44, shared=8))
        self.assertEqual(result["microphone"]["before"], dict(missing=8, shared=8))
        self.assertEqual(result["system"]["worker"], dict(missing=96, shared=96))
        row, = compact.shared_losses({}, parts)
        self.assertEqual(row["mix_positions"], dict(before=8, worker=96, after=22, boundary=96))
        self.assertEqual(row["frames"], 222)
        del parts[-1]["mix_positions"]
        with self.assertRaisesRegex(ValueError, "shared position"):
            compact.shared_losses({}, parts)
        result = compact.mix_positions(parts, None, points)
        self.assertEqual(result["system"], dict(unanchored=dict(missing=258, shared=222)))
        for bad in (parts[::-1], parts+parts, [dict(start=1, frames=0, system=owner)]):
            with self.assertRaises(ValueError):
                compact.mix_positions(bad, 48, points)
        with self.assertRaises(ValueError):
            compact.mix_positions([], 48, points[::-1])

    def test_skipped_positions_include_steps_without_missing_audio(self):
        # At 48 kHz each millisecond spans 48 frames. The first two skipped
        # intervals share one missing range that crosses the intervening cycle.
        cycles = [dict(sequence=i, stamp=t*10**6, duration=48)
                  for i, t in enumerate((1, 3, 3, 5, 6, 8, 8, 10))]
        parts = [dict(start=0, frames=48, system={}),
                 dict(start=80, frames=75, system={}, microphone={}),
                 dict(start=155, frames=37, microphone={}),
                 dict(start=336, frames=48, system={})]
        read = compact.skipped_positions
        self.assertIsNone(read(cycles, parts, None, 432))
        result = read(cycles, parts, 48, 432)
        self.assertEqual(result["windows"], {
            "repeat": dict(count=2, frames=96, missing=16, shared=16, with_loss=1, with_shared=1),
            "other": dict(count=1, frames=48, missing=48, shared=11, with_loss=1, with_shared=1),
            "unknown": dict(count=1, frames=48, missing=0, shared=0, with_loss=0, with_shared=0)})
        self.assertEqual(read(cycles, [], 97, 382)["outside"], 2)
        cycles = cycles[:2]+cycles[3:]
        result = read(cycles, [], 48, 432)
        self.assertEqual(result["disconnected"], 1)
        self.assertEqual(result["windows"]["unknown"]["count"], 2)
        self.assertNotIn("other", result["windows"])

    def test_worker_skip_distance_counts_each_frame_once_even_between_close_skips(self):
        from collections import Counter
        skips = [(400, 528), (657, 785), (1172, 1300)]
        ranges = [dict(start=0, frames=600, system={}),
                  dict(start=600, frames=610, system={}, microphone={}),
                  dict(start=1210, frames=490, microphone={})]
        result = compact.skip_distances(skips, ranges, (10, 1690))
        expected = Counter()
        for frame in range(10, 1690):
            channel = "system" if frame < 600 else "shared" if frame < 1210 else "microphone"
            nearest = min(abs(frame-j) for a, b in skips for j in range(a, b))
            if not nearest:
                label = "inside"
            elif nearest > 256:
                label = "far"
            else:
                sides = {j < frame for a, b in skips for j in range(a, b) if abs(frame-j) == nearest}
                label = ("tie" if len(sides) == 2 else "after" if True in sides else "before")
                label += "_128" if nearest <= 128 else "_256"
            expected[label, channel] += 1
        self.assertEqual({(k, c): n for k, row in result.items() for c, n in row.items() if n}, expected)
        self.assertEqual(result["tie_128"]["system"], 1)
        self.assertEqual(result["tie_256"]["shared"], 1)
        self.assertEqual(compact.skip_distances([], ranges, (10, 1690)),
                         {"no_skip": dict(system=590, shared=610, microphone=480)})
        with self.assertRaises(ValueError):
            compact.skip_distances([(10, 30), (29, 50)], ranges, (10, 1690))

    def test_skip_distance_uses_inner_brackets_and_requires_contiguous_observations(self):
        points = ((0, 10**6), (9*10**6, 10**7))
        cycles = [dict(sequence=i, stamp=t*10**6, duration=48) for i, t in enumerate((2, 5, 6))]
        parts = [dict(start=0, frames=480, system={})]
        def read():
            return compact.skipped_positions(cycles, parts, 0, 480, points=points)["distances"]
        rows = read()
        self.assertEqual(rows["inside"]["system"], 96)
        self.assertEqual(sum(r["system"] for r in rows.values()), 384)
        cycles[-1]["sequence"] += 1
        self.assertIsNone(read())

    def test_distance_xruns_follow_each_owner_across_worker_cuts(self):
        points = ((0, 10**6), (21*10**6, 22*10**6))
        cycles = [dict(sequence=i, stamp=t*10**6, duration=48) for i, t in enumerate((9, 11, 12))]
        tracks = dict(system=dict(gaps=[dict(xrun_change="flat"), dict(xrun_change="unknown")]),
                      microphone=dict(gaps=[dict(xrun_change="rise"), dict(xrun_change="possible")]))
        parts = [dict(start=0, frames=50, system=dict(gaps=[0])),
                 dict(start=220, frames=566, system=dict(gaps=[0]), microphone=dict(gaps=[0])),
                 dict(start=800, frames=5, microphone=dict(gaps=[1])),
                 dict(start=810, frames=2, system=dict(gaps=[0, 1]), microphone=dict(gaps=[])),
                 dict(start=820, frames=3, system=dict(gaps=[1])),
                 dict(start=1006, frames=10, system=dict(gaps=[0]))]
        def read(origin):
            return compact.skipped_positions(cycles, parts, origin, 1056, points=points, tracks=tracks)
        rows = read(0)["xrun_distances"]
        self.assertEqual([(v["distance"], v["system"], v["microphone"], v["frames"]) for v in rows], [
            ("far", "flat", None, 4), ("far", "flat", "rise", 6),
            ("before_256", "flat", "rise", 128), ("before_128", "flat", "rise", 128),
            ("inside", "flat", "rise", 48), ("after_128", "flat", "rise", 128),
            ("after_256", "flat", "rise", 128),
            ("far", None, "possible", 5), ("far", "multiple", "no_gap", 2),
            ("far", "unknown", None, 3)])
        self.assertIsNone(read(None))
        self.assertNotIn("xrun_distances", read(500))
        cycles[-1]["sequence"] += 1
        self.assertNotIn("xrun_distances", read(0))

    def test_skip_totals_match_a_frame_by_frame_reference(self):
        from random import Random
        random = Random(20270102)
        for _ in range(100):
            # Schedule on the 48 kHz grid, then encode as nanoseconds.
            positions = [0]
            while positions[-1] < 500:
                positions.append(positions[-1]+random.choice((0, 7, 8, 9, 16)))
            lengths = [random.choice((7, 8, 12)) for _ in positions]
            samples = [dict(sequence=i, stamp=t*10**9//48000, duration=lengths[i])
                       for i, t in enumerate(positions)]
            skipped = {frame for i, t in enumerate(positions[:-1])
                       for frame in range(t+lengths[i], positions[i+1])}
            labels = [random.randrange(4) for _ in range(positions[-1])]
            parts = [dict(start=t, frames=1, **{name: {} for j, name in enumerate(compact.INPUTS)
                                               if mask & (1 << j)})
                     for t, mask in enumerate(labels) if mask]
            rows = compact.skipped_positions(samples, parts, 0, len(labels))["windows"]
            self.assertEqual(sum(r["frames"] for r in rows.values()), len(skipped))
            self.assertEqual(sum(r["missing"] for r in rows.values()), sum(bool(labels[i]) for i in skipped))
            self.assertEqual(sum(r["shared"] for r in rows.values()), sum(labels[i] == 3 for i in skipped))

    def test_mix_positions_round_to_half_open_sample_intervals(self):
        points = [(1_000_000, 1_000_001), (2_000_000, 2_000_001)]
        part = dict(start=0, frames=48, microphone=dict(gaps=[]))
        result = compact.mix_positions([part], 48, points)
        self.assertEqual(result["microphone"], dict(worker=dict(missing=48, shared=0)))
        self.assertEqual(result["system"], {})

    def test_shared_frames_match_both_waits_without_guessing_ownership(self):
        a = dict(before=144, after=432, wait_class="S", xrun_change="flat")
        b = dict(a, wait_class="L", xrun_change="possible")
        c = dict(a, after=576, wait_class="U", xrun_change="unknown")
        tracks = dict(system=dict(gaps=[a]), microphone=dict(gaps=[b, c]))
        ranges = [dict(frames=n, system=dict(gaps=s), microphone=dict(gaps=m))
                  for n, s, m in [(16, [0], [0]), (24, [0], [1]), (32, [0], [0]), (8, [], [0, 1])]]
        ranges.append(dict(frames=20, system=dict(gaps=[0])))
        first, second, last = compact.shared_losses(tracks, ranges)
        system = dict(wait="below", xruns="flat")
        self.assertEqual(first, dict(frames=48, same_ticks=True, system=system,
                                     microphone=dict(wait="reached", xruns="possible")))
        self.assertEqual(second, dict(frames=24, same_ticks=False, system=system,
                                      microphone=dict(wait="unavailable", xruns="unknown")))
        self.assertEqual(last, dict(frames=8, same_ticks=None, system=dict(wait="no_gap", xruns="unknown"),
                                    microphone=dict(wait="multiple", xruns="unknown")))
        self.assertEqual(compact.shared_losses(tracks, ranges[-1:]), [])

    def test_shared_waits_cover_only_the_matching_worker_distances(self):
        a = dict(before=144, after=432, wait_class="S", xrun_change="flat")
        b = dict(a, wait_class="L", xrun_change="rise")
        tracks = dict(system=dict(gaps=[a, b]), microphone=dict(gaps=[b]))
        points = ((0, 10**6), (21*10**6, 22*10**6))
        cycles = [dict(sequence=i, stamp=t*10**6, duration=48) for i, t in enumerate((9, 11, 12))]
        ranges = [dict(start=t, frames=n, system=dict(gaps=[i]), microphone=dict(gaps=[0]))
                  for t, n, i in ((0, 50, 0), (480, 80, 0), (900, 130, 1))]
        compact.mix_positions(ranges, 0, points)
        compact.skipped_positions(cycles, ranges, 0, 1056, points=points, tracks=tracks)
        first, second = compact.shared_losses(tracks, ranges)
        self.assertEqual(first["worker_distances"], dict(far=2, inside=48, after_128=32))
        self.assertEqual(second["worker_distances"], dict(far=108))
        self.assertEqual((first["system"]["wait"], second["system"]["wait"]), ("below", "reached"))
        ranges[0]["worker_distances"]["far"] += 1
        with self.assertRaises(ValueError):
            compact.shared_losses(tracks, ranges)
        cycles[-1]["sequence"] += 1
        compact.skipped_positions(cycles, ranges, 0, 1056, points=points, tracks=tracks)
        self.assertTrue(all("worker_distances" not in v for v in compact.shared_losses(tracks, ranges)))

    def test_shared_numbered_skip_preserves_distinct_clocks_and_bounds(self):
        history = [dict(sequence=i, stamp=t*3000000, duration=144, inputs=dict(node=0))
                   for i, t in enumerate([0, 1, 3, 4, 4, 6, 7])]
        a = dict(before=144, after=432, frames=144, wait_class="S",
                 source_coverage=("equal_gap", None, 0, 144, 16, 144))
        b = dict(a, before=576, after=864)
        edges = [a, b]
        compact.loss_phases("system", "node", history, history, edges, [])
        tracks = dict(system=dict(gaps=edges), microphone=dict(gaps=edges))
        ranges = [dict(frames=144, system=dict(gaps=s), microphone=dict(gaps=s)) for s in [[0], [1], [0, 1]]]
        first, second, last = compact.shared_losses(tracks, ranges)
        self.assertEqual(first["source"], dict(step="equal_gap", zero_spacing=None, zero_packets=0,
                                               skipped=144, absent=[16, 144], driver_progress="equal_gap"))
        self.assertEqual(first["driver"], dict(normal=0, repeated=0, rounded=0, short=0, wide=1, xruns=None))
        self.assertEqual(first["callbacks"], dict(system=None, microphone=None))
        self.assertIsNone(second["source"]["driver_progress"])
        self.assertNotIn("driver", second)
        self.assertNotIn("source", last)

    def test_shared_driver_steps_do_not_count_rounding_as_a_repeated_stamp(self):
        stamps = [0, 3_000_000, 6_000_000, 6_000_000, 6_000_001, 7_500_000, 12_000_000, 15_000_000]
        history = [dict(sequence=i, stamp=t, duration=144, inputs=dict(node=0), driver_xruns=i//2)
                   for i, t in enumerate(stamps)]
        edge = dict(before=144, after=576, frames=288, wait_class="S", callback=dict(period="reached"),
                    source_coverage=("equal_gap", None, 0, 288, 288, 288))
        compact.loss_phases("system", "node", history, history, [edge], [])
        mic = dict(edge, callback=dict(period="below"))
        tracks = dict(system=dict(gaps=[edge]), microphone=dict(gaps=[mic]))
        ranges = [dict(system=dict(gaps=[0]), microphone=dict(gaps=[0]), frames=128)]
        row, = compact.shared_losses(tracks, ranges)
        self.assertEqual(row["driver"], dict(normal=1, repeated=1, rounded=1, short=1, wide=1, xruns=3))
        self.assertEqual(row["callbacks"], dict(system="reached", microphone="below"))
        mic["unique_clock"] = False
        self.assertNotIn("driver", compact.shared_losses(tracks, ranges)[0])
        del history[3]["driver_xruns"]
        self.assertIsNone(compact.driver_steps(history, 1, 6).xruns)
        history[4]["driver_xruns"] = 0
        with self.assertRaisesRegex(ValueError, "driver counter reset"):
            compact.driver_steps(history, 1, 6)

    def test_wide_step_phases_use_each_endpoint_period_and_ignore_stale_fields(self):
        system, mic = compact.NODES
        history = [dict(stamp=9_000_000, duration=144), dict(stamp=18_000_000, duration=288)]
        history[0].update(driver_observation=dict(status="finished", signal=8_000_000, awake=9_000_000,
                                                 finish=12_000_000),
                          followers={system: dict(status="triggered", signal=15_000_000, awake=15_000_001,
                                                  finish=15_000_002),
                                     mic: dict(status="finished", signal=9_000_000, awake=8_000_000, finish=9_000_000)})
        history[1]["followers"] = {system: dict(status="awake", signal=21_000_000, awake=24_000_000,
                                                finish=24_000_001)}
        step, = compact.wide_steps(history, 0, 1)
        row = compact.wide_report(step)
        self.assertEqual(row["before"]["driver"], dict(status="finished", signal="early", awake="below", finish="one"))
        self.assertEqual(row["before"]["system"],
                         dict(status="triggered", signal="multiple", awake=None, finish=None))
        self.assertIsNone(row["before"]["microphone"]["awake"])
        self.assertIsNone(row["before"]["microphone"]["finish"])
        self.assertEqual(row["after"]["system"], dict(status="awake", signal="below", awake="one", finish=None))
        self.assertEqual(row["after"]["microphone"]["status"], "unknown")
        self.assertNotIn("9000000", str(row))

    def test_wide_steps_keep_order_against_repeats_and_both_workers(self):
        system, mic = compact.NODES
        history = [dict(sequence=i, stamp=t*3000000, duration=144, inputs={system: 0, mic: 0},
                        flags=2 if i in (3, 4) else 0)
                   for i, t in enumerate([0, 1, 3, 3, 6, 7, 7, 8, 9])]
        tracks, windows = {}, []
        for name, node in zip(("system", "microphone"), (system, mic)):
            edge = dict(before=144, after=1152, frames=864, packet_index=3, wait_class="S",
                        source_coverage=("unknown", None, 0, None, None, None))
            tracks[name] = dict(gaps=[edge], events={}, rejected=set(), packets=7)
            window = dict(gap=0, rejection_tick="same")
            compact.loss_phases(name, node, history, history, [edge], [], windows=[window])
            windows.append(window)
        ranges = [dict(system=dict(gaps=[0]), microphone=dict(gaps=[0]), frames=144)]
        row, = compact.shared_losses(tracks, ranges)
        self.assertEqual([r["step"] for r in row["repeated_driver"]], [1, 4])
        summary = [{k: v for k, v in step.items() if k not in ("before", "after")} for step in row["wide_steps"]]
        self.assertEqual(summary, [
            dict(step=0, frames=288, duration=144, recovery=(False, False)),
            dict(step=2, frames=432, duration=144, recovery=(True, True))])
        for window in windows:
            self.assertEqual(window["wide_steps"], row["wide_steps"])
        other = tracks["microphone"]["gaps"][0]
        other["wide_steps"] = other["wide_steps"][::-1]
        with self.assertRaisesRegex(ValueError, "wide driver"):
            compact.shared_losses(tracks, ranges)
        history[3]["sequence"] += 1
        for c in history[4:]:
            c["sequence"] += 1
        compact.loss_phases("microphone", mic, history, history, [other], [], windows=[window])
        self.assertIsNone(window["wide_steps"])
        self.assertNotIn("wide_steps", compact.shared_losses(tracks, ranges)[0])

    def test_repeated_driver_preserves_recovery_and_ignores_stale_wakes(self):
        system, mic = compact.NODES
        graph = {"Dummy-Driver": (5,), system: (6,), mic: (7,)}
        records = []
        for i, t in enumerate([0, 1, 2, 2, 2, 3, 4]):
            status = "triggered" if i == 2 else "finished"
            s = 6_000_000+10*max(3, i)
            records.extend([dict(type="info", count=i), dict(type="clock", id=5, rate="1/48000", cycle=t,
                            flags=2 if i == 3 else 0, duration=144, nsec=3_000_000*t),
                            dict(type="driver", id=5, status=status, signal=s, awake=s+1, finish=s+2),
                            dict(type="follower", id=6, name=system, xrun_count=0),
                            dict(type="follower", id=7, name=mic, xrun_count=0)])
        history = compact.observed_clocks(records, graph)["system"]
        first, second = compact.repeated_driver(history, 1, 5)
        self.assertEqual(first, (1, True, (False, True), ("triggered", "finished"), "same", None))
        self.assertEqual(second, (2, True, (True, False), ("finished", "finished"), "advanced", "advanced"))
        history[4].update(cycle=None, flags=None)
        history[4]["driver_observation"].update(finish=0, signal=1)
        last = compact.repeated_driver(history, 1, 5)[1]
        self.assertEqual(last, (2, None, (True, None), ("finished", "finished"), "earlier", None))
        history[3]["driver_observation"].update(signal=10**12)
        self.assertIsNone(compact.repeated_driver(history, 1, 5)[1].signal)

    def test_follow_only_original_signal_until_packet_return(self):
        name = compact.NODES[0]
        history = []
        for i, t in enumerate([0, 1, 1, 1, 2, 3, 4]):
            row = dict(status="triggered", signal=3000001, awake=6000001, finish=6000010)
            history.append(dict(sequence=i, stamp=3000000*t, duration=144, followers={name: row}))
        rows = [c["followers"][name] for c in history]
        rows[4]["status"] = "awake"
        rows[5]["status"] = "finished"

        def follow(last=5):
            first, second = compact.repeated_driver(history, 0, last, node=name)
            self.assertIsNone(first.completion)
            return second.completion

        self.assertEqual(follow(), ("finished", 2, "reached", "below", "reached"))
        self.assertEqual(follow(4), ("pending", 1, None, None, None))
        rows[5]["finish"] = 6000000
        self.assertEqual(follow().state, "unavailable")
        rows[5].update(finish=9000000, awake=6000000)
        self.assertEqual(follow(), ("finished", 2, "below", "reached", "reached"))
        for signal, state in [(3000002, "advanced"), (3000000, "earlier"), (0, "unavailable")]:
            rows[4]["signal"] = signal
            self.assertEqual(follow(), (state, 1, None, None, None))
        history[4]["followers"].clear()
        self.assertEqual(follow().state, "unavailable")
        rows[3]["status"] = "not-triggered"
        self.assertEqual(follow(), ("unavailable", 0, None, None, None))

    def test_recovery_links_distinct_followers_and_packet_decisions(self):
        system, mic = compact.NODES
        history = []
        for i, t in enumerate([0, 1, 2, 2, 2, 3, 4]):
            signal = 6_000_000 + i*10
            a = dict(status="triggered" if i == 2 else "finished",
                     signal=signal, awake=signal+1, finish=signal+2)
            b = dict(status="finished", signal=6_000_004, awake=6_000_005, finish=6_000_006)
            history.append(dict(sequence=i, stamp=t*3_000_000, duration=144, inputs={system: 0, mic: 0},
                                followers={system: a, mic: b}))
        a = dict(before=144, after=432, frames=144, packet_index=8, wait_class="S")
        b = dict(a, packet_index=9)
        a["source_coverage"] = ("equal_gap", None, 0, 144, 144, 144)
        tracks = dict(system=dict(gaps=[a], events={9: {}}, rejected={9}, packets=11),
                      microphone=dict(gaps=[b], events={}, rejected=set(), packets=10))
        ranges = [dict(system=dict(gaps=[0]), microphone=dict(gaps=[0]), frames=144)]
        window = dict(gap=0, rejection_tick="unknown")
        compact.loss_phases("system", system, history, history, [a], ranges, windows=[window])
        compact.loss_phases("microphone", mic, history, history, [b], ranges)
        row, = compact.shared_losses(tracks, ranges)
        self.assertEqual(row["repeated_driver"], window["repeated_driver"])
        info = row["followers"]["system"]
        self.assertEqual(info["packets"], ("accepted", "repeat"))
        self.assertEqual(info["observations"], window["follower"])
        self.assertEqual([r["awake"] for r in window["follower"]], [None, "advanced"])
        self.assertEqual([r["signal"] for r in window["follower"]], ["advanced", "advanced"])
        peer = row["followers"]["microphone"]
        self.assertEqual(peer["packets"], ("accepted", "end"))
        self.assertEqual([r["awake"] for r in peer["observations"]], ["same", "same"])
        self.assertEqual(peer["observations"][-1]["completion"],
                         dict(state="finished", steps=0, wake="below", service="below", total="below"))
        self.assertNotIn("600000", str(row))
        tracks["system"]["events"] = {}
        self.assertEqual(compact.recovery_packets(tracks["system"], a), ("accepted", "rejected"))
        tracks["system"]["events"] = None
        self.assertIsNone(compact.recovery_packets(tracks["system"], a))
        b["repeated_driver"] = ()
        with self.assertRaisesRegex(ValueError, "inconsistent repeated driver"):
            compact.shared_losses(tracks, ranges)

    def test_trigger_spacing_uses_the_same_route_and_nominal_period(self):
        cycles = [dict(stamp=t*3000000, duration=144, flags=0, followers={}) for t in (1, 1, 1, 4)]
        cycles[1]["flags"] = 2
        cycles[2]["followers"]["mic"] = dict(status="triggered", signal=9000000)
        cycles[3]["followers"]["mic"] = dict(status="awake", signal=9999999, awake=10000000)

        def timing():
            return compact.trigger_spacing(cycles, 0, 2, "mic")

        self.assertEqual(timing(), dict(recovery=True, step_frames=432, duration=144,
                                        offset="multiple", interval="below"))
        self.assertIsNone(compact.trigger_spacing(cycles, 0, 2, "system")["interval"])
        for delta, expected in [(-1, "earlier"), (0, "same"), (2999999, "below"),
                                (3000000, "one"), (6000000, "multiple")]:
            cycles[3]["followers"]["mic"]["signal"] = 9000000+delta
            self.assertEqual(timing()["interval"], expected)
        cycles[3]["followers"]["mic"]["status"] = "not-triggered"
        self.assertIsNone(timing()["interval"])
        cycles[1]["flags"] = None
        self.assertIsNone(timing()["recovery"])
        cycles[1]["flags"] = 0
        self.assertFalse(timing()["recovery"])
        cycles[2]["followers"]["mic"]["signal"] = 1
        self.assertEqual(timing()["offset"], "early")

    def test_schedule_repeats_include_groups_without_gaps_and_without_owned_loss(self):
        from collections import Counter, defaultdict
        cycles = [dict(sequence=i, stamp=t*3000000, duration=144, inputs=dict(node=0))
                  for i, t in enumerate([0, 1, 2, 2, 2, 3, 4, 5, 5, 6, 7, 7, 8, 9, 9])]
        # A different nanosecond value in the same tick is not another exact repeat.
        cycles[6]["stamp"] = cycles[5]["stamp"]+1
        by_frame = defaultdict(list)
        for i, c in enumerate(cycles):
            by_frame[compact.ticks(c["stamp"])].append(i)

        def census(*edges):
            counts = [int(i >= 4) for i in range(len(cycles))]
            return compact.schedule_repeats(cycles, by_frame, edges, counts, Counter({0: 144}), Counter({0: 8}), "node")

        def gap(a, b):
            return dict(before=a*144, after=b*144, wait_class="S")

        first, second, third, last = census(gap(1, 6), gap(6, 8))
        self.assertEqual([r["observations"] for r in (first, second, third, last)], [3, 2, 2, 2])
        self.assertNotIn("triggers", last)
        self.assertEqual(first.pop("triggers"), dict(recovery=None, step_frames=144, duration=144,
                                                     offset=None, interval=None))
        self.assertEqual(first, dict(start=2, observations=3, flanked=True, xruns=1, relation="inside",
                                     gap=0, wait="below", loss="shared"))
        self.assertEqual(second["gap"], 0)
        self.assertEqual(third["loss"], "none")
        self.assertEqual(last["relation"], "none")
        self.assertFalse(last["flanked"])
        self.assertEqual(census(gap(1, 2))[0]["relation"], "endpoint")
        self.assertEqual(census(gap(1, 3))[0]["relation"], "unresolved")
        self.assertEqual(census(gap(1, 6), gap(2, 6))[1]["relation"], "multiple")
        for cycle in cycles[3:]:
            cycle["sequence"] += 1
        broken = census(gap(1, 6))[0]
        self.assertFalse(broken["flanked"])
        self.assertNotIn("triggers", broken)
        self.assertEqual(broken["relation"], "unresolved")

    def test_common_loss_counts_stop_at_return_and_keep_endpoint_uncertainty(self):
        history = [dict(sequence=i, stamp=t*3000000, duration=144, inputs=dict(node=c))
                   for i, (t, c) in enumerate(zip([0, 1, 1, 2, 3, 4, 5], [0, 0, 1, 1, 1, 2, 2]))]
        edges = [dict(before=i*144, after=j*144) for i, j in ((0, 1), (1, 3), (2, 3), (2, 4))]
        compact.loss_phases("system", "node", history, history[2:5], edges, [])
        self.assertEqual([edge["xrun_change"] for edge in edges], ["unknown", "possible", "flat", "rise"])
        history[-1]["inputs"]["node"] = 1
        with self.assertRaisesRegex(ValueError, "counter reset"):
            compact.loss_phases("system", "node", history, history[2:5], edges, [])

    def test_link_rejected_packet_to_all_matching_groups_without_selecting_an_endpoint(self):
        cycles = [dict(sequence=i, stamp=t, duration=144, inputs=dict(node=0))
                  for i, t in enumerate([0, 3000000, 3000000, 6000000, 6000000, 6000001, 6000001,
                                         9000000, 9000000, 12000000])]
        edges = [dict(packet_index=3, before=144, after=288, wait_class="S"),
                 dict(packet_index=5, before=288, after=576, wait_class="S")]
        event = dict(gap=0, cycle=288, intact=True, prior=144, repeated=0,
                     dispatch=None, channels={}, alignment={})

        def check(events, packets=7):
            return compact.compare("system", "node", cycles, edges, packets, [], events)

        data = check({4: event, 6: dict(event, gap=1, cycle=432)})
        prior, a, b, rejected = data["schedule_repeats"]
        self.assertEqual(prior["deliveries"], [dict(packet=2, gap=0, role="prior")])
        for row in (a, b):
            self.assertEqual(row["relation"], "multiple")
            self.assertEqual((row["observations"], row["tick_observations"]), (2, 4))
            self.assertEqual(row["deliveries"], [dict(packet=3, gap=0, role="return"),
                                                 dict(packet=4, gap=0, role="rejected"),
                                                 dict(packet=4, gap=1, role="prior")])
        self.assertEqual(rejected["deliveries"], [dict(packet=6, gap=1, role="rejected")])
        self.assertEqual(data["repeat_windows"][0]["deliveries"],
                         dict(packet=4, return_step=144, rejected_step=0, observations=[2, 4, 4]))
        self.assertEqual(data["repeat_windows"][1]["deliveries"],
                         dict(packet=6, return_step=288, rejected_step=-144, observations=[4, 1, 2]))
        self.assertIsNone(data["repeat_windows"][0]["during"])
        self.assertEqual(data["repeat_windows"][0]["rejection_tick"], "unknown")
        self.assertNotIn("6000000", str(data))
        for events in (None, {}):
            self.assertTrue(all("deliveries" not in r for r in check(events)["schedule_repeats"]))
        with self.assertRaisesRegex(ValueError, "different delivery"):
            check({6: dict(event, gap=1)}, packets=6)

    def test_duplicate_clock_does_not_pick_a_rejection_cycle(self):
        self.assertEqual(compact.rejection_tick((0, 1), [2, 3]), "ambiguous")
        self.assertEqual(compact.rejection_tick("ambiguous", [2]), "unknown")
        self.assertEqual(compact.rejection_tick((0, 1), [3]), "later")

    def test_profiler_failure_retains_audio_and_decoding_checks(self):
        for bad in (dict(compact_gap_tail=True), dict(no_profiler=True), dict(player_frames=None),
                    dict(server_pause_ms=10), dict(packet_clocks_only=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, compact_xruns=True, **(dict(player_frames=128) | bad))
        report = dict(input_sizes={}, capture={})
        with (patch("compact_gaps.summarize", return_value=({"system": {}}, {"cycle": 123}, [])),
              patch.object(compact, "analyze", side_effect=ValueError("bad profile")),
              patch.object(hd, "verify_files", return_value=[1]), patch.object(hd, "capture_schedule"),
              self.assertRaisesRegex(ValueError, "bad profile")):
            hd.finish_ordinary(report, None, (0, 1), packet_text="", compact=True, profile=(None, {}))
        self.assertTrue(report["profiler"])
        self.assertEqual(report["stage"], "compact profiler")
        self.assertEqual(report["compact_gaps"], {"system": {}})
        self.assertNotIn("cycle", str(report))
        self.assertEqual(report["files"], [1])
        self.assertIn("capture_schedule", report)
