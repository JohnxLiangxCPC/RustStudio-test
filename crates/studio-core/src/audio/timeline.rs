//! Align irregular 48 kHz packets to a common device clock without retaining
//! more than 200 ms. A presence bit is meaningful only inside the current
//! retention window. Clear skipped positions when advancing the window.

use super::{FRAMES, MixBlock};
use studio_media::Stereo;

mod interruptions;
pub use interruptions::{InterruptionStats, RecoveredWait};
mod recovery;
pub use recovery::SharedRecovery;
mod presence;
use presence::Presence;
mod late;
pub use late::LateFrames;
mod loss_window;
pub use loss_window::{LossWindow, RecentLoss};

const CAPACITY: usize = FRAMES * 20;

/// At most two contiguous regions for a retained range, in playback order.
fn regions(first: u64, len: usize) -> [std::ops::Range<usize>; 2] {
    debug_assert!(len <= CAPACITY);
    let start = (first % CAPACITY as u64) as usize;
    let head = len.min(CAPACITY - start);
    [start..start + head, 0..len - head]
}

/// Consecutive runs of missing stereo frames in requested output intervals.
/// Source-provided silence counts as present, even at a block boundary.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct GapStats {
    pub runs: u64,
    /// Absolute position of the first missing sample requested by the mixer.
    pub first_start: Option<u64>,
    /// Exclusive end of the newest corrected PCM at that first miss.
    /// None if no packet had reached this timeline yet.
    pub first_buffer_end: Option<u64>,
    /// Requested positions older than the retained history.
    pub expired: u64,
    /// Unfilled positions within the retained range before the newest PCM.
    pub holes: u64,
    /// Requested positions at or beyond the end of available input.
    pub underrun: u64,
    /// Uninterrupted missing frames at the end of the most recent read.
    pub current_frames: u64,
    /// Absolute start and length of the last missing run, even after recovery.
    pub latest_run: Option<(u64, u64)>,
    pub longest_frames: u64,
    /// Absolute start of the first longest run on the requested sample grid.
    pub longest_start: Option<u64>,
}

/// Availability mask for one requested 10 ms block, independent of sample
/// amplitudes. No samples or earlier masks are retained.
#[derive(Debug)]
pub struct BlockCoverage {
    first: u64,
    oldest: u64,
    latest: u64,
    missing: [u64; FRAMES.div_ceil(64)],
}

impl BlockCoverage {
    /// Read-time lower retention bound and exclusive end of corrected input.
    /// The cursor can advance beyond the latest input during an underrun.
    /// Positions below the lower bound are expired even in that case.
    pub fn retention_bounds(&self) -> (u64, u64) {
        (self.oldest, self.latest)
    }

    pub fn received(&self) -> usize {
        FRAMES
            - self
                .missing
                .iter()
                .map(|bits| bits.count_ones() as usize)
                .sum::<usize>()
    }

