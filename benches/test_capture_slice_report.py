"""Keep observation-window xrun counts separate from whole-recording losses."""
from unittest import TestCase

from capture_slice_report import compare
from test_full_hd_one_packet_report import trial


def take(short, outside=False):
    t = trial()
    mode = "short" if short else "inherited"
    t.update(capture_slice=dict(mode=mode, baseline_ns=2100000, active_ns=500000 if short else 2100000),
             worker=dict(xruns=[0, 0], cycles=21375, periods=[dict(frames=128, cycles=21375)],
                         period_changes=0, span_us=57000000, cpu_us=570000, wait_us=0 if short else 57000),
             paired_workers=dict(sampler=dict(cpu_ns=1000, delay_us=1000)),
             priority=dict(encoder_policy="other", encoder_nice=0, capture_nice=0, frames=1710, cpu_ns=9000),
             extra_encoder=True, extra_encoder_fps=30, external="allowed=4 encoded=1710 load_us=9",
             first_input="system", quantum=None, player_request="128/48000",
             requests={"ruststudio-system": "960/48000", "ruststudio-mic": "960/48000"},
             input_sizes={k: dict(min_frames=128, max_frames=128, size_changes=0) for k in t["cycles"]},
             aac_cuts=dict(edited=True, cuts=[dict(file=k) for k in range(2, 8)]),
             files=[dict(video_packets=v) for v in [300]*6+[1]], cgroup=dict(quota_us=None))
    n = 128 if outside else 0
    t["capture"].update(frames=1800, system=n, microphone=n, both=n, missing=n,
                        encoder=dict(over_budget=1), drops=0, late_slots=0, repeats=0)
    for track in t["cycles"].values():
        track["worker_xruns"] = 0
        if outside:
            gap = track["gaps"][0]
            gap["returning"] = 4
            for edge in gap["return_window"].values():
                edge["in_worker"] = False
        else:
            track["gaps"].clear()
    if outside:
        t["one_packet"][0]["matched"] = False
    else:
        t.update(aac_losses=[], one_packet=[])
    return t


