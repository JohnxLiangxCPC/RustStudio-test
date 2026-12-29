"""Isolated synthetic paired packet and AAC window tests."""
from collections import Counter
import copy
import math
import unittest

TRACKS = ("system", "microphone")


def unseen_regions(gaps, spans, *, published=None):
    """Partition missing, never-observed mix positions by unique raw gap.

    Only the published prefix can be compared with decoded audio. Retain
    disjoint subranges when overlapping timestamps make attribution ambiguous.
    """
    ranges = [(g["input_gap_start"], g["input_gap_start"] + g["input_gap"]) for g in gaps]
    regions = [[] for _ in gaps]
    unmatched = ambiguous = previous = 0
    for span in spans:
        start, frames = span["start"], span["frames"]
        if (type(start) is not int or type(frames) is not int or start < previous or frames <= 0
                or span["status"] not in ("unseen", "observed")):
            raise ValueError("invalid unseen mixer positions")
        previous = start + frames
        if span["status"] != "unseen":
            continue
        end = previous if published is None else min(previous, published)
        if end <= start:
            continue
        edges = sorted({start, end} | {t for pair in ranges for t in pair if start < t < end})
        for left, right in zip(edges, edges[1:]):
            candidates = [i for i, (a, b) in enumerate(ranges) if a <= left < b]
            if not candidates:
                unmatched += right-left
            elif len(candidates) > 1:
                ambiguous += right-left
            else:
                regions[candidates[0]].append((left, right))
    return regions, ambiguous, unmatched


def interval_excess_ns(previous_frames, elapsed_ns):
    period = (previous_frames * 1_000_000_000 + 47999) // 48000
    return max(0, elapsed_ns - period)


def packet_wait_category(previous, wait):
    if wait is None or not previous:
        return "unknown"
    return "at_least_one_packet" if wait * 48000 >= previous * 1_000_000_000 else "shorter"


def xrun_change(node):
    """A positive lower bound proves a rise without giving an exact count."""
    delta = node.get("xrun_delta")
    bounds = node.get("bounds", node.get("xrun_bounds"))
    if delta is not None:
        if type(delta) is not int or delta < 0 or bounds is not None:
            raise ValueError("invalid xrun delta")
        return dict(status="rising" if delta else "steady", exact=delta)
    if bounds is None:
        return dict(status="unknown")
    low, high = bounds["minimum"], bounds["maximum"]
    reason = node.get("unavailable", node.get("xrun_unavailable", {}).get("reason"))
    if (reason != "ambiguous_boundary" or type(low) is not int or type(high) is not int
            or not 0 <= low < high):
        raise ValueError("invalid xrun bounds")
    return dict(status="rising" if low else "possible", minimum=low, maximum=high)


def gap_timing(name, gap):
    upstream = gap["upstream"]
    roles = {"playback", "monitor"} if name == "system" else {"source"}
    if upstream.keys() != roles:
        raise ValueError("missing or unexpected upstream counter")
    wait = gap["wait_ns"]
    packet = gap["packet"]
    elapsed = gap["dequeue_ns"]
    if (type(gap["input_gap_start"]) is not int or type(gap["input_gap"]) is not int
            or gap["input_gap"] <= 0 or type(packet) is not int or packet <= 0
            or type(elapsed) is not int or elapsed < 0
            or (wait is not None and (type(wait) is not int or wait < 0))):
        raise ValueError("invalid input gap timing")
    # Keep bounded xrun rises distinct from possible or unmeasurable changes.
    states = {role: xrun_change(node)["status"] for role, node in upstream.items()}
    return dict(capture=xrun_change(gap["capture"])["status"], upstream=states,
                wait=packet_wait_category(packet, wait), dequeue_excess_ns=interval_excess_ns(packet, elapsed))