    /// Missing positions relative to this block, in playback order. Skip
    /// present frames without inspecting the sample data or allocating.
    pub fn missing_offsets(&self) -> impl Iterator<Item = usize> + '_ {
        self.missing
            .iter()
            .copied()
            .enumerate()
            .flat_map(|(word, mut bits)| {
                std::iter::from_fn(move || {
                    if bits == 0 {
                        return None;
                    }
                    let offset = bits.trailing_zeros() as usize;
                    bits &= bits - 1;
                    Some(word * 64 + offset)
                })
            })
    }

    /// Maximal missing intervals relative to this block, in playback order.
    /// A gap crossing a mask word boundary is still one interval.
    pub fn missing_ranges(&self) -> impl Iterator<Item = std::ops::Range<usize>> + '_ {
        let mut runs = self
            .missing
            .iter()
            .enumerate()
            .flat_map(|(word, &bits)| missing_runs((word * 64) as u64, bits))
            .peekable();
        std::iter::from_fn(move || {
            let mut run = runs.next()?;
            while let Some(next) = runs.next_if(|next| next.start == run.end) {
                run.end = next.end;
            }
            Some(run.start as usize..run.end as usize)
        })
    }

    /// Per-input and simultaneous losses in the first `frames` positions.
    /// A video interval can end inside a block whose tail belongs to the next one.
    pub fn prefix_losses(&self, other: &Self, frames: usize) -> Option<([u32; 2], u32)> {
        if self.first != other.first || frames > FRAMES {
            return None;
        }
        let mut missing = [0; 2];
        let mut both = 0;
        for word in 0..frames.div_ceil(64) {
            let valid = (frames - word * 64).min(64);
            let mask = u64::MAX >> (64 - valid);
            let left = self.missing[word] & mask;
            let right = other.missing[word] & mask;
            missing[0] += left.count_ones();
            missing[1] += right.count_ones();
            both += (left & right).count_ones();
        }
        Some((missing, both))
    }

    /// Count how the same positions changed between two observations.
    /// Rows describe the first snapshot and columns the later one. Both
    /// axes use [present, expired or consumed, hole, pending] in that order.
    /// Only the requested prefix contributes, even across a ring wrap.
    pub fn prefix_transitions(&self, later: &Self, frames: usize) -> Option<[[u16; 4]; 4]> {
        if self.first != later.first || frames > FRAMES {
            return None;
        }
        let mut counts = [[0; 4]; 4];
        for word in 0..frames.div_ceil(64) {
            let offset = word * 64;
            let valid = presence::prefix((frames - offset).min(64));
            let states = |block: &Self| {
                let before = |limit: u64| {
                    let n = limit
                        .saturating_sub(block.first)
                        .saturating_sub(offset as u64);
                    presence::prefix(n.min(64) as usize)
                };
                let missing = block.missing[word] & valid;
                let expired = before(block.oldest);
                let buffered = before(block.latest);
                [
                    valid & !missing,
                    missing & expired,
                    missing & !expired & buffered,
                    missing & !expired & !buffered,
                ]
            };
            let after = states(later);
            for (row, from) in counts.iter_mut().zip(states(self)) {
                if from != 0 {
                    for (count, to) in row.iter_mut().zip(after) {
                        *count += (from & to).count_ones() as u16;
                    }
                }
            }
        }
        Some(counts)
    }

    /// Count positions missing on both inputs, only for matching intervals.
    pub fn shared_missing(&self, other: &Self) -> Option<usize> {
        (self.first == other.first).then(|| {
            self.missing
                .iter()
                .zip(other.missing)
                .map(|(left, right)| (left & right).count_ones() as usize)
                .sum()
        })
    }
}

/// Read-time classification of missing stereo frames within one shared gap.
/// The three counts are mutually exclusive for each source.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct GapBreakdown {
    pub expired: u64,
    pub holes: u64,
    pub underrun: u64,
}

impl GapBreakdown {
    // Return both class boundaries so shared totals can split the opposite
    // input at exactly the same positions without rescanning the masks.
    fn add(&mut self, block: &BlockCoverage, start: u64, end: u64) -> (u64, u64) {
        // Use the same bounds as read_coverage, before later packets can
        // change a read-time underrun into a hole or an expired position.
        let retained = block.oldest.clamp(start, end);
        let pending = block.latest.clamp(retained, end);
        self.expired += retained - start;
        self.holes += pending - retained;
        self.underrun += end - pending;
        (retained, pending)
    }
}

/// Counts for every position missing from both inputs. Fields describe
/// the left input at read time. Each row classifies the right input over
/// exactly those positions, even when its retention window differs.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SharedLoss {
    pub expired: GapBreakdown,
    pub holes: GapBreakdown,
    pub underrun: GapBreakdown,
}

/// State of one missing input at the instant the mixer requested it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GapState {
    Expired,
    Hole,
    Underrun,
}

/// A contiguous portion of a simultaneous gap with unchanged read states.
/// Inputs are ordered as the left and right arguments of SharedGaps::observe.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SharedRead {
    pub range: std::ops::Range<u64>,
    pub states: [GapState; 2],
}

struct ReadTrace {
    spans: Vec<SharedRead>,
    overflow: bool,
}

impl ReadTrace {
    fn row(&mut self, left: GapState, start: u64, end: u64, right: (u64, u64)) {
        if start == end || self.overflow {
            return;
        }
        let (a, b) = right;
        self.push(start..a, [left, GapState::Expired]);
        // The existing joint hole trace accounts for the middle cell.
        if left != GapState::Hole {
            self.push(a..b, [left, GapState::Hole]);
        }
        self.push(b..end, [left, GapState::Underrun]);
    }

    fn push(&mut self, range: std::ops::Range<u64>, states: [GapState; 2]) {
        if range.is_empty() {
            return;
        }
        if let Some(last) = self.spans.last_mut()
            && last.range.end == range.start
            && last.states == states
        {
            last.range.end = range.end;
        } else if self.spans.len() < SharedGaps::TRACE_LIMIT {
            self.spans.push(SharedRead { range, states });
        } else {
            self.overflow = true;
        }
    }
}