class SliceSummary(TestCase):
    def setUp(self):
        self.rows = [take(False, True), take(True), take(True), take(False)]

    def test_orders_scope_wait_denominator_and_overlap(self):
        for rows in (self.rows, self.rows[2:]+self.rows[:2]):
            data = compare(rows)
            self.assertEqual(data["inherited"]["missing"], 128)
            self.assertEqual(data["inherited"]["return_outside"], 128)
            self.assertEqual(data["inherited"]["system_xruns"], 0)
            self.assertEqual(data["inherited"]["wait_ms_per_second"], 1)
            self.assertEqual(data["short"]["wait_ms_per_second"], 0)
            self.assertEqual(data["short"]["cpu_ms_per_second"], 10)
            self.assertEqual(data["short"]["missing"], 0)

    def ordinary_rows(self):
        for row in self.rows:
            for key in ("worker", "paired_workers", "cycles", "aac_cuts", "one_packet", "aac_losses"):
                del row[key]
            row.update(profiler=False, gap_trace=False,
                       capture_schedule=dict(inner_ns=57_000_000_000, outer_ns=57_000_001_000,
                                             cpu_ns=570_000_000, wait_ns=0, slices=300))
        return self.rows

    def test_flat_shared_frames_keep_source_driver_and_callback_evidence_separate(self):
        from capture_slice_report import flat_evidence

        steps = dict(normal=2, wide=1, repeated=1, rounded=0, short=0, xruns=None)
        callbacks = dict(system="below", microphone="reached")
        row = dict(same_ticks=True, driver=steps, callbacks=callbacks)
        self.assertEqual(flat_evidence(row), dict(driver="repeat_wide", callbacks="one",
                                                   driver_xruns="unknown", source="unknown"))
        steps.update(repeated=0, xruns=1)
        callbacks.update(system="uncertain")
        self.assertEqual(flat_evidence(row)["driver"], "wide")
        self.assertEqual(flat_evidence(row)["driver_xruns"], "rise")
        self.assertEqual(flat_evidence(row)["callbacks"], "unknown")
        for skip, bounds, state in ((None, None, "unknown"), (0, [0, 0], "continuous"),
                                    (128, [0, 0], "covered"), (128, [0, 128], "possible"),
                                    (256, [1, 128], "absent")):
            source = dict(skipped=skip, absent=bounds)
            self.assertEqual(flat_evidence(dict(source=source))["source"], state)
        for bad in (dict(same_ticks=False), dict(driver=None), dict(callbacks=None),
                    dict(driver=dict(steps, wide=-1)), dict(driver=dict(steps, xruns=True)),
                    dict(callbacks=dict(callbacks, system="wrong")),
                    dict(source=dict(skipped=1, absent=[0, 2])), dict(source=dict(skipped=1, absent=None)),
                    dict(source=dict(skipped=True, absent=[0, 1]))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                flat_evidence({**row, **bad})

    def test_flat_order_distinguishes_repeated_timestamps_from_rejected_packets(self):
        from capture_slice_report import recovery_order
        from copy import deepcopy
        followers = {key: dict(observations=[dict(step=2)], packets=["accepted", "accepted"])
                     for key in ("system", "microphone")}
        row = dict(driver=dict(normal=3, wide=1, repeated=1, rounded=0, short=0, xruns=0),
                   repeated_driver=[dict(step=2)], wide_steps=[dict(step=3, frames=256, duration=128)],
                   followers=followers)
        self.assertEqual(recovery_order(row), ("next_wide", "accepted"))
        self.assertEqual(recovery_order({}), ("unknown", "unknown"))
        for i, order in ((0, "prior_wide"), (3, "next_wide"), (4, "later_wide")):
            row["wide_steps"][0]["step"] = i
            for state in ("repeat", "rejected", "end", "unknown"):
                followers["system"]["packets"] = None if state == "unknown" else ["accepted", state]
                self.assertEqual(recovery_order(row), (order, state))
        followers["microphone"]["packets"] = ("accepted", "repeat")
        row["wide_steps"].insert(0, dict(step=1, frames=384, duration=128))
        row["driver"].update(wide=2, normal=2)
        self.assertEqual(recovery_order(row), ("mixed", "repeat"))
        for key, value in (("step", 1), ("step", 2), ("step", 5), ("step", False),
                           ("frames", 128), ("duration", 0)):
            copy = deepcopy(row)
            copy["wide_steps"][1][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                recovery_order(copy)
        for bad in (dict(packets=["end", "accepted"]), dict(packets=["accepted"]),
                    dict(observations=[]), dict(observations=[dict(step=0)])):
            copy = deepcopy(row)
            copy["followers"]["microphone"].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                recovery_order(copy)

    def test_wide_recovery_uses_shared_endpoint_flags_and_own_periods(self):
        from capture_slice_report import wide_recovery
        from copy import deepcopy
        done = dict(status="finished", signal="below", awake="below", finish="below")
        nodes = {k: done.copy() for k in ("driver", "system", "microphone")}
        wide = dict(step=0, recovery=[False, True], before=nodes, after=deepcopy(nodes))
        repeat = dict(step=1, recovery=(True, False), status=("finished", "triggered"))
        row = dict(wide_steps=[wide], repeated_driver=[repeat],
                   followers={name: dict(observations=[dict(status=("finished", "awake"))])
                              for name in ("system", "microphone")})
        self.assertEqual(wide_recovery(row), dict(spacing="adjacent", recovery="enters_exits",
                                                  adjacent_cycle="unknown", before="all_below", after="all_below"))
        nodes["microphone"]["finish"] = "multiple"
        self.assertEqual(wide_recovery(row)["before"], "mixed")
        for key in ("before", "after"):
            for bad in (dict(status="awake"), dict(status="other"), dict(signal="one", awake="below"),
                        dict(awake=None), dict(finish=None), dict(signal=False)):
                sample = deepcopy(row)
                sample["wide_steps"][0][key]["system"].update(bad)
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    wide_recovery(sample)
        for flags in ((False, False), (True, 0), (), None):
            repeat["recovery"] = flags
            with self.assertRaises(ValueError):
                wide_recovery(row)
        repeat.update(step=2, recovery=[None, False])
        self.assertEqual(wide_recovery(row)["spacing"], "one")
        self.assertEqual(wide_recovery(row)["recovery"], "unknown")
        repeat.update(step=4, recovery=[False, False])
        self.assertEqual(wide_recovery(row)["spacing"], "several")
        self.assertEqual(wide_recovery(row)["recovery"], "other")
        del wide["before"]
        with self.assertRaises(ValueError):
            wide_recovery(row)
        del wide["after"]
        self.assertEqual(wide_recovery(row)["before"], "unknown")

    def test_adjacent_recovery_agrees_on_each_nodes_status_and_driver_cycle(self):
        from capture_slice_report import wide_recovery
        from copy import deepcopy
        idle = dict(status="not-triggered", signal=None, awake=None, finish=None)
        nodes = dict(driver=dict(idle, status="triggered", signal="early"), system=idle, microphone=idle)
        wide = dict(step=1, recovery=[False, False], before=nodes, after=nodes)
        repeat = dict(step=2, recovery=[False, True], same_cycle=True, status=["triggered", "finished"])
        row = dict(wide_steps=[wide], repeated_driver=[repeat],
                   followers={name: dict(observations=[dict(status=["not-triggered", "triggered"])])
                              for name in ("system", "microphone")})
        self.assertEqual(wide_recovery(row)["recovery"], "enters_on_repeat")
        for same, expected in ((True, "same"), (False, "different"), (None, "unknown")):
            repeat["same_cycle"] = same
            self.assertEqual(wide_recovery(row)["adjacent_cycle"], expected)
        for name in ("driver", "system", "microphone"):
            sample = deepcopy(row)
            item = (sample["repeated_driver"][0] if name == "driver"
                    else sample["followers"][name]["observations"][0])
            item["status"][0] = "awake"
            with self.subTest(name=name), self.assertRaises(ValueError):
                wide_recovery(sample)
        repeat["same_cycle"] = 1
        with self.assertRaises(ValueError):
            wide_recovery(row)
        repeat["step"] += 1
        self.assertNotIn("adjacent_cycle", wide_recovery(row))
        self.assertEqual(wide_recovery(row)["recovery"], "other")

    def test_compact_positions_keep_shared_ambiguous_and_boundary_frames(self):
        from copy import deepcopy
        from capture_slice_report import compact_positions

        def track(n):
            positions = dict(worker=dict(missing=n, shared=30), boundary=dict(missing=1, shared=1))
            return dict(observed=dict(mix_positions=positions))

        def group(size, left, right):
            return dict(frames=size, system=dict(xruns=left), microphone=dict(xruns=right),
                        mix_positions=dict(worker=size))

        groups = [group(5, "flat", "flat"), group(10, "unknown", "rise"), group(16, "possible", "flat")]
        groups[-1]["mix_positions"] = dict(worker=15, boundary=1)
        groups[0]["source"] = dict(skipped=128, absent=[12, 128])
        take = dict(capture=dict(system=32, microphone=33, both=31, missing=34), compact_shared=groups,
                    compact_xruns=dict(system=track(31), microphone=track(32)))
        result = compact_positions(take)
        self.assertEqual(result["missing_worker"], 33)
        self.assertEqual(result["shared_boundary"], 1)
        self.assertEqual(result["flat_source_absent"], 5)
        self.assertEqual(result["flat_driver_unknown"], 5)
        self.assertEqual(result["flat_order_unknown"], 5)
        self.assertEqual(result["flat_packets_unknown"], 5)
        self.assertNotIn("flat_source_unknown", result)
        self.assertEqual([result["shared_worker_gap_"+k] for k in ("flat", "rise", "uncertain")], [5, 10, 15])
        for bad in ({"worker": 14, "boundary": 2}, {"worker": 16, "boundary": -1},
                    {"unanchored": 15, "boundary": 1}, {"other": 15, "boundary": 1},
                    {"worker": True, "boundary": 15}, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                copy = deepcopy(take)
                copy["compact_shared"][-1]["mix_positions"] = bad
                compact_positions(copy)
        del groups[-1]["mix_positions"]
        with self.assertRaises(ValueError):
            compact_positions(take)

    def test_nearest_skip_partition_checks_unions_and_individual_inputs(self):
        from capture_slice_report import distance_counts
        from copy import deepcopy

        def track(n):
            return dict(observed=dict(mix_positions=dict(worker=dict(missing=n))))
        positions = dict(missing_worker=12, shared_worker=7)
        case = dict(compact_xruns=dict(system=track(8), microphone=track(11)))
        unavailable = dict(skip_unmeasured=1, skip_unclassified=12)
        self.assertEqual(distance_counts(case, positions), unavailable)
        inside = dict(shared=6, system=1, microphone=2)
        after = dict(shared=1, system=0, microphone=2)
        window = dict(count=2, frames=16, missing=9, shared=6, with_loss=1, with_shared=1)
        case["compact_skips"] = dict(windows=dict(repeat=window), outside=0, disconnected=0,
                                     distances=dict(inside=inside, after_128=after))
        result = distance_counts(case, positions)
        self.assertEqual(result["skip_missing_after_128"], 3)
        self.assertEqual(result["skip_shared_inside"], 6)
        self.assertEqual(result["skip_intervals"], 2)
        for key, bad in (("inside", dict(shared=6, system=0, microphone=3)),
                         ("after_128", dict(after, shared=True)), ("other", after)):
            altered = deepcopy(case)
            altered["compact_skips"]["distances"][key] = bad
            with self.assertRaises(ValueError):
                distance_counts(altered, positions)
        for key, value in (("shared", 5), ("with_loss", 3), ("count", True), ("missing", 10)):
            altered = deepcopy(case)
            altered["compact_skips"]["windows"]["repeat"][key] = value
            with self.assertRaises(ValueError):
                distance_counts(altered, positions)
        case["compact_skips"]["outside"] = 1
        with self.assertRaises(ValueError):
            distance_counts(case, positions)
        case["compact_skips"]["distances"] = None
        self.assertEqual(distance_counts(case, positions), unavailable)
        case["compact_skips"] = dict(windows={}, outside=0, disconnected=0,
                                     distances=dict(no_skip=dict(shared=7, system=1, microphone=4)))
        self.assertEqual(distance_counts(case, positions)["skip_missing_no_skip"], 12)

    def test_distance_counters_validate_both_owner_states_and_each_channel(self):
        from capture_slice_report import distance_counts
        from copy import deepcopy

        def track(n):
            return dict(observed=dict(mix_positions=dict(worker=dict(missing=n))))
        def row(a, b, n):
            return dict(distance="far", frames=n, system=a, microphone=b)
        def endpoint(s):
            if s in ("multiple", "no_gap"):
                return dict(wait=s, xruns="unknown")
            return dict(wait="below", xruns=s)
        items = [row("possible", "rise", 3), row("rise", "rise", 2), row("multiple", "no_gap", 1),
                 row("flat", "flat", 4), row(None, "unknown", 1), row("flat", None, 2)]
        shared = [dict(system=endpoint(v["system"]), microphone=endpoint(v["microphone"]),
                       mix_positions=dict(worker=v["frames"])) for v in items[:4]]
        window = dict(count=1, frames=128, missing=0, shared=0, with_loss=0, with_shared=0)
        skips = dict(windows=dict(other=window), outside=0, disconnected=0, xrun_distances=items,
                     distances=dict(far=dict(shared=10, system=2, microphone=1)))
        case = dict(compact_shared=shared, compact_skips=skips,
                    compact_xruns=dict(system=track(12), microphone=track(11)))
        positions = dict(missing_worker=13, shared_worker=10)
        result = distance_counts(case, positions)
        with self.assertRaisesRegex(ValueError, "worker positions"):
            distance_counts(case, {})
        self.assertEqual(result["distance_xrun_far_shared_both_rise"], 2)
        self.assertEqual(result["distance_xrun_far_shared_microphone_rise"], 3)
        self.assertEqual(result["distance_xrun_far_shared_uncertain"], 1)
        self.assertEqual(result["distance_xrun_far_shared_flat"], 4)
        self.assertEqual(result["distance_xrun_far_microphone_unknown"], 1)
        self.assertEqual(result["distance_xrun_far_system_flat"], 2)
        for bad in (dict(system="flat"), dict(system=None, microphone=None), dict(distance="inside"),
                    dict(system="other"), dict(frames=True), dict(frames=0), dict(extra=0)):
            changed = deepcopy(case)
            changed["compact_skips"]["xrun_distances"][0].update(bad)
            with self.assertRaises(ValueError):
                distance_counts(changed, positions)
        for invalid in (items[:-1], items+[items[0]], None, {}):
            skips["xrun_distances"] = invalid
            with self.assertRaises(ValueError):
                distance_counts(case, positions)
        skips.update(distances=None, disconnected=1, xrun_distances=[])
        with self.assertRaises(ValueError):
            distance_counts(case, positions)

    def test_distant_wake_counts_keep_unmeasured_and_unconfirmed_positions(self):
        from capture_slice_report import distance_xruns

        def side(delay, phase):
            return dict(wait="below", xruns="rise", return_wake=dict(driver_to_callback=delay, follower=phase))

        s, m = side("below", "inside"), side("reached", "inside")
        group = dict(same_ticks=True, mix_positions=dict(worker=5), worker_distances=dict(far=5),
                     system=s, microphone=m)
        item = dict(distance="far", frames=5, system="rise", microphone="rise")
        def read():
            return distance_xruns(dict(compact_shared=[group], compact_skips=dict(xrun_distances=[item])),
                                  dict(far=dict(system=0, microphone=0, shared=5)))
        self.assertEqual(read()["far_wake_below_reached"], 5)
        self.assertEqual(read()["far_system_execution_inside"], 5)
        group["same_ticks"] = False
        self.assertEqual(read()["far_wake_different_ticks"], 5)
        group["same_ticks"] = True
        group["microphone"] = side("below", "after")
        self.assertEqual(read()["far_wake_unconfirmed_execution"], 5)
        group["microphone"] = side("no_callback", None)
        self.assertEqual(read()["far_wake_unresolved"], 5)
        self.assertEqual(read()["far_microphone_delay_no_callback"], 5)
        for invalid in (side("recovery", "inside"), side("unknown", None), side("below", None),
                        side("below", "invalid"), dict(wait="below", xruns="rise")):
            group["microphone"] = invalid
            with self.assertRaises(ValueError):
                read()
        del s["return_wake"]
        self.assertEqual(read()["far_wake_legacy"], 5)
        group["microphone"]["wait"] = "reached"
        self.assertFalse(any(k.startswith("far_wake_") for k in read()))

    def test_gap_start_preserves_independent_phases_and_rejects_partial_inventory(self):
        from capture_slice_report import distance_xruns

        def side(driver, source):
            return dict(wait="below", xruns="rise", return_wake=dict(driver_to_callback="below", follower="unavailable"),
                        wake_follow=dict(status="triggered", next_state="changed"),
                        prior_activation=dict(state="pending", phase=None, retained=None),
                        next_signal=dict(driver="dequeued_before", input="callback_at_or_after"),
                        gap_start=dict(driver=driver, input=source))
        a = side("before_poll", "in_wait")
        b = side("uncertain", "same")
        row = dict(system=a, microphone=b, same_ticks=True, mix_positions=dict(worker=6), worker_distances=dict(far=6))
        item = dict(system="rise", microphone="rise", distance="far", frames=6)

        def read():
            return distance_xruns(dict(compact_shared=[row], compact_skips=dict(xrun_distances=[item])),
                                  dict(far=dict(system=0, microphone=0, shared=6)))

        values = read()
        self.assertEqual(values["far_start_driver_before_poll__uncertain"], 6)
        self.assertEqual(values["far_start_input_in_wait__same"], 6)
        a["gap_start"] = dict(driver="no_timing", input="no_timing")
        self.assertEqual(read()["far_start_driver_no_timing__uncertain"], 6)
        for bad in (dict(driver="in_poll"), dict(driver="unmatched", input="unmatched"),
                    dict(driver="before_poll", input="unavailable"), dict(driver="late", input="same")):
            a["gap_start"] = bad
            with self.assertRaises(ValueError):
                read()
        del a["gap_start"]
        with self.assertRaises(ValueError):
            read()
        del b["gap_start"]
        self.assertEqual(read()["far_start_legacy"], 6)

    def test_no_skip_keeps_both_wait_classes_separate_from_distant_skips(self):
        from capture_slice_report import distance_xruns

        def side(wait, source):
            return dict(wait=wait, xruns="rise", return_wake=dict(driver_to_callback="below", follower="unavailable"),
                        wake_follow=dict(status="triggered", next_state="changed"),
                        prior_activation=dict(state="pending", phase=None, retained=None),
                        next_signal=dict(driver="dequeued_before", input="callback_at_or_after"),
                        gap_start=dict(driver="in_wait", input=source))

        groups = [("below", "below", 128), ("reached", "reached", 256),
                  ("reached", "below", 64), ("below", "unavailable", 32)]
        rows = [dict(system=side(a, "before_dispatch"), microphone=side(b, "same"),
                     mix_positions=dict(worker=n), worker_distances=dict(no_skip=n)) for a, b, n in groups]
        item = dict(system="rise", microphone="rise", distance="no_skip", frames=480)
        take = dict(compact_shared=rows, compact_skips=dict(xrun_distances=[item]))
        values = distance_xruns(take, dict(no_skip=dict(system=0, microphone=0, shared=480)))
        for a, b, n in groups:
            self.assertEqual(values[f"no_skip_{a}_{b}_start_driver_in_wait__in_wait"], n)
            self.assertEqual(values[f"no_skip_{a}_{b}_start_input_before_dispatch__same"], n)
        self.assertFalse(any(key.startswith("far_") for key in values))
        self.assertEqual(values["no_skip_below_below_remaining_legacy_legacy"], 128)
        for row in rows:
            row["system"]["gap_start"]["wait_remaining"] = "uncertain"
            row["microphone"]["gap_start"]["wait_remaining"] = "reached"

        def read():
            return distance_xruns(take, dict(no_skip=dict(system=0, microphone=0, shared=480)))

        self.assertEqual(read()["no_skip_below_below_remaining_uncertain_reached"], 128)
        first = rows[0]["system"]["gap_start"]
        first["driver"] = "before_wait"
        with self.assertRaises(ValueError):
            read()
        first["wait_remaining"] = None
        self.assertFalse(any(k.startswith("no_skip_below_below_remaining") for k in read()))
        first["driver"] = "in_wait"
        for bad in (None, "before", True):
            first["wait_remaining"] = bad
            with self.assertRaises(ValueError):
                read()
        del first["wait_remaining"]
        with self.assertRaisesRegex(ValueError, "partial"):
            read()

    def test_pending_signals_group_driver_and_input_separately_and_preserve_denominators(self):
        from capture_slice_report import distance_xruns
        def side(driver, source):
            return dict(wait="below", xruns="rise", return_wake=dict(driver_to_callback="below", follower="unavailable"),
                        wake_follow=dict(status="triggered", next_state="changed"),
                        prior_activation=dict(state="pending", phase=None, retained=None),
                        next_signal=dict(driver=driver, input=source))
        a = side("during_transfer", "dequeued_before")
        b = side("callback_at_or_after", "uncertain")
        row = dict(system=a, microphone=b, same_ticks=True, mix_positions=dict(worker=6), worker_distances=dict(far=6))
        item = dict(system="rise", microphone="rise", distance="far", frames=6)
        def read():
            return distance_xruns(dict(compact_shared=[row], compact_skips=dict(xrun_distances=[item])),
                                  dict(far=dict(system=0, microphone=0, shared=6)))
        values = read()
        self.assertEqual(values["far_next_pending"], 6)
        self.assertEqual(values["pending_driver_during_transfer_callback_at_or_after"], 6)
        self.assertEqual(values["pending_input_dequeued_before_uncertain"], 6)
        self.assertEqual(values["far_wake_unconfirmed_execution"], 6)
        b["next_signal"]["driver"] = "no_signal"
        self.assertEqual(read()["pending_driver_unmeasured"], 6)
        a["wake_follow"]["status"] = "awake"
        self.assertEqual(read()["far_next_other"], 6)
        del b["next_signal"]
        with self.assertRaises(ValueError):
            read()
        del a["next_signal"]
        self.assertEqual(read()["far_next_legacy"], 6)

    def test_prior_activation_never_substitutes_for_current_execution(self):
        from capture_slice_report import distance_xruns
        prior = dict(state="ordered", phase="inside", retained="both")
        pending = dict(state="pending", phase=None, retained=None)
        side = dict(wait="below", xruns="rise", return_wake=dict(driver_to_callback="below", follower="unavailable"))
        a, b = dict(side, prior_activation=prior), dict(side, prior_activation=pending)
        row = dict(system=a, microphone=b, same_ticks=True, mix_positions=dict(worker=9), worker_distances=dict(far=9))
        item = dict(system="rise", microphone="rise", distance="far", frames=9)
        def read():
            return distance_xruns(dict(compact_shared=[row], compact_skips=dict(xrun_distances=[item])),
                                  dict(far=dict(system=0, microphone=0, shared=9)))
        result = read()
        for key in ("system_prior_ordered", "system_prior_phase_inside", "system_retained_both",
                    "microphone_prior_pending", "wake_unconfirmed_execution"):
            self.assertEqual(result["far_"+key], 9)
        for bad in (None, dict(prior, state="invalid"), dict(prior, phase=None),
                    dict(prior, retained=None), dict(prior, state="unknown"), dict(pending, retained="none")):
            b["prior_activation"] = bad
            with self.assertRaises(ValueError):
                read()
        b["prior_activation"] = dict(prior, state="overlap")
        b["return_wake"] = dict(driver_to_callback="no_callback", follower=None)
        with self.assertRaises(ValueError):
            read()
        b["prior_activation"]["phase"] = None
        self.assertEqual(read()["far_microphone_prior_phase_unmeasured"], 9)
        del a["prior_activation"]
        with self.assertRaises(ValueError):
            read()
        del b["prior_activation"]
        self.assertEqual(read()["far_system_prior_legacy"], 9)

    def test_shared_waits_reject_swapped_endpoint_pairs_even_with_identical_totals(self):
        from capture_slice_report import distance_xruns
        from copy import deepcopy
        rows = {label: dict(system=0, microphone=0, shared=4) for label in ("inside", "far")}
        items, shared = [], []
        for label, change, wait in (("inside", "flat", "below"), ("far", "rise", "reached")):
            items.append(dict(distance=label, system=change, microphone=change, frames=4))
            shared.append(dict(mix_positions=dict(worker=4, after=8), worker_distances={label: 4},
                               system=dict(wait=wait, xruns=change),
                               microphone=dict(wait="below", xruns=change)))
        take = dict(compact_skips=dict(xrun_distances=items), compact_shared=shared)
        result = distance_xruns(take, rows)
        self.assertEqual(result["shared_wait_inside_flat_below_below"], 4)
        self.assertEqual(result["shared_wait_far_both_rise_reached_below"], 4)
        for invalid in (None, {}, dict(inside=True), dict(inside=3), dict(inside=4, far=0), dict(other=4)):
            case = deepcopy(take)
            case["compact_shared"][0]["worker_distances"] = invalid
            with self.assertRaises(ValueError):
                distance_xruns(case, rows)
        a, b = shared
        a["worker_distances"], b["worker_distances"] = b["worker_distances"], a["worker_distances"]
        with self.assertRaisesRegex(ValueError, "endpoint pairs"):
            distance_xruns(take, rows)
        del a["worker_distances"]
        with self.assertRaises(ValueError):
            distance_xruns(take, rows)

    def test_repeat_signals_keep_unknown_transfers_and_old_captures_distinct(self):
        from capture_slice_report import repeat_signal_counts

        before = dict(driver="during_transfer", input="dequeued_before")
        row = dict(deliveries=dict(rejected_step=0), return_next=before,
                   rejected_next=dict(driver="callback_at_or_after", input="uncertain"))
        counts = repeat_signal_counts([{}, row])
        self.assertEqual(counts["repeat_next_legacy"], 1)
        self.assertEqual(counts["repeat_next_return_driver_during_transfer"], 1)
        self.assertEqual(counts["repeat_next_rejected_input_uncertain"], 1)
        for bad in (None, {}, before, dict(driver="no_callback", input="no_signal"),
                    dict(driver="incorrect", input="incorrect")):
            with self.assertRaises(ValueError):
                repeat_signal_counts([dict(row, rejected_next=bad)])
        row["rejected_next"] = dict(driver="no_callback", input="no_callback")
        self.assertEqual(repeat_signal_counts([row])["repeat_next_rejected_input_no_callback"], 1)
        row.update(deliveries=dict(rejected_step=128), rejected_next=before)
        self.assertEqual(repeat_signal_counts([row])["repeat_next_rejected_driver_during_transfer"], 1)

    def test_compact_pairs_separate_worker_xruns_and_whole_recording_losses(self):
        from copy import deepcopy

        rows = self.ordinary_rows()
        for i, row in enumerate(rows):
            if i in (1, 2):
                row["capture_slice"] = dict(mode="native", active_ns=500000, leader_ns=2100000)
            row.update(stage="compact coverage", profiler=True, gap_trace=True, locks=[], released_locks=[],
                       compact_audio={}, compact_source=dict(verified=12), compact_gaps={}, compact_xruns={})
            n = row["capture"]["both"]
            row["compact_shared"] = [dict(frames=n)] if n else []
            for name in ("system", "microphone"):
                row["input_sizes"][name]["packets"] = 20
                row["compact_gaps"][name] = dict(
                    mix=dict(detailed=n, ambiguous=0, unmatched=0), repeats=dict(pairs=1, rejected=1),
                    rejection_dispatch=dict(omitted=0, below=1))
                stream = [0, 128, None, 0][i]
                pair = dict(deliveries=dict(packet=2, rejected_step=0),
                            clocks=dict(current=dict(start=0, graph=0, stream=stream)))
                row["compact_xruns"][name] = dict(
                    xruns=i, increments=dict(remainder=i), repeat_windows=[pair],
                    windows=dict(below=dict(neither=dict(gaps=1, missing=n))),
                    observed=dict(deltas=dict(worker=i), loss=dict(worker=dict(unique=dict(missing=n, shared=n)))))
        result = compare(rows, compact=True)
        self.assertEqual(result["inherited"]["system_worker_xruns"], 3)
        self.assertEqual(result["inherited"]["system_stream_unchanged"], 2)
        self.assertEqual(result["inherited"]["system_repeat_next_legacy"], 2)
        self.assertEqual(result["inherited"]["microphone_below"], 128)
        self.assertEqual(result["inherited"]["shared"], 128)
        self.assertEqual(result["native"]["microphone_stream_unknown"], 1)
        self.assertEqual(result["native"]["microphone_stream_advanced"], 1)
        self.assertEqual(result["native"]["cpu_ms_per_second"], [9.999, 10])
        self.assertNotIn("missing_worker", result["native"])
        modern = deepcopy(rows)
        for row in modern:
            for view in row["compact_xruns"].values():
                view["observed"]["mix_positions"] = {}
        for view in modern[0]["compact_xruns"].values():
            view["observed"]["mix_positions"]["unanchored"] = dict(missing=128, shared=128)
        modern[0]["compact_shared"][0].update(mix_positions=dict(unanchored=128),
                                              system=dict(xruns="unknown"), microphone=dict(xruns="unknown"))
        self.assertEqual(compare(modern, compact=True)["inherited"]["missing_unanchored"], 128)
        mixed = deepcopy(modern)
        first = mixed[0]
        for view in first["compact_xruns"].values():
            view["observed"]["mix_positions"] = dict(worker=dict(missing=128, shared=128))
        group = first["compact_shared"][0]
        group.update(mix_positions=dict(worker=128), system=dict(xruns="rise", wait="below"),
                     microphone=dict(xruns="rise", wait="reached"))
        first["compact_skips"] = dict(windows={}, disconnected=0, outside=0,
                                      distances=dict(no_skip=dict(system=0, microphone=0, shared=128)),
                                      xrun_distances=[dict(distance="no_skip", frames=128, system="rise",
                                                           microphone="rise")])
        mixed[3] = deepcopy(first)
        group.update(worker_distances=dict(no_skip=128))
        pooled = compare(mixed, compact=True)["inherited"]
        self.assertEqual(pooled["shared_worker"], 256)
        self.assertEqual(pooled["unclassified_shared_wait"], 128)
        self.assertEqual(pooled["shared_wait_no_skip_both_rise_below_reached"], 128)
        self.assertEqual(pooled["no_skip_below_reached_start_legacy"], 128)
        with self.assertRaisesRegex(ValueError, "mixed versions"):
            compare(modern[:3]+rows[3:], compact=True)
        for path, value in (("stage", "complete"), ("profiler", False), ("compact_source verified", 0),
                            ("compact_xruns system xruns", 2), ("compact_gaps microphone repeats pairs", 0),
                            ("compact_xruns system windows below neither missing", 129),
                            ("compact_xruns microphone observed loss worker unique shared", 127),
                            ("compact_gaps system rejection_dispatch omitted", 1), ("compact_shared", [])):
            copy = deepcopy(rows)
            target = copy[0]
            *prefix, key = path.split()
            for k in prefix:
                target = target[k]
            target[key] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                compare(copy, compact=True)
        with self.assertRaises(ValueError):
            compare(rows, compact=True, ordinary=True)

    def test_counter_bounds_round_outwards_without_claiming_xrun_coverage(self):
        rows = self.ordinary_rows()
        rows[0]["capture_schedule"]["wait_ns"] = 114_000_001
        rows[0]["capture"].update(system=256, microphone=384, both=128, missing=512)
        result = compare(rows, ordinary=True)
        self.assertEqual(result["inherited"]["missing"], 512)
        self.assertEqual(result["inherited"]["shared"], 128)
        self.assertEqual(result["inherited"]["system_only"], 128)
        self.assertEqual(result["inherited"]["mic_only"], 256)
        self.assertEqual(result["inherited"]["wait_ms_per_second"], [0.999, 1.001])
        self.assertEqual(result["short"]["wait_ms_per_second"], [0, 0])
        self.assertEqual(result["short"]["cpu_ms_per_second"], [9.999, 10])
        for row in (result["inherited"], result["short"]):
            self.assertTrue({"system_xruns", "mic_xruns", "paired", "sampler_cpu_ns"}.isdisjoint(row))

    def test_profiled_startup_keeps_worker_counters_and_packet_evidence(self):
        for index in (1, 2):
            self.rows[index]["capture_slice"] = dict(mode="native", leader_ns=2100000, active_ns=500000)
        for order in (self.rows, self.rows[2:]+self.rows[:2]):
            result = compare(order)
            self.assertNotIn("short", result)
            self.assertEqual(result["native"]["mic_xruns"], 0)
            self.assertEqual(result["native"]["sampler_cpu_ns"], 2000)
            self.assertEqual(result["inherited"]["return_outside"], 128)
        self.rows[2]["worker"]["xruns"][1] += 1
        with self.assertRaisesRegex(ValueError, "inconsistent worker counters"):
            compare(self.rows)

    def test_cli_startup_is_distinct_from_external_changes(self):
        rows = self.ordinary_rows()
        native = dict(mode="native", active_ns=500000, leader_ns=2100000)
        for index in (1, 2):
            rows[index]["capture_slice"] = native.copy()
        for order in (rows, rows[2:]+rows[:2]):
            result = compare(order, ordinary=True)
            self.assertNotIn("short", result)
            self.assertEqual(result["native"]["cpu_ms_per_second"], [9.999, 10])
            self.assertEqual(result["inherited_ns"], 2100000)
        for change in (dict(leader_ns=1900000), dict(active_ns=2100000), dict(baseline_ns=2100000),
                       dict(leader_ns=None), dict(active_ns=500000.0)):
            rows[1]["capture_slice"] = native | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(rows, ordinary=True)
        rows[1]["capture_slice"] = native
        for index in (0, 3):
            rows[index]["capture_slice"] = dict(mode="short", active_ns=500000, baseline_ns=2100000)
        with self.assertRaisesRegex(ValueError, "balanced"):
            compare(rows, ordinary=True)

    def packet_rows(self):
        rows = self.ordinary_rows()
        for i, row in enumerate(rows):
            if i in (1, 2):
                row["capture_slice"] = dict(mode="native", active_ns=500000, leader_ns=2100000)
            tracks = {n: dict(gaps=[], losses=[]) for n in ("system", "microphone")}
            for j, track in enumerate(tracks.values()):
                if i == 0:
                    track["gaps"].append(dict(start=500, frames=128, prior_frames=128, shared_frames=128,
                        driver_minus_raw_start=0, driver_minus_raw_end=0, driver_step=256, wait_ns=2_666_666+j,
                        dispatch=dict(waited_period=bool(j)), empty="none"))
                    track["losses"].append(dict(start=500, frames=128, gap=0))
            row.update(packets=tracks, gap_trace=True, double_clocks=dict(matched=0, different=0, unverified=0),
                       packet_clocks=dict(matched=128 if i == 0 else 0, different=0, unverified=0))
        return rows

    def test_packet_slice_counts_shared_wait_once_without_profiler(self):
        rows = self.packet_rows()
        for order in (rows, rows[2:]+rows[:2]):
            result = compare(order, packet_clocks=True)
            self.assertEqual(result["inherited"]["single_matched"], 128)
            self.assertEqual(result["inherited"]["single_wait_one"], 128)
            self.assertEqual(result["inherited"]["other_shared"], 0)
            self.assertEqual(result["native"]["cpu_ms_per_second"], [9.999, 10])
            self.assertNotIn("system_xruns", result["inherited"])
        row = rows[0]
        gap = row["packets"]["system"]["gaps"][0]
        for step, group in ((256, "different"), (255, "unverified")):
            gap.update(driver_minus_raw_start=1, driver_minus_raw_end=1, driver_step=step)
            row["packet_clocks"] = dict.fromkeys(row["packet_clocks"], 0)
            row["packet_clocks"][group] = 128
            result = compare(rows, packet_clocks=True)["inherited"]
            self.assertEqual(result["single_"+group], 128)
            self.assertEqual(result["single_wait_one"], 0)

    def test_packet_schedule_uses_each_observed_period_without_relaxing_controls(self):
        from capture_slice_report import packet_schedule

        from copy import deepcopy
        template = self.packet_rows()
        for size in (256, 512):
            rows = deepcopy(template)
            row = rows[0]
            row.update(player_frames=size, player_request=f"{size}/48000")
            row["capture"].update(both=size, system=size, microphone=size, missing=size)
            row["packet_clocks"]["matched"] = size
            for i, (name, track) in enumerate(row["packets"].items()):
                row["input_sizes"][name].update(min_frames=size, max_frames=size)
                track["losses"][0]["frames"] = size
                track["gaps"][0].update(frames=size, shared_frames=size, prior_frames=size,
                                        driver_step=2*size, wait_ns=size*10**9//48000+i)
            result = packet_schedule(row)
            self.assertEqual(result["single_wait_one"], size)
            self.assertEqual(result["other_shared"], 0)
            with self.assertRaisesRegex(ValueError, "audio settings"):
                compare(rows, packet_clocks=True)
            gap = row["packets"]["microphone"]["gaps"][0]
            gap["driver_step"] -= 1
            with self.assertRaisesRegex(ValueError, "single packet clocks"):
                packet_schedule(row)
            row["packet_clocks"].update(matched=0, unverified=size)
            self.assertEqual(packet_schedule(row)["single_unverified"], size)

    def test_player_locks_compare_a_complete_matrix_with_no_slice_override(self):
        from capture_slice_report import compare_player_locks
        from worker_trace_pair import NODES
        rows = self.packet_rows()
        for i, row in enumerate(rows):
            del row["capture_slice"]
            period = 256 if i % 2 else 128
            row.update(locks=sorted(NODES) if i in (1, 2) else [], released_locks=[],
                       player_frames=period, player_request=f"{period}/48000")
            for sizes in row["input_sizes"].values():
                sizes.update(min_frames=period, max_frames=period)
        result = compare_player_locks(rows)
        self.assertEqual(result[0]["single_wait_one"], 128)
        self.assertEqual(result[1]["missing"], 0)
        self.assertTrue(result[2]["locked"])
        self.assertEqual(compare_player_locks(rows[::-1]), result[::-1])
        self.assertNotIn("system_xruns", result[0])
        for bad in (dict(locks=[NODES[0]]), dict(locks=sorted(NODES)), dict(released_locks=[NODES[1]]),
                    dict(player_request="256/48000"), dict(capture_slice={}), dict(cgroup=dict(
                        quota_us=400000, period_us=100000)), dict(files=[dict(leading=0)]),
                    dict(input_sizes=rows[1]["input_sizes"]), dict(profiler=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compare_player_locks([rows[0] | bad, *rows[1:]])
        with self.assertRaisesRegex(ValueError, "two playback periods"):
            compare_player_locks(rows[:-1])

    def test_packet_slice_separates_partial_and_double_gaps(self):
        from test_full_hd_empty_returns import recorder_pair
        rows = self.packet_rows()
        row = rows[1]
        row.update(packets=recorder_pair()["packets"])
        row["double_clocks"]["matched"] = 256
        for track in row["packets"].values():
            track["losses"] = [dict(start=40, frames=256, gap=0), dict(start=600, frames=64)]
        row["capture"].update(both=320, system=320, microphone=320, missing=320)
        native = compare(rows, packet_clocks=True)["native"]
        self.assertEqual(native["double_matched"], 256)
        self.assertEqual(native["other_shared"], 64)
        self.assertEqual(native["single_matched"], 0)
        row["packets"]["system"]["losses"][1]["start"] += 1
        with self.assertRaisesRegex(ValueError, "shared mixer"):
            compare(rows, packet_clocks=True)

    def test_packet_slice_rejects_stale_mixer_and_scheduler_evidence(self):
        rows = self.packet_rows()
        row = rows[0]
        track = row["packets"]["system"]
        for obj, key, value in ((row, "gap_trace", False), (row["packet_clocks"], "matched", 0),
                                (track["losses"][0], "start", 501), (track["losses"][0], "frames", 127),
                                (track["gaps"][0]["dispatch"], "waited_period", True)):
            old = obj[key]
            obj[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare(rows, packet_clocks=True)
            obj[key] = old
        with self.assertRaises(ValueError):
            compare(rows, ordinary=True, packet_clocks=True)
        row["capture_slice"] = dict(mode="short", active_ns=500000, baseline_ns=2100000)
        with self.assertRaisesRegex(ValueError, "stable startup"):
            compare(rows, packet_clocks=True)

    def test_no_mixing_profile_modes_or_missing_proof(self):
        rows = self.ordinary_rows()
        with self.assertRaisesRegex(ValueError, "profiled"):
            compare(rows)
        for change in (dict(profiler=None), dict(profiler=0), dict(gap_trace=True),
                       dict(one_packet=[]), dict(worker={}), dict(paired_workers={}), dict(cycles={})):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "ordinary recording"):
                compare([rows[0] | change, *rows[1:]], ordinary=True)

    def test_counter_read_consistency_and_nonnegative_cost(self):
        rows = self.ordinary_rows()
        original = rows[0]["capture_schedule"]
        for change in (dict(outer_ns=56_999_999_999), dict(inner_ns=0), dict(cpu_ns=60_000_000_000),
                       dict(slices=0), dict(wait_ns=-1)):
            rows[0]["capture_schedule"] = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(rows, ordinary=True)

    def test_unbalanced_orders_and_changed_conditions_fail(self):
        with self.assertRaises(ValueError):
            compare(self.rows[:3])
        self.rows[1], self.rows[3] = self.rows[3], self.rows[1]
        with self.assertRaises(ValueError):
            compare(self.rows)

    def test_same_quota_with_different_periods_changes_cpu_budget(self):
        for row in self.rows:
            row["cgroup"] = dict(quota_us=50000, period_us=100000)
        self.assertEqual(compare(self.rows)["inherited"]["missing"], 128)
        for period in (50000, 0, True, 100000.0, None):
            self.rows[2]["cgroup"]["period_us"] = period
            with self.subTest(period=period), self.assertRaises(ValueError):
                compare(self.rows)
        for quota in (0, -1, True, 50000.0):
            for row in self.rows:
                row["cgroup"] = dict(quota_us=quota, period_us=100000)
            with self.assertRaises(ValueError):
                compare(self.rows)

    def test_prohibit_playback_stalls_and_inconsistent_driver_tracing(self):
        for change in (dict(audio_player_pause={}), dict(driver_deadlines=dict(pause={})),
                       dict(driver_deadlines=dict(duplicate_rows=0)), dict(driver_timer_error="lost")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare([self.rows[0] | change, *self.rows[1:]])

    def test_reject_invalid_or_partial_evidence(self):
        for key, field, value in (("capture_slice", "baseline_ns", 2000000),
                                  ("capture_slice", "active_ns", 2100000), ("capture", "missing", 1),
                                  ("priority", "encoder_nice", 1), ("worker", "period_changes", 1),
                                  ("worker", "wait_us", -1), ("worker", "xruns", [0, 1]),
                                  ("cgroup", "quota_us", 40), ("aac_cuts", "edited", False)):
            self.rows[1] = take(True)
            self.rows[1][key][field] = value
            with self.subTest(key=key, field=field), self.assertRaises(ValueError):
                compare(self.rows)
        for change in (dict(stage="profile"), dict(packet_summary={}), dict(audio_server_pause={}),
                       dict(player_request="256/48000"), dict(files=[])):
            self.rows[1] = dict(take(True), **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(self.rows)