def classify(gaps, spans):
    regions, ambiguous, unmatched = unseen_regions(gaps, spans)
    unique = [sum(end - start for start, end in group) for group in regions]
    observed = sum(s["frames"] for s in spans if s["status"] == "observed")
    return dict(observed=observed, ambiguous=ambiguous, unmatched=unmatched, unique=unique)


def input_spans(take, side, track):
    return [dict(start=start, frames=frames, status=status)
            for (start, frames), status in zip(take["ranges"][side], track["status"], strict=True)]


def attach_timing(take, rows, *, frames=4800):
    """Assign only uniquely matched unseen frames to packet timing intervals."""
    if type(frames) is not int or frames <= 0:
        raise ValueError("invalid timing window length")
    if take["profile"].keys() != set(TRACKS):
        raise ValueError("expected exactly two profiled inputs")
    for side, name in enumerate(TRACKS):
        track = take["profile"][name]
        spans = input_spans(take, side, track)
        gaps = track["gaps"]
        timing = [gap_timing(name, gap) for gap in gaps]
        full = classify(gaps, spans)
        if any(track[k] != full[k] for k in ("ambiguous", "unmatched", "unique")):
            raise ValueError("profiler evidence disagrees with missing frame positions")
        for row in rows:
            start = row["mix_start"]
            stop = start + frames
            clipped = []
            for span in spans:
                a = max(start, span["start"])
                b = min(stop, span["start"] + span["frames"])
                if a < b:
                    clipped.append(dict(start=a, frames=b - a, status=span["status"]))
            result = classify(gaps, clipped)
            weights = result.pop("unique")
            if sum(weights) + sum(result.values()) != row["losses"][side]:
                raise ValueError("missing frame partition disagrees with decoded window")
            result["linked"] = [dict(index=i, frames=count, **timing[i])
                                for i, count in enumerate(weights) if count]
            row[name] = result


def timing_totals(rows, name):
    """Sum frames per input, including loss in windows that pass the tone test."""
    result = Counter()
    for row in rows:
        part = row[name]
        for key in ("observed", "ambiguous", "unmatched"):
            result[key] += part[key]
        for item in part["linked"]:
            count = item["frames"]
            result["linked"] += count
            result["capture_" + item["capture"]] += count
            result["wait_" + item["wait"]] += count
            if item["dequeue_excess_ns"] > 2_000_000:
                result["late_dequeue"] += count
            if "rising" in item["upstream"].values():
                result["upstream_rise"] += count
    return result


def linked_positions(take, side):
    name = TRACKS[side]
    track = take["profile"][name]
    gaps = track["gaps"]
    regions, _, _ = unseen_regions(gaps, input_spans(take, side, track))
    intervals = []
    for gap, group in zip(gaps, regions, strict=True):
        timing = gap_timing(name, gap)
        timing["fixed"] = timing["upstream"]["monitor" if side == 0 else "source"]
        intervals.extend((a, b, timing) for a, b in group)
    # Packet timestamps may revisit earlier mix positions.
    return sorted(intervals, key=lambda item: item[0])


def _intersections(first, second):
    """Intersect sorted, nonoverlapping half-open intervals, keeping both labels."""
    i = j = 0
    while i < len(first) and j < len(second):
        a, b, left = first[i]
        c, d, right = second[j]
        if max(a, c) < min(b, d):
            yield max(a, c), min(b, d), (left, right)
        i += b <= d
        j += d <= b