/// Iterate set runs in one coverage word, including runs ending at bit 63.
fn missing_runs(base: u64, mut bits: u64) -> impl Iterator<Item = std::ops::Range<u64>> {
    std::iter::from_fn(move || {
        if bits == 0 {
            return None;
        }
        let offset = bits.trailing_zeros();
        let len = (bits >> offset).trailing_ones();
        bits &= u64::MAX.checked_shl(offset + len).unwrap_or(0);
        let start = base + u64::from(offset);
        Some(start..start + u64::from(len))
    })
}

/// Consecutive positions missing on either or both inputs before gain. Keep only
/// indices and counters, never PCM or earlier block masks.
#[derive(Default)]
pub struct SharedGaps {
    interruptions: interruptions::Tracker,
    mix_origin: Option<u64>,
    incomplete: std::ops::Range<u64>,
    longest_incomplete: std::ops::Range<u64>,
    current: std::ops::Range<u64>,
    longest: std::ops::Range<u64>,
    current_counts: [GapBreakdown; 2],
    longest_counts: [GapBreakdown; 2],
    recovery: Option<recovery::Tracker>,
    totals: SharedLoss,
    trace: Option<Vec<std::ops::Range<u64>>>,
    buffered_holes: Option<Vec<std::ops::Range<u64>>>,
    other_reads: Option<ReadTrace>,
    trace_limit: usize,
    omitted: u64,
}

impl SharedGaps {
    const TRACE_LIMIT: usize = 64;

    /// Retain the first 64 simultaneous gaps in observation order. Allocate
    /// before mixing, never while processing a block. Default tracking has no trace.
    pub fn traced() -> Self {
        Self {
            buffered_holes: Some(Vec::with_capacity(Self::TRACE_LIMIT)),
            other_reads: Some(ReadTrace {
                spans: Vec::with_capacity(Self::TRACE_LIMIT),
                overflow: false,
            }),
            ..Self::with_limit(Self::TRACE_LIMIT)
        }
    }

    /// The per-input mix trace keeps up to 512 ranges independently
    /// of the shorter shared and packet histories.
    pub fn traced_input() -> Self {
        Self::with_limit(512)
    }

    fn with_limit(trace_limit: usize) -> Self {
        Self {
            trace_limit,
            trace: Some(Vec::with_capacity(trace_limit)),
            ..Self::default()
        }
    }

    /// Absolute, half-open frame ranges and the number of *runs* omitted.
    /// The last retained run can keep growing across block boundaries.
    pub fn trace(&self) -> Option<(&[std::ops::Range<u64>], u64)> {
        Some((self.trace.as_deref()?, self.omitted))
    }

    /// Positions missing inside both retention windows at the time of the
    /// read. Only expose complete observations on a continuous mixer clock.
    pub fn shared_hole_ranges(&self) -> Option<&[std::ops::Range<u64>]> {
        let ranges = self.buffered_holes.as_deref()?;
        let count = ranges.iter().map(|r| r.end - r.start).sum::<u64>();
        (self.mix_origin.is_some() && self.omitted == 0 && count == self.totals.holes.holes)
            .then_some(ranges)
    }

    /// All shared missing positions outside shared_hole_ranges(), classified
    /// at read time. None if either list is incomplete or reads skipped time.
    pub fn shared_reads_outside_holes(&self) -> Option<&[SharedRead]> {
        self.shared_hole_ranges()?;
        let reads = self.other_reads.as_ref()?;
        (!reads.overflow).then_some(&reads.spans)
    }

    /// Count this block's common misses and extend runs across adjacent blocks.
    /// Both inputs must cover the same representable interval.
    pub fn observe(&mut self, left: &BlockCoverage, right: &BlockCoverage) -> Option<usize> {
        self.observe_pair(left, right, None)
    }

    /// Observe the two matching pre-gain blocks as well as their coverage.
    /// Retain only leading zero counts for confirmed returns.
    /// Inputs are ordered system, microphone.
    pub fn observe_with_pcm(
        &mut self,
        left: &BlockCoverage,
        right: &BlockCoverage,
        pcm: &[MixBlock; 2],
    ) -> Option<usize> {
        self.observe_pair(left, right, Some(pcm))
    }

