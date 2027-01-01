import unittest

from native_dispatch import check_samples, collect, summarize


POLL = ("system gap poll: 0 3 intervening, before final poll 60 ns, until dequeue 100 ns, intervening time 51 ns, "
        "intervening work 1 callbacks 1 timeouts 11 ns CPU (callback polls 5 ns, timeout polls 6 ns), "
        "elapsed callback polls 20 ns (before first 15 ns), timeout polls 26 ns, interrupted 1, "
        "first callback 85 ns, callback relative to cycle -4 to 5 ns, input after first 8 ns, CPU before callback 6 ns, "
        "SPA before/wait/after 5/71/9 ns, CPU 1/3/2 ns, poll request 10 ms")
BOUNDARY = ("system gap buffer: 0 prior 128 frames held 5 ns, next dequeue 167 ns after return\n"
            "system gap handoff: 0 prior producer 7 ns consumer 8 ns, next held 2 ns producer 6 ns consumer 1 ns\n")
LOG = (BOUNDARY + BOUNDARY.replace("system", "microphone") + POLL + "\nmicrophone gap poll: 0 unavailable\n" +
       "system gap dispatch: 0 elapsed 180 ns, CPU 200 ns, runnable wait 70 ns, timeslices 1\n"
       "system gap worker: 0 CPU 21 ns in 160 to 180 ns\n"
       "microphone gap dispatch: 0 unavailable\nmicrophone gap worker: 0 unavailable\n")


def example(text=LOG):
    raw = dict(start=-2, frames=8, prior_frames=128)
    edges = dict(system=[dict(raw, wait_ns=70)], microphone=[dict(raw, wait_ns=None)])
    run = dict(status="unique", index=0, wait_ns=70, frames=8, prior_frames=128)
    return dict(dispatch=collect(text, edges),
                capture=dict(system=[dict(run, start=0, end=2, offset=2), dict(run, start=3, end=6, offset=5)],
                             microphone=[]))