def shared_timing(take, rows=None, *, frames=4800):
    """Compare paired packet evidence across a take or selected decoded windows."""
    system, mic = (linked_positions(take, side) for side in range(2))
    paired = _intersections(system, mic)
    ranges = [[(a, a + n, None) for a, n in track] for track in take["ranges"]]
    common = list(_intersections(*ranges))
    total = sum(b - a for a, b, _ in common)
    if type(take["both_missing"]) is not int or total != take["both_missing"]:
        raise ValueError("shared positions disagree with reported losses")

    if rows is not None:
        if type(frames) is not int or frames <= 0:
            raise ValueError("invalid timing window length")
        rows = list(rows)
        windows = []
        for i, row in enumerate(rows):
            start = row["mix_start"]
            if (type(start) is not int or start < 0 or (windows and start < windows[-1][1])
                    or start + frames > take["pictures"] * 1600):
                raise ValueError("invalid or overlapping decoded windows")
            windows.append((start, start + frames, i))
        shared = [0] * len(windows)
        for a, b, (_, i) in _intersections(common, windows):
            shared[i] += b - a
        for count, row in zip(shared, rows, strict=True):
            if type(row["losses"][2]) is not int or count != row["losses"][2]:
                raise ValueError("shared losses disagree with decoded window")
        total = sum(shared)
        clipped = _intersections(list(paired), windows)
        paired = ((a, b, pair) for a, b, (pair, _) in clipped)

    counts = {field: Counter() for field in ("wait", "capture", "fixed")}
    linked = late_both = 0
    wait_at_joint_rise = Counter()
    for a, b, (left, right) in paired:
        size = b - a
        linked += size
        for field, totals in counts.items():
            totals[left[field] + "/" + right[field]] += size
        if left["capture"] == right["capture"] == "rising":
            wait_at_joint_rise[left["wait"] + "/" + right["wait"]] += size
        if min(left["dequeue_excess_ns"], right["dequeue_excess_ns"]) > 2_000_000:
            late_both += size
    return dict(linked=linked, unresolved=total - linked, late_both=late_both,
                wait_at_joint_rise=wait_at_joint_rise, **counts)


POSITIONS = {
    1: ["MONO"],
    2: ["FL", "FR"],
    6: ["FL", "FR", "FC", "LFE", "SL", "SR"],
    8: ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"],
}


def surround_window(window, channels):
    """Both speakers need mic and centre. LFE must stay out of the stereo mix."""
    left, right = window
    if min(left[0], right[0]) < 0.02:
        return False
    for i, position in enumerate(POSITIONS[channels], 1):
        a, b = left[i], right[i]
        if position == "FC":
            if min(a, b) < max(0.02, max(a, b) / 2):
                return False
        elif position == "LFE":
            if max(a, b) > 0.01:
                return False
        else:
            wanted, other = (a, b) if position.endswith("L") else (b, a)
            if wanted < 0.02 or other > wanted / 4:
                return False
    return True


def good_window(window, channels):
    if len(window) != 2:
        raise ValueError("expected two decoded channels")
    for side in window:
        if (len(side) != max(channels, 2) + 1
                or not all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in side)):
            raise ValueError("invalid tone amplitudes")
    if channels > 2:
        return surround_window(window, channels)
    good = True
    for reference, wanted, other in window:
        good = good and reference >= 0.02 and wanted >= 0.02 and other <= wanted / 4
    if channels == 1:
        left, right = (side[1] for side in window)
        good = good and min(left, right) >= max(left, right) / 2
    return good


def loss_ranges(take):
    """Validate both ordered loss traces and reconstruct their shared positions."""
    system, mic = take["ranges"]
    total = take["pictures"] * 1600
    for track, count in zip((system, mic), take["missing"], strict=True):
        previous = length = 0
        for start, frames in track:
            if (type(start) is not int or type(frames) is not int or start < previous
                    or frames <= 0 or start + frames > total):
                raise ValueError("invalid or overlapping mix loss ranges")
            previous = start + frames
            length += frames
        if length != count:
            raise ValueError("mix loss ranges disagree with count")

    shared = []
    for start, frames in system:
        for other, size in mic:
            left, right = max(start, other), min(start + frames, other + size)
            if left < right:
                shared.append([left, right - left])
    if sum(length for _, length in shared) != take["both_missing"]:
        raise ValueError("mix loss ranges disagree with shared count")

    return system, mic, shared


def window_losses(tracks, start, end):
    return [sum(max(0, min(end, a + n) - max(start, a)) for a, n in ranges) for ranges in tracks]