    fn observe_pair(
        &mut self,
        left: &BlockCoverage,
        right: &BlockCoverage,
        pcm: Option<&[MixBlock; 2]>,
    ) -> Option<usize> {
        if left.first != right.first {
            return None;
        }
        let end = left.first.checked_add(FRAMES as u64)?;
        let previous = self.longest.clone();
        // The first complete read always ends above zero. Once a read is
        // skipped or replayed, absolute ranges no longer map to mix offsets.
        if self.incomplete.end == 0 {
            self.mix_origin = Some(left.first);
        } else if self.incomplete.end != left.first {
            self.mix_origin = None;
        }
        if self.incomplete.end != left.first {
            self.interruptions.discontinuity();
            self.incomplete = left.first..left.first;
        }
        let mut missing = 0;
        for (word, (a, b)) in left.missing.iter().zip(right.missing).enumerate() {
            let base = left.first + word as u64 * 64;
            // A handoff from one missing input to the other can continue
            // a single interruption even without any simultaneous loss.
            for run in missing_runs(base, a | b) {
                self.interruptions.miss(&run, left.first, pcm);
                if self.incomplete.end != run.start {
                    self.incomplete.start = run.start;
                }
                self.incomplete.end = run.end;
                if self.incomplete.end - self.incomplete.start
                    > self.longest_incomplete.end - self.longest_incomplete.start
                {
                    self.longest_incomplete = self.incomplete.clone();
                }
            }
            // The first miss can close an earlier wait. All misses in
            // this word then belong together (64 frames < 10 ms).
            if a | b != 0 {
                self.interruptions.missing_word(base, *a, b);
            }
            for run in missing_runs(base, a & b) {
                let start = run.start;
                let new_gap = self.current.is_empty() || self.current.end != start;
                if let Some(trace) = &mut self.trace {
                    if new_gap {
                        if trace.len() < self.trace_limit {
                            trace.push(run.clone());
                        } else {
                            self.omitted += 1;
                        }
                    } else if self.omitted == 0 {
                        trace.last_mut().expect("continuation of a traced gap").end = run.end;
                    }
                }
                if new_gap {
                    self.current.start = start;
                    self.current_counts = Default::default();
                }
                self.current.end = run.end;
                let (retained, pending) = self.current_counts[0].add(left, start, self.current.end);
                self.current_counts[1].add(right, start, self.current.end);
                let early = self.totals.expired.add(right, start, retained);
                let (first, end) = self.totals.holes.add(right, retained, pending);
                if first < end
                    && let Some(holes) = &mut self.buffered_holes
                {
                    if let Some(last) = holes.last_mut().filter(|r| r.end == first) {
                        last.end = end;
                    } else if holes.len() < Self::TRACE_LIMIT {
                        holes.push(first..end);
                    }
                }
                let late = self.totals.underrun.add(right, pending, self.current.end);
                if let Some(reads) = &mut self.other_reads {
                    reads.row(GapState::Expired, start, retained, early);
                    reads.row(GapState::Hole, retained, pending, (first, end));
                    reads.row(GapState::Underrun, pending, self.current.end, late);
                }
                if self.current.end - self.current.start > self.longest.end - self.longest.start {
                    self.longest = self.current.clone();
                    self.longest_counts = self.current_counts;
                }
                missing += (run.end - start) as usize;
            }
        }
        self.interruptions.advance(end, left.first, pcm);
        if self.incomplete.end != end {
            self.incomplete = end..end;
        }
        if self.longest != previous {
            self.recovery = Some(recovery::Tracker::new(left.first, self.longest.end));
        }
        if let Some(tracker) = &mut self.recovery
            && !tracker.observe(left, right, end)
        {
            self.recovery = None;
        }
        Some(missing)
    }

    /// First sustained input coverage after the longest simultaneous gap.
    /// Unavailable before a gap or if reads skipped time during recovery.
    pub fn recovery(&self) -> Option<SharedRecovery> {
        Some(self.recovery.as_ref()?.snapshot(self.longest.end))
    }

    /// All observed interruptions, including those beyond the trace limit.
    /// Skipped reads leave an unconfirmed episode in the totals.
    pub fn interruptions(&self) -> InterruptionStats {
        self.interruptions.stats
    }

    /// First longest confirmed interruption, relative to the first paired
    /// read, and the number of complete frames within that wait. Its end is
    /// the first frame of the confirming 10 ms window. Returns None after
    /// a discontinuous read or before any interruption has recovered.
    pub fn longest_confirmed_wait(&self) -> Option<(std::ops::Range<u64>, u64)> {
        let wait = self.longest_confirmed_wait_detail()?;
        Some((wait.span, wait.brief_frames))
    }

    /// As for longest_confirmed_wait, with separate counts by input.
    pub fn longest_confirmed_wait_detail(&self) -> Option<RecoveredWait> {
        let origin = self.mix_origin?;
        let mut wait = self.interruptions.longest.clone()?;
        wait.span = wait.span.start - origin..wait.span.end - origin;
        for frame in wait.input_returns.iter_mut().flatten() {
            *frame -= origin;
        }
        Some(wait)
    }

    /// Length of the trailing run with at least one input missing.
    pub fn current_incomplete_frames(&self) -> u64 {
        self.incomplete.end - self.incomplete.start
    }

