import unittest

from native_dispatch import check_samples, collect, summarize


LOG = ("system gap dispatch: 0 elapsed 180 ns, CPU 200 ns, runnable wait 70 ns, timeslices 1\n"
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
    def test_lagging_schedstat_never_replaces_the_cpu_clock(self):
        result = summarize(example())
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
        verify_summary(text, **row, shared={3, 4})
        for bad in (text * 2, "", text.replace("3 of 4", "4 of 4"), text.replace("139", "140")):
            with self.assertRaisesRegex(ValueError, "worker CPU summary"):
                verify_summary(bad, **row, shared={3, 4})