def loss_windows(take, channels=None):
    """Intersect reported mix losses with the independently decoded AAC windows."""
    tracks = loss_ranges(take)
    total = take["pictures"] * 1600
    # VisualOn inserts a single lead-in. Carry whole AAC packets across
    # each cut, even when an AAC packet extends past the video cut.
    offset = -1600
    rows = []
    for index, part in enumerate(take["segments"], 1):
        for number, window in enumerate(part["levels"], 1):
            start = offset + 4800 * number
            end = start + 4800
            if start < 0 or end > total:
                raise ValueError("tone window outside the mix")
            losses = window_losses(tracks, start, end)
            row = dict(file=index, start_ms=100 * number, mix_start=start, losses=losses)
            if channels is not None:
                row["passed"] = good_window(window, channels)
            rows.append(row)
        offset += part["audio_packets"] * 1024
    if "profile" in take:
        attach_timing(take, rows)
    return rows


def gap(start, frames, wait):
    return dict(input_gap_start=start, input_gap=frames, packet=480, wait_ns=wait, dequeue_ns=12_000_001,
                capture=dict(xrun_delta=0),
                upstream=dict(playback=dict(xrun_delta=1), monitor=dict(xrun_delta=None, unavailable="unmatched")))


class FormatTiming(unittest.TestCase):
    def setUp(self):
        # A second timestamp jump revisits ten unseen frames. Some missing
        # positions were actually delivered, some are outside either jump.
        self.take = dict(ranges=[[[80, 20], [100, 50]], []], profile=dict(
            system=dict(status=["observed", "unseen"], gaps=[gap(90, 30, 10_000_000), gap(110, 25, None)],
                        unique=[10, 15], ambiguous=10, unmatched=15),
            microphone=dict(status=[], gaps=[], unique=[], ambiguous=0, unmatched=0)))
        self.rows = [dict(mix_start=90, losses=[60, 0, 0], passed=True)]

    def test_clipped_partition_tracks_unique_positions_only(self):
        attach_timing(self.take, self.rows)
        row = self.rows[0]["system"]
        self.assertEqual((row["observed"], row["ambiguous"], row["unmatched"]), (10, 10, 15))
        self.assertEqual([(g["index"], g["frames"]) for g in row["linked"]], [(0, 10), (1, 15)])
        self.assertEqual(row["linked"][0]["upstream"], dict(playback="rising", monitor="unknown"))
        totals = timing_totals(self.rows, "system")
        self.assertEqual(totals["wait_at_least_one_packet"], 10)
        self.assertEqual(totals["wait_unknown"], 15)
        self.assertEqual(totals["capture_steady"], 25)
        self.assertEqual(totals["upstream_rise"], 25)
        self.assertEqual(totals["late_dequeue"], 25)
        self.assertEqual(totals["linked"], 25)

    def test_short_windows_split_a_packet_gap_without_double_counting(self):
        rows = [dict(mix_start=90 + 20 * i, losses=[20, 0, 0]) for i in range(3)]
        attach_timing(self.take, rows, frames=20)
        self.assertEqual([s["system"]["observed"] for s in rows], [10, 0, 0])
        self.assertEqual([s["system"]["ambiguous"] for s in rows], [0, 10, 0])
        self.assertEqual([s["system"]["unmatched"] for s in rows], [0, 0, 15])
        self.assertEqual(timing_totals(rows, "system")["linked"], 25)
        for bad in (True, 0, -1, 1.5):
            with self.assertRaisesRegex(ValueError, "window length"):
                attach_timing(self.take, rows, frames=bad)

    def test_boundary_uncertainty_and_packet_wait_are_independent(self):
        base = gap(-50, 100, 9_999_999)
        for low, status in ((0, "possible"), (1, "rising")):
            base["capture"] = dict(xrun_delta=None, unavailable="ambiguous_boundary",
                                   bounds=dict(minimum=low, maximum=2))
            result = gap_timing("system", base)
            self.assertEqual(result["capture"], status)
            self.assertEqual(result["wait"], "shorter")
            self.assertEqual(result["dequeue_excess_ns"], 2_000_001)

    def test_bad_timing_or_missing_role_is_rejected(self):
        for field, value in (("wait_ns", -1), ("wait_ns", False), ("packet", 0),
                             ("upstream", {}), ("dequeue_ns", -1), ("input_gap", 0),
                             ("capture", dict(xrun_delta=-1))):
            with self.subTest(field=field), self.assertRaises(ValueError):
                gap_timing("system", dict(gap(100, 480, 0), **{field: value}))

    def test_inconsistent_full_or_window_totals_fail(self):
        for field, value in (("status", ["observed"]), ("status", ["observed", "bad"]),
                             ("unique", [20, 15]), ("unmatched", 0), ("ambiguous", 0)):
            take = copy.deepcopy(self.take)
            take["profile"]["system"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                attach_timing(take, self.rows)
        self.rows[0]["losses"][0] = 70
        with self.assertRaisesRegex(ValueError, "decoded window"):
            attach_timing(self.take, self.rows)


class SharedWindowTiming(unittest.TestCase):
    def setUp(self):
        # The system gap at 30 revisits 30..39. Mic samples 50..59
        # arrived but missed their mix deadlines. Neither interval can
        # inherit the timing of a nearby uniquely identified gap.
        first = gap(10, 30, 10_000_000)
        first["capture"]["xrun_delta"] = 1
        second = gap(30, 40, None)
        mic = gap(20, 60, 1)
        mic.update(capture=dict(xrun_delta=1), upstream=dict(source=dict(xrun_delta=None)))
        self.take = dict(pictures=1, both_missing=50, ranges=[[[10, 60]], [[20, 30], [50, 10], [60, 20]]],
                         profile=dict(system=dict(status=["unseen"], gaps=[second, first]),
                                      microphone=dict(status=["unseen", "observed", "unseen"], gaps=[mic])))
        self.rows = [dict(mix_start=start, losses=losses) for start, losses in
                     [(0, [10, 0, 0]), (20, [20, 20, 20]), (40, [20, 20, 20]), (60, [10, 20, 10])]]

    def test_clip_disjoint_windows_and_preserve_uncertainty(self):
        all_rows = shared_timing(self.take, self.rows, frames=20)
        self.assertEqual(all_rows, shared_timing(self.take))
        self.assertEqual((all_rows["linked"], all_rows["unresolved"], all_rows["late_both"]), (30, 20, 30))
        self.assertEqual(all_rows["capture"], {"rising/rising": 10, "steady/rising": 20})
        self.assertEqual(all_rows["fixed"], {"unknown/unknown": 30})
        self.assertEqual(all_rows["wait_at_joint_rise"], {"at_least_one_packet/shorter": 10})
        selected = shared_timing(self.take, self.rows[1::2], frames=20)
        self.assertEqual((selected["linked"], selected["unresolved"]), (20, 10))
        self.assertEqual(selected["wait"], {"at_least_one_packet/shorter": 10, "unknown/shorter": 10})
        empty = shared_timing(self.take, [], frames=20)
        self.assertEqual((empty["linked"], empty["unresolved"]), (0, 0))

    def test_clip_at_the_second_aac_cut_even_when_the_tone_passes(self):
        # 47 AAC packets, one 1600-frame lead, then 100 ms of guard.
        start = 51_328
        length = 5120
        common = [start - 256, length]
        passed = [[0.05, 0.05, 0.0]] * 2
        weak = [[0.01, 0.05, 0.0]] * 2
        profile = {}
        for name in TRACKS:
            packet = gap(*common, 10_000_000)
            if name == "microphone":
                packet["upstream"] = dict(source=dict(xrun_delta=0))
            profile[name] = dict(status=["unseen"], gaps=[packet], unique=[length], ambiguous=0, unmatched=0)
        take = dict(pictures=60, segments=[dict(audio_packets=47, levels=[passed] * 8),
                                           dict(audio_packets=47, levels=[passed, weak])],
                    both_missing=length, ranges=[[common], [common]], missing=[length, length], profile=profile)
        rows = loss_windows(take, 2)
        self.assertEqual(rows[-2]["mix_start"], start)
        self.assertEqual(shared_timing(take)["linked"], length)
        self.assertEqual(shared_timing(take, rows)["linked"], 4864)
        self.assertEqual(shared_timing(take, [r for r in rows if r["passed"]])["linked"], 4800)
        self.assertEqual(shared_timing(take, [r for r in rows if not r["passed"]])["linked"], 64)

    def test_reject_shifted_counts_even_when_grand_total_matches(self):
        self.rows[1]["losses"][2] -= 1
        self.rows[3]["losses"][2] += 1
        with self.assertRaisesRegex(ValueError, "shared losses"):
            shared_timing(self.take, self.rows, frames=20)
        for invalid in (True, 49, 51):
            with self.assertRaisesRegex(ValueError, "shared positions"):
                shared_timing(dict(self.take, both_missing=invalid))

    def test_reject_double_counting_and_out_of_bounds_windows(self):
        for start in (False, -1, 0, 19, 1581):
            rows = [self.rows[0], dict(self.rows[0], mix_start=start)]
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "decoded windows"):
                shared_timing(self.take, rows, frames=20)
        for frames in (True, 0, -1, 10.5):
            with self.assertRaisesRegex(ValueError, "window length"):
                shared_timing(self.take, self.rows, frames=frames)