    /// First longest interval where at least one input lacked PCM.
    /// The affected input may change within this absolute frame range.
    pub fn longest_incomplete(&self) -> Option<std::ops::Range<u64>> {
        (!self.longest_incomplete.is_empty()).then(|| self.longest_incomplete.clone())
    }

    /// Session totals across all observed pairs of aligned blocks.
    pub fn totals(&self) -> SharedLoss {
        self.totals
    }

    /// Per-input counts for exactly the interval returned by longest().
    /// All zeros before the first simultaneous loss.
    pub fn longest_breakdown(&self) -> [GapBreakdown; 2] {
        self.longest_counts
    }

    /// Most recently observed simultaneous gap, in absolute 48 kHz stereo
    /// frames. A subsequent complete block leaves this interval unchanged.
    pub fn latest(&self) -> Option<std::ops::Range<u64>> {
        (!self.current.is_empty()).then(|| self.current.clone())
    }

    /// First longest common gap, in absolute 48 kHz stereo frames.
    pub fn longest(&self) -> Option<std::ops::Range<u64>> {
        (!self.longest.is_empty()).then(|| self.longest.clone())
    }
}

/// Positions of clock-rejected input at its original timestamps, compared
/// with corrected PCM at the instant of rejection. Counts include repeated
/// attempts. No samples are retained and no future mix outcome is implied.
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct RejectionStats {
    pub consumed: u64,
    pub expired: u64,
    pub holes: u64,
    pub beyond: u64,
    pub equal: u64,
    pub left_differs: u64,
    pub right_differs: u64,
    pub both_differ: u64,
}

pub struct TimelineBuffer {
    samples: Box<[Stereo]>,
    present: Presence,
    consumed: u64,
    latest: u64,
    gaps: GapStats,
    recovery: recovery::InputRecovery,
    late: late::Tracker,
}

impl Default for TimelineBuffer {
    fn default() -> Self {
        Self {
            samples: vec![[0.0; 2]; CAPACITY].into_boxed_slice(),
            present: Presence::default(),
            consumed: 0,
            latest: 0,
            gaps: GapStats::default(),
            recovery: recovery::InputRecovery::default(),
            late: late::Tracker::default(),
        }
    }
}

impl TimelineBuffer {
    pub(super) fn compare_rejected(
        &self,
        first: u64,
        samples: &[Stereo],
        counts: &mut RejectionStats,
    ) {
        let oldest = self.latest.saturating_sub(CAPACITY as u64);
        for (offset, sample) in samples.iter().enumerate() {
            let position = first.saturating_add(offset as u64);
            if position < self.consumed {
                counts.consumed += 1;
            } else if position < oldest {
                counts.expired += 1;
            } else if position >= self.latest {
                counts.beyond += 1;
            } else {
                let slot = (position % CAPACITY as u64) as usize;
                if !self.present.contains(slot) {
                    counts.holes += 1;
                    continue;
                }
                let [left, right] = self.samples[slot];
                match (left != sample[0], right != sample[1]) {
                    (false, false) => counts.equal += 1,
                    (true, false) => counts.left_differs += 1,
                    (false, true) => counts.right_differs += 1,
                    (true, true) => counts.both_differ += 1,
                }
            }
        }
    }

    pub fn gaps(&self) -> GapStats {
        self.gaps
    }

    /// Delay in frames from this input's first longest gap end to the
    /// first confirmed 50 ms of uninterrupted data. None before a gap
    /// or while continuous coverage remains unconfirmed.
    pub fn recovery_delay(&self) -> Option<u64> {
        match self.recovery {
            recovery::InputRecovery::Confirmed(delay) => Some(delay),
            _ => None,
        }
    }

    /// A subset of read-time underruns matched by subsequent pushes.
    pub fn late_frames(&self) -> LateFrames {
        self.late.counts
    }

    /// A new clock sequence supersedes the old one from its first packet.
    /// Clear the discarded tail before moving the retention window back:
    /// the same slots now refer to earlier, possibly never received samples.
    pub(super) fn truncate_after(&mut self, end: u64) {
        if end < self.latest {
            let discarded = (self.latest - end).min(CAPACITY as u64) as usize;
            for range in regions(end, discarded) {
                self.present.mark(range, false);
            }
            self.latest = end;
        }
    }