class DispatchTests(unittest.TestCase):
    def test_full_capture_handoff_uses_both_dequeue_and_consumer_times(self):
        from full_hd_dispatch import timing
        edges = {name: [dict(start=0, frames=128, prior_frames=128, wait_ns=wait)]
                 for name, wait in (("system", 70), ("microphone", None))}
        rows = collect(LOG, edges, include_earlier=True)
        for name in edges:
            self.assertEqual(timing(rows[name][0])["handoff_ns"],
                             dict(dequeue_step=172, delivery_step=161, previous=20,
                                  held=2, producer=6, consumer=1, total=9))
        self.assertNotIn("handoff_ns", collect(LOG, edges)["system"][0])

    def test_same_dispatch_is_possible_but_delivery_cannot_go_backwards(self):
        from native_dispatch import handoff
        buf = dict(held=10, after=40)
        send = dict(producer=50, consumer=10, held=3, sent=7, received=12)
        self.assertEqual(handoff(buf, send)["delivery_step"], 2)
        self.assertEqual(handoff(buf, dict(send, received=10))["delivery_step"], 0)
        for change in (dict(producer=48), dict(received=9)):
            with self.assertRaisesRegex(ValueError, "handoff"):
                handoff(buf, dict(send, **change))

    def test_lagging_schedstat_never_replaces_the_cpu_clock(self):
        row = example()
        for track in row["dispatch"].values():
            del track[0]["poll"]  # Historical worker captures predate the poll breakdown.
        result = summarize(row)
        self.assertEqual(result["system"], [dict(gap=0, missing=5, cpu_ns=21, off_cpu_ns=[139, 159], wait_ns=70)])
        self.assertEqual(result["microphone"], [dict(gap=0, missing=0, cpu_ns=None, off_cpu_ns=None, wait_ns=None)])

    def test_zero_and_overlapping_bounds(self):
        for elapsed, expected in [(0, [160, 180]), (165, [0, 15]), (180, [0, 0])]:
            row = example(LOG.replace("CPU 21 ns", f"CPU {elapsed} ns"))
            self.assertEqual(summarize(row)["system"][0]["off_cpu_ns"], expected)
        row = example(LOG.replace("CPU 21 ns in 160 to 180 ns", "unavailable"))
        self.assertIsNone(summarize(row)["system"][0]["off_cpu_ns"])

    def test_reject_bad_clock_readings_duplicate_rows_and_changed_waits(self):
        for text in (LOG * 2, LOG.replace("worker: 0", "worker: 1"), LOG.replace("CPU 21", "CPU 181"),
                     LOG.replace("160 to", "181 to"), LOG.replace("wait 70", "wait 0"),
                     LOG.replace("elapsed 180", "elapsed 0"), LOG.replace("CPU 21", f"CPU {2**64}")):
            with self.assertRaises(ValueError):
                example(text)
        with self.assertRaises(ValueError):
            check_samples(None, dict(cpu_ns=False, lower_ns=0, upper_ns=1))

    def test_replay_requires_the_same_raw_interval_and_dispatch(self):
        for change in (dict(offset=1), dict(prior_frames=127), dict(index=1), dict(wait_ns=2)):
            row = example()
            row["capture"]["system"][0].update(change)
            with self.assertRaises(ValueError):
                summarize(row)

    def test_summary_checks_split_class_coverage_and_unavailable_samples(self):
        from native_dispatch import verify_summary
        row = example()
        row["capture"]["system"].append(dict(start=6, end=7, status="ambiguous"))
        row["capture"]["microphone"] = [dict(start=3, end=5, status="unmatched")]
        text = ("System audio worker CPU timing covered 3 of 4 single-input missing frames. "
                "Largest lower bound at gap 0 with 139 to 159 ns off CPU and 21 ns on CPU.\n"
                "System audio worker CPU timing covered 2 of 2 shared missing frames. "
                "Largest lower bound at gap 0 with 139 to 159 ns off CPU and 21 ns on CPU.\n")
        cpu = text
        text += "".join(f"System audio {kind} loss at gap 0 from dispatch to dequeue. "
                        "Before final poll 60 ns (3 intervening polls), until first audio callback 85 ns "
                        "(including 71 ns in event wait), then 15 ns to dequeue.\n"
                        for kind in ("single-input", "shared"))
        verify_summary(text, **row, shared={3, 4})
        for bad in (cpu, text.replace("71 ns", "70 ns"), text.replace("then 15 ns", "then 7 ns")):
            with self.assertRaisesRegex(ValueError, "worker poll summary"):
                verify_summary(bad, **row, shared={3, 4})
        for bad in (text + cpu, text.removeprefix(cpu), text.replace("3 of 4", "4 of 4"), text.replace("139", "140")):
            with self.assertRaisesRegex(ValueError, "worker CPU summary"):
                verify_summary(bad, **row, shared={3, 4})

    def test_poll_phases_cover_only_dispatch_to_dequeue_once(self):
        result = summarize(example())
        sample = result["system"][0]
        self.assertEqual(sample["missing"], 5)
        self.assertEqual(sample["counts"], dict(with_callback=1, timeouts=1, interrupted=1))
        self.assertEqual(sample["poll_ns"], dict(intervening=51, between_polls=9, before=5, wait=71,
                                                after=9, first_to_input=8, input_to_dequeue=7))
        self.assertEqual(sum(sample["poll_ns"].values()), 160)
        self.assertIsNone(result["microphone"][0]["poll_ns"])

    def test_missing_boundaries_are_unsplit_and_measured_zero_is_preserved(self):
        head = POLL.split("intervening time")[0]
        for tail, expected in [
                ("intervening time unavailable, first callback unavailable", dict(before_final_poll=60, final_poll=100)),
                ("intervening time 0 ns, first callback 0 ns",
                 dict(intervening=0, between_polls=60, before_callback=0, callback_to_dequeue=100))]:
            row = example(LOG.replace(POLL, head + tail))
            self.assertEqual(summarize(row)["system"][0]["poll_ns"], expected)

    def test_poll_must_match_packet_index_and_both_handoff_boundaries(self):
        for text in (LOG.replace("prior 128", "prior 129"), LOG.replace("producer 7", "producer 8"),
                     LOG.replace("167 ns", "166 ns"), LOG.replace("gap poll: 0", "gap poll: 1"),
                     LOG.replace(POLL, ""), LOG + BOUNDARY):
            with self.assertRaises(ValueError):
                summarize(example(text))

    def test_replay_rejects_corrupted_or_partially_dropped_observations(self):
        for change in (dict(input_after_first_ns=16), dict(intervening_ns=61), dict(producer_ns=6),
                       dict(counts=dict(with_callback=3, timeouts=0, interrupted=1)),
                       dict(spa_phases={}), dict(until_first_process_ns=86), dict(until_dequeue_ns=True)):
            row = example()
            row["dispatch"]["system"][0]["poll"].update(change)
            with self.assertRaises(ValueError):
                summarize(row)
        row = example()
        del row["dispatch"]["system"][0]["poll"]
        with self.assertRaises(ValueError):
            summarize(row)