class SharedPositions(unittest.TestCase):
    @staticmethod
    def gap(start, frames, *, mic=False, wait=0, delta=0):
        node = dict(xrun_delta=delta)
        upstream = dict(source=node) if mic else dict(monitor=node, playback=dict(xrun_delta=None))
        return dict(input_gap_start=start, input_gap=frames, packet=480, wait_ns=wait, dequeue_ns=12_000_001,
                    capture=node, upstream=upstream)

    def test_revisited_positions_and_observed_samples_stay_unresolved(self):
        # System revisits 20..29, so only 10..19 and 30..49 have unique
        # evidence on both tracks. The mic received 50..59 before expiry.
        system = dict(status=["unseen"], gaps=[self.gap(20, 40, delta=1), self.gap(0, 30)])
        mic = dict(status=["unseen", "observed"], gaps=[self.gap(10, 50, mic=True, wait=10_000_000)])
        take = dict(ranges=[[[0, 60]], [[10, 40], [50, 10]]], both_missing=50,
                    profile=dict(system=system, microphone=mic))
        result = shared_timing(take)
        self.assertEqual((result["linked"], result["unresolved"], result["late_both"]), (30, 20, 30))
        self.assertEqual(result["wait"], {"shorter/at_least_one_packet": 30})
        self.assertEqual(result["capture"], {"steady/steady": 10, "rising/steady": 20})
        self.assertEqual(result["fixed"], result["capture"])
        take["both_missing"] = 29
        with self.assertRaisesRegex(ValueError, "shared positions"):
            shared_timing(take)

    def test_touching_boundaries_do_not_double_count_or_turn_unknown_into_zero(self):
        system = dict(status=["unseen"], gaps=[self.gap(0, 20), self.gap(20, 20, wait=None, delta=None)])
        mic = dict(status=["unseen"], gaps=[self.gap(20, 20, mic=True), self.gap(40, 20, mic=True)])
        mic["gaps"][0]["dequeue_ns"] = 12_000_000
        result = shared_timing(dict(ranges=[[[0, 40]], [[20, 40]]], both_missing=20,
                                    profile=dict(system=system, microphone=mic)))
        self.assertEqual(result["wait"], {"unknown/shorter": 20})
        self.assertEqual(result["capture"], {"unknown/steady": 20})
        self.assertEqual(result["late_both"], 0)