    /// Both sources must map timestamps to the same 48 kHz epoch.
    /// Late or superseded samples are ignored. Returns the accepted count.
    pub fn push(&mut self, first: u64, samples: &[Stereo]) -> usize {
        let Some(end) = first.checked_add(samples.len() as u64) else {
            return 0;
        };
        if first < self.consumed {
            self.late.observe(first, end, self.consumed);
        }
        if samples.is_empty() || end <= self.consumed {
            return 0;
        }
        // For a forward jump, reused ring positions may still contain
        // samples from a prior lap. The packet overwrites its own range.
        // Late packets fill holes without disturbing newer samples.
        if first > self.latest && self.latest != 0 {
            let gap = (first - self.latest).min(CAPACITY as u64) as usize;
            for range in regions(self.latest, gap) {
                self.present.mark(range, false);
            }
        }
        self.latest = self.latest.max(end);
        let oldest = self
            .consumed
            .max(self.latest.saturating_sub(CAPACITY as u64));
        let start = first.max(oldest);
        if start >= end {
            return 0;
        }
        let mut rest = &samples[(start - first) as usize..];
        for range in regions(start, rest.len()) {
            let (part, tail) = rest.split_at(range.len());
            self.samples[range.clone()].copy_from_slice(part);
            self.present.mark(range, true);
            rest = tail;
        }
        (end - start) as usize
    }

    /// Pull a non-overlapping 10 ms interval. Return the number of real
    /// frames, leaving silence for every missing or expired frame.
    pub fn read(&mut self, first: u64, output: &mut MixBlock) -> usize {
        self.read_coverage(first, output).received()
    }

    pub(super) fn consumed(&self) -> u64 {
        self.consumed
    }

    pub(super) fn unread_coverage(&self) -> Option<BlockCoverage> {
        if self.consumed == 0 {
            return None;
        }
        self.consumed.checked_add(FRAMES as u64)?;
        Some(self.peek_coverage(self.consumed))
    }

    /// Inspect the current availability without consuming samples, advancing
    /// the mix cursor or counting gaps and late arrivals.
    pub fn peek_coverage(&self, first: u64) -> BlockCoverage {
        let oldest = self
            .consumed
            .max(self.latest.saturating_sub(CAPACITY as u64));
        BlockCoverage {
            first,
            oldest,
            latest: self.latest,
            missing: self.present.missing(first, oldest, self.latest),
        }
    }

    pub fn read_coverage(&mut self, first: u64, output: &mut MixBlock) -> BlockCoverage {
        let coverage = self.peek_coverage(first);
        let oldest = coverage.oldest;
        if first > self.consumed {
            // A skipped interval cannot extend the prior run or prove recovery.
            if matches!(self.recovery, recovery::InputRecovery::Seeking) {
                self.recovery = recovery::InputRecovery::Idle;
            }
            self.gaps.current_frames = 0;
        }
        let copy_samples = |output: &mut MixBlock| {
            let [head, tail] = regions(first, FRAMES);
            let (left, right) = output.split_at_mut(head.len());
            left.copy_from_slice(&self.samples[head]);
            right.copy_from_slice(&self.samples[tail]);
        };
        if coverage.missing.iter().all(|&word| word == 0) {
            copy_samples(output);
            self.gaps.current_frames = 0;
            self.consumed = first + FRAMES as u64;
            self.recovery.confirm(self.consumed, &self.gaps);
            return coverage;
        }

        let mut cursor = self.consumed.saturating_sub(first);
        let mut origin = first
            .max(self.consumed)
            .saturating_sub(self.gaps.current_frames);
        if coverage.missing == presence::ALL_MISSING {
            // Skip stale PCM entirely. One contiguous gap can cross the
            // retention boundary, and an overlapping read only adds its tail.
            output.fill([0.0; 2]);
            if cursor < FRAMES as u64 {
                self.record_gap(
                    first.max(self.consumed),
                    FRAMES as u64 - cursor,
                    oldest,
                    origin,
                );
                self.consumed = first.saturating_add(FRAMES as u64);
            }
            return coverage;
        }
        copy_samples(output);
        // Masks also cover expired and already consumed samples. Silence
        // every absent position, but charge only the new part of a read.
        for (word, &bits) in coverage.missing.iter().enumerate() {
            for run in missing_runs(word as u64 * 64, bits) {
                output[run.start as usize..run.end as usize].fill([0.0; 2]);
                if run.end <= cursor {
                    continue;
                }
                if run.start > cursor {
                    origin = first.saturating_add(run.start);
                    self.gaps.current_frames = 0;
                }
                let start = run.start.max(cursor);
                self.record_gap(first.saturating_add(start), run.end - start, oldest, origin);
                cursor = run.end;
            }
        }
        if cursor < FRAMES as u64 {
            self.gaps.current_frames = 0;
        }
        self.consumed = self.consumed.max(first.saturating_add(FRAMES as u64));
        self.recovery.confirm(self.consumed, &self.gaps);
        coverage
    }

    fn record_gap(&mut self, start: u64, len: u64, oldest: u64, origin: u64) {
        let gaps = &mut self.gaps;
        if gaps.current_frames == 0 {
            self.recovery.confirm(start, gaps);
        }
        if gaps.first_start.is_none() {
            gaps.first_start = Some(start);
            gaps.first_buffer_end = (self.latest != 0).then_some(self.latest);
        }
        // One contiguous run can cross both retention boundaries.
        let expired = oldest.saturating_sub(start).min(len);
        let buffered = self.latest.saturating_sub(start).clamp(expired, len);
        gaps.expired = gaps.expired.saturating_add(expired);
        gaps.holes = gaps.holes.saturating_add(buffered - expired);
        gaps.underrun = gaps.underrun.saturating_add(len - buffered);
        if buffered < len {
            self.late
                .miss(start.saturating_add(buffered), start.saturating_add(len));
        }
        if gaps.current_frames == 0 {
            gaps.runs = gaps.runs.saturating_add(1);
        }
        gaps.current_frames = gaps.current_frames.saturating_add(len);
        gaps.latest_run = Some((origin, gaps.current_frames));
        if gaps.current_frames > gaps.longest_frames {
            gaps.longest_frames = gaps.current_frames;
            gaps.longest_start = Some(origin);
            self.recovery = recovery::InputRecovery::Seeking;
        }
    }
}

#[cfg(test)]
mod shared_hole_tests {
    use super::*;

    fn block(first: u64, oldest: u64, latest: u64) -> BlockCoverage {
        let mut missing = [0; FRAMES.div_ceil(64)];
        for i in 0..FRAMES {
            missing[i / 64] |= 1 << (i % 64);
        }
        BlockCoverage {
            first,
            oldest,
            latest,
            missing,
        }
    }

    #[test]
    fn shared_read_states_follow_both_retention_edges_and_merge_across_blocks() {
        use GapState::*;
        let mut gaps = SharedGaps::traced();
        let a = block(0, 7, 140);
        let b = block(0, 85, 321);
        gaps.observe(&a, &b).unwrap();
        // The next read sees newer input through frame 756. A change of
        // state does not require a received frame between the two runs.
        gaps.observe(&block(480, 7, 757), &block(480, 85, 757))
            .unwrap();
        let reads = gaps.shared_reads_outside_holes().unwrap();
        let actual: Vec<_> = reads.iter().map(|r| (r.range.clone(), r.states)).collect();
        assert_eq!(
            actual,
            vec![
                (0..7, [Expired, Expired]),
                (7..85, [Hole, Expired]),
                (140..321, [Underrun, Hole]),
                (321..480, [Underrun, Underrun]),
                (757..960, [Underrun, Underrun]),
            ]
        );
        assert_eq!(gaps.shared_hole_ranges().unwrap(), &[85..140, 480..757]);
        gaps.observe(&a, &b).unwrap();
        assert!(gaps.shared_reads_outside_holes().is_none());
    }

    #[test]
    fn shared_read_states_distinguish_identical_missing_masks_and_hole_counts() {
        use GapState::*;
        // A 3,328-frame loss starts 203 frames into a block, leaving
        // 277 + 480 frames before both buffers have data past the gap.
        for (early, state) in [(false, Underrun), (true, Hole)] {
            let mut gaps = SharedGaps::traced();
            let mut system = TimelineBuffer::default();
            let mut mic = TimelineBuffer::default();
            let mut out = [[0.; 2]; FRAMES];
            let mic_at = if early { 0 } else { 960 };
            for buffer in [&mut system, &mut mic] {
                buffer.push(0, &[[0.; 2]; 203]);
            }
            for first in (0..3840).step_by(FRAMES) {
                if first == 960 {
                    system.push(3531, &[[0.; 2]; 309]);
                }
                if first == mic_at {
                    mic.push(3531, &[[0.; 2]; 309]);
                }
                let a = system.read_coverage(first, &mut out);
                let b = mic.read_coverage(first, &mut out);
                gaps.observe(&a, &b).unwrap();
            }
            let reads = gaps.shared_reads_outside_holes().unwrap();
            assert_eq!(
                reads,
                &[SharedRead {
                    range: 203..960,
                    states: [Underrun, state]
                }]
            );
            assert_eq!(gaps.shared_hole_ranges().unwrap()[0], 960..3531);
            assert_eq!(gaps.totals().holes.holes, 2571);
        }
    }

    #[test]
    fn shared_read_states_match_each_frame_in_both_input_orders() {
        use GapState::*;
        for swap in [false, true] {
            let mut gaps = SharedGaps::traced();
            for (i, (left, right)) in [(200, 75), (0, 480), (480, 0), (280, 280)]
                .into_iter()
                .enumerate()
            {
                let first = i as u64 * FRAMES as u64;
                let a = block(first, first + left, first + 310);
                let b = block(first, first + right, first + 280);
                let (a, b) = if swap { (b, a) } else { (a, b) };
                gaps.observe(&a, &b).unwrap();
                let holes = gaps.shared_hole_ranges().unwrap();
                let reads = gaps.shared_reads_outside_holes().unwrap();
                for t in first..first + FRAMES as u64 {
                    let expected = [&a, &b].map(|input| {
                        if t < input.oldest {
                            Expired
                        } else if t >= input.latest {
                            Underrun
                        } else {
                            Hole
                        }
                    });
                    let mut states = reads
                        .iter()
                        .filter(|r| r.range.contains(&t))
                        .map(|r| r.states)
                        .chain(
                            holes
                                .iter()
                                .filter(|r| r.contains(&t))
                                .map(|_| [Hole, Hole]),
                        );
                    assert_eq!(states.next(), Some(expected));
                    assert_eq!(states.next(), None);
                }
            }
        }
    }

    #[test]
    fn input_trace_holds_512_ranges_and_marks_the_next_omitted() {
        let mut gaps = SharedGaps::traced_input();
        let capacity = gaps.trace.as_ref().unwrap().capacity();
        for i in 0..513 {
            let first = i * FRAMES as u64;
            let mut a = block(first, first, first + FRAMES as u64);
            a.missing[0] &= !1;
            gaps.observe(&a, &a).unwrap();
            let (ranges, omitted) = gaps.trace().unwrap();
            assert_eq!(ranges.len(), (i as usize + 1).min(512));
            assert_eq!(omitted, u64::from(i == 512));
        }
        assert_eq!(gaps.trace.as_ref().unwrap().capacity(), capacity);
    }

    #[test]
    fn shared_read_states_keep_partial_lists_private_without_losing_joint_holes() {
        let mut gaps = SharedGaps::traced();
        let capacity = gaps.other_reads.as_ref().unwrap().spans.capacity();
        for i in 0..=SharedGaps::TRACE_LIMIT {
            let first = i as u64 * FRAMES as u64;
            let a = block(first, first, first);
            let b = block(first, first, first + (i % 2) as u64 * FRAMES as u64);
            gaps.observe(&a, &b).unwrap();
        }
        assert!(gaps.shared_hole_ranges().unwrap().is_empty());
        assert!(gaps.shared_reads_outside_holes().is_none());
        assert_eq!(gaps.other_reads.unwrap().spans.capacity(), capacity);
        assert!(SharedGaps::default().other_reads.is_none());
    }

    #[test]
    fn shared_hole_ranges_clip_each_read_and_merge_across_words_and_blocks() {
        let mut gaps = SharedGaps::traced();
        assert_eq!(gaps.shared_hole_ranges(), None);
        let a = block(10, 42, 600);
        let b = block(10, 75, 500);
        gaps.observe(&a, &b).unwrap();
        gaps.observe(&block(490, 100, 800), &block(490, 80, 746))
            .unwrap();
        let (range, rest) = gaps.shared_hole_ranges().unwrap().split_first().unwrap();
        assert_eq!(*range, 75..746);
        assert!(rest.is_empty());
        assert_eq!(gaps.totals().holes.holes, 671);
        gaps.observe(&a, &b).unwrap();
        assert_eq!(gaps.shared_hole_ranges(), None);
        let mut ordinary = SharedGaps::default();
        ordinary.observe(&a, &b).unwrap();
        assert!(ordinary.buffered_holes.is_none());
        assert_eq!(ordinary.shared_hole_ranges(), None);
    }

    #[test]
    fn shared_hole_ranges_never_publish_a_partial_list_in_one_long_gap() {
        let mut gaps = SharedGaps::traced();
        let capacity = gaps.buffered_holes.as_ref().unwrap().capacity();
        for i in 0..=SharedGaps::TRACE_LIMIT {
            let start = i as u64 * FRAMES as u64;
            let a = block(start, 0, start + 128);
            gaps.observe(&a, &a).unwrap();
            if i < SharedGaps::TRACE_LIMIT {
                assert_eq!(gaps.shared_hole_ranges().unwrap().len(), i + 1);
            }
        }
        assert_eq!(gaps.trace().unwrap().0.len(), 1);
        assert_eq!(gaps.shared_hole_ranges(), None);
        assert_eq!(gaps.buffered_holes.as_ref().unwrap().capacity(), capacity);
        assert_eq!(gaps.totals().holes.holes, 65 * 128);
    }
}
