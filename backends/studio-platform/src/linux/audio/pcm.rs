//! Bounded PCM storage. The process callback appends to preallocated
//! memory. Only owned samples and timestamps cross to the mixing thread.
use super::{BufferHeader, DispatchSample, EmptySpan, Endpoint, GapReasons, Packet, Stamp};
use pipewire::spa::utils::Fraction;
use std::time::Instant;
use studio_media::{SAMPLE_RATE, Stereo};

const MAX_FRAMES: usize = SAMPLE_RATE as usize / 5;
const MAX_PACKETS: usize = 128;

/// Sizes at the first failed transfer from the native worker to the mixer.
/// Frames are stereo pairs at 48 kHz. No samples from this transfer are delivered.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DispatchOverflow {
    pub endpoint: Endpoint,
    pub queued_frames: usize,
    pub incoming_frames: usize,
    pub queued_packets: usize,
    pub incoming_packets: usize,
}

impl std::fmt::Display for DispatchOverflow {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let source = match self.endpoint {
            Endpoint::System => "system",
            Endpoint::Microphone => "microphone",
        };
        write!(
            f,
            "PipeWire audio dispatch queue full ({source}, queued + incoming {} + {} frames, {} + {} packets)",
            self.queued_frames, self.incoming_frames, self.queued_packets, self.incoming_packets
        )
    }
}

impl std::error::Error for DispatchOverflow {}

/// Metadata of a packet still in the shared queue after a clean worker join.
/// Its samples have never been delivered to the consumer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PendingPacket {
    pub first_sample: u64,
    pub frames: usize,
    pub dequeued: Instant,
    pub history_key: Option<super::DispatchKey>,
    /// Queue lock acquired just before this batch was transferred.
    pub dispatch: Instant,
}

/// Only the last native packet before a private queue observation. No PCM.
#[doc(hidden)]
#[derive(Clone, Copy)]
pub struct QueueAnchor {
    endpoint: Endpoint,
    next: Option<u64>,
    graph: GraphTime,
    dequeued: Instant,
    scheduler: Option<DispatchSample>,
}

impl From<&Packet<'_>> for QueueAnchor {
    fn from(packet: &Packet<'_>) -> Self {
        Self {
            endpoint: packet.endpoint,
            next: packet.first_sample.checked_add(packet.samples.len() as u64),
            graph: packet.graph,
            dequeued: packet.dequeued,
            scheduler: packet.scheduler,
        }
    }
}

/// All positions are relative to the expected beginning of this queue.
pub(super) struct RejectedPacket {
    index: usize,
    expected: u64,
    actual: i128,
    frames: usize,
    reasons: GapReasons,
    available: u32,
    pub(super) cycles: Option<[u64; 2]>,
    tick_frames: Option<u64>,
    dequeue_ns: Option<u128>,
    scheduler: Option<super::DispatchTiming>,
}

impl std::fmt::Display for RejectedPacket {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "packet={} expected={} actual={} frames={} reasons={} available={}",
            self.index + 1,
            self.expected,
            self.actual,
            self.frames,
            self.reasons,
            self.available
        )?;
        fn field<T: std::fmt::Display>(
            f: &mut std::fmt::Formatter<'_>,
            name: &str,
            value: Option<T>,
        ) -> std::fmt::Result {
            match value {
                Some(v) => write!(f, " {name}={v}"),
                None => write!(f, " {name}=unknown"),
            }
        }
        field(
            f,
            "cycle_delta",
            self.cycles.map(|[a, b]| i128::from(b) - i128::from(a)),
        )?;
        field(f, "tick_frames", self.tick_frames)?;
        field(f, "dequeue_ns", self.dequeue_ns)?;
        field(
            f,
            "elapsed_ns",
            self.scheduler.map(|s| s.elapsed.as_nanos()),
        )?;
        field(f, "runtime_ns", self.scheduler.map(|s| s.runtime_ns))?;
        field(f, "runnable_ns", self.scheduler.map(|s| s.runnable_wait_ns))
    }
}

struct Span {
    #[cfg(feature = "linux-pipewire-verify")]
    order: super::PacketOrder,
    header: BufferHeader,
    dequeued: Instant,
    requeued: Instant,
    dispatch: Instant,
    scheduler: Option<DispatchSample>,
    stamp: Stamp,
    end: usize,
    reasons: GapReasons,
    empty_span: EmptySpan,
}

/// Queue contents immediately before a successful worker transfer.
/// The PCM batch limits fit in 16 bits even at the maximum backlog.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct BatchTransfer {
    pub queued_packets: u16,
    pub queued_frames: u16,
    pub incoming_packets: u16,
    pub incoming_frames: u16,
}

impl BatchTransfer {
    pub(super) fn snapshot(queued: &Batch, incoming: &Batch) -> Self {
        const {
            assert!(MAX_FRAMES <= u16::MAX as usize);
        }
        Self {
            queued_packets: queued.packet_count(),
            queued_frames: queued.pcm.len() as u16,
            incoming_packets: incoming.packet_count(),
            incoming_frames: incoming.pcm.len() as u16,
        }
    }
}

pub(super) struct Batch {
    // Producer-only lower bound. It must stay with the stream on transfer.
    first_allowed: u64,
    pcm: Vec<Stereo>,
    // Keep original channel words in little-endian stereo order independently
    // of float decoding. Never serialize samples or read a returned lease.
    #[cfg(feature = "linux-pipewire-verify")]
    original: Vec<[u8; 8]>,
    // Only the source owns these counters. Exchange packet storage, never
    // the producer's counters, even when the destination is empty.
    #[cfg(feature = "linux-pipewire-verify")]
    counters: super::PacketOrder,
    spans: Vec<Span>,
    pub gap: GapReasons,
    pub empty_span: EmptySpan,
}

/// Samples copied out of a native lease, still invisible to the mixer.
#[must_use]
pub(super) struct Copied<'a> {
    batch: &'a mut Batch,
    committed: usize,
    #[cfg(feature = "linux-pipewire-verify")]
    hold_cpu: Option<super::HoldCpu>,
}

impl Copied<'_> {
    #[cfg(feature = "linux-pipewire-verify")]
    pub(super) fn with_hold_cpu(mut self, sample: Option<super::HoldCpu>) -> Self {
        self.hold_cpu = sample;
        self
    }

    pub fn commit(
        mut self,
        stamp: Stamp,
        dequeued: Instant,
        requeued: Instant,
        header: BufferHeader,
    ) -> Result<(), &'static str> {
        let samples = &self.batch.pcm[self.committed..];
        // A valid packet needs every lane checked. A non-short-circuiting
        // reduction lets LLVM vectorize this bounded pass over owned PCM.
        let finite = samples
            .as_flattened()
            .iter()
            .fold(true, |valid, sample| valid & sample.is_finite());
        if !finite {
            return Err("non-finite PipeWire sample");
        }
        // A later native poll can still dequeue audio from the preview.
        // A signed device delay can put either timestamp ahead of the other.
        // Drop rolls back only this packet, preserving earlier fresh PCM.
        if stamp.first.min(stamp.graph.cycle) < self.batch.first_allowed {
            self.batch.gap = GapReasons::default();
            self.batch.empty_span = EmptySpan::None;
            return Ok(());
        }
        self.committed = self.batch.pcm.len();
        #[cfg(feature = "linux-pipewire-verify")]
        {
            self.batch.counters.accepted += 1;
        }
        self.batch.spans.push(Span {
            #[cfg(feature = "linux-pipewire-verify")]
            order: super::PacketOrder {
                published: 0,
                hold_cpu: self.hold_cpu,
                ..self.batch.counters
            },
            header,
            dequeued,
            requeued,
            dispatch: requeued,
            scheduler: None,
            stamp,
            end: self.committed,
            reasons: std::mem::take(&mut self.batch.gap),
            empty_span: std::mem::take(&mut self.batch.empty_span),
        });
        Ok(())
    }
}

impl Drop for Copied<'_> {
    fn drop(&mut self) {
        // Both invalid and abandoned packets leave prior PCM and gap state intact.
        self.batch.pcm.truncate(self.committed);
        #[cfg(feature = "linux-pipewire-verify")]
        self.batch.original.truncate(self.committed);
    }
}

impl Batch {
    pub fn new() -> Self {
        Self {
            first_allowed: 0,
            pcm: Vec::with_capacity(MAX_FRAMES),
            #[cfg(feature = "linux-pipewire-verify")]
            original: Vec::with_capacity(MAX_FRAMES),
            #[cfg(feature = "linux-pipewire-verify")]
            counters: super::PacketOrder::default(),
            spans: Vec::with_capacity(MAX_PACKETS),
            gap: GapReasons::default(),
            empty_span: EmptySpan::None,
        }
    }

    #[cfg(feature = "linux-pipewire-verify")]
    pub(super) fn note_dequeue(&mut self, before: Option<GraphTime>) -> u64 {
        self.counters.before_dequeue = before;
        self.counters.dequeued += 1;
        self.counters.storage = None;
        self.counters.dequeued
    }

    #[cfg(feature = "linux-pipewire-verify")]
    pub(super) fn note_storage(&mut self, storage: Option<super::StorageIds>) {
        self.counters.storage = storage;
    }

    #[cfg(test)]
    pub fn append(&mut self, first: u64, bytes: &[u8]) -> Result<(), &'static str> {
        let now = Instant::now();
        #[cfg(feature = "linux-pipewire-verify")]
        self.note_dequeue(None);
        self.copy_samples(bytes)?.commit(
            Stamp {
                first,
                graph: GraphTime {
                    cycle: first,
                    ..GraphTime::default()
                },
                ..Stamp::default()
            },
            now,
            now,
            BufferHeader::Missing,
        )
    }

    #[cfg(feature = "linux-pipewire-verify")]
    pub(super) fn copy_planar(
        &mut self,
        left: &[u8],
        right: &[u8],
    ) -> Result<Copied<'_>, &'static str> {
        if left.is_empty() || left.len() != right.len() || !left.len().is_multiple_of(4) {
            return Err("incomplete planar stereo PCM packet");
        }
        let (left, _) = left.as_chunks::<4>();
        let (right, _) = right.as_chunks::<4>();
        let committed = self.check_capacity(left.len())?;
        // F32P is native endian. Keep a separate byte snapshot before
        // decoding, as for F32LE. Offsets need not be float-aligned.
        self.original.extend(left.iter().zip(right).map(|(&l, &r)| {
            let [a, b, c, d] = u32::from_ne_bytes(l).to_le_bytes();
            let [e, f, g, h] = u32::from_ne_bytes(r).to_le_bytes();
            [a, b, c, d, e, f, g, h]
        }));
        self.pcm.extend(
            left.iter()
                .zip(right)
                .map(|(&l, &r)| [f32::from_ne_bytes(l), f32::from_ne_bytes(r)]),
        );
        Ok(Copied {
            batch: self,
            committed,
            #[cfg(feature = "linux-pipewire-verify")]
            hold_cpu: None,
        })
    }

    fn check_capacity(&self, frames: usize) -> Result<usize, &'static str> {
        if frames > MAX_FRAMES - self.pcm.len() || self.spans.len() == MAX_PACKETS {
            return Err("PipeWire audio batch exceeded capacity");
        }
        Ok(self.pcm.len())
    }

    pub fn copy_samples(&mut self, bytes: &[u8]) -> Result<Copied<'_>, &'static str> {
        let (frames, tail) = bytes.as_chunks::<8>();
        if !tail.is_empty() || frames.is_empty() {
            return Err("incomplete stereo PCM packet");
        }
        let committed = self.check_capacity(frames.len())?;
        #[cfg(feature = "linux-pipewire-verify")]
        self.original.extend_from_slice(frames);
        // Decode directly into preallocated stereo storage. Chunking by
        // bytes also handles a valid mapping with an unaligned chunk offset.
        self.pcm
            .extend(frames.iter().map(|&[a, b, c, d, e, f, g, h]| {
                [
                    f32::from_le_bytes([a, b, c, d]),
                    f32::from_le_bytes([e, f, g, h]),
                ]
            }));
        Ok(Copied {
            batch: self,
            committed,
            #[cfg(feature = "linux-pipewire-verify")]
            hold_cpu: None,
        })
    }

    pub(super) fn reset_timeline(&mut self, reset_ns: u64) {
        self.clear();
        // Both corrected packet starts and graph cycles are 48 kHz positions.
        // Round the boundary up so a preceding partial tick cannot qualify.
        self.first_allowed =
            (u128::from(reset_ns) * u128::from(SAMPLE_RATE)).div_ceil(1_000_000_000) as u64;
    }

    pub fn clear(&mut self) {
        self.spans.clear();
        self.pcm.clear();
        #[cfg(feature = "linux-pipewire-verify")]
        self.original.clear();
        self.gap = GapReasons::default();
        self.empty_span = EmptySpan::None;
    }

    pub fn is_empty(&self) -> bool {
        self.spans.is_empty()
    }

    /// Staggered recovery can leave a complete, later sequence pending.
    /// Check its full extent and all flags, even though it won't move now.
    pub(super) fn unmarked_sequence(
        &self,
        window: &std::ops::Range<u64>,
        endpoint: Endpoint,
    ) -> Option<u64> {
        let first = self.spans.first()?.stamp.first;
        if first <= window.start {
            return None;
        }
        self.check_extension(first..window.end, endpoint).ok()?;
        Some(first)
    }

    /// Only an unbroken extension of the last accepted timestamp is safe
    /// to exchange early. Leave the full batch intact on any mismatch.
    pub(super) fn check_extension(
        &self,
        window: std::ops::Range<u64>,
        endpoint: super::Endpoint,
    ) -> Result<u64, (super::RefreshSkip, usize)> {
        self.check_mix_extension(window, endpoint, 0..0)
    }

    /// The caller can opt in to a fresh sequence starting inside the pending
    /// read. Only the first packet may carry a sized EMPTY predecessor. Its
    /// PCM is real, and the skipped chunk itself is never read or synthesized.
    pub(super) fn check_mix_extension(
        &self,
        window: std::ops::Range<u64>,
        endpoint: Endpoint,
        restart: std::ops::Range<u64>,
    ) -> Result<u64, (super::RefreshSkip, usize)> {
        use super::RefreshSkip;
        let mut base = window.start;
        let mut offset = 0;
        for (index, span) in self.spans.iter().enumerate() {
            if index == 0
                && span.stamp.first > window.start
                && restart.contains(&span.stamp.first)
                && (!span.reasons.marked() || span.reasons == GapReasons::EMPTY_SIZED)
            {
                // An unmarked timestamp jump also resets the input clock.
                // Keep its original flags so the mixer records the real cause.
                base = span.stamp.first;
            } else if span.reasons.marked() {
                return Err((RefreshSkip::Marked(endpoint), index));
            }
            if base.checked_add(offset) != Some(span.stamp.first) {
                return Err((RefreshSkip::Timestamp(endpoint), index));
            }
            offset = span.end as u64;
        }
        if offset > window.end.saturating_sub(base) {
            return Err((RefreshSkip::Limit(endpoint), self.spans.len()));
        }
        Ok(offset)
    }

    /// Copy only scalar evidence under the original lock. The first queued
    /// packet may follow a rejected input, so check its anchor before use.
    pub(super) fn rejected_packet(
        &self,
        index: usize,
        endpoint: Endpoint,
        base: u64,
        anchor: Option<&QueueAnchor>,
    ) -> Option<RejectedPacket> {
        let span = self.spans.get(index)?;
        let previous = index.checked_sub(1).map(|i| &self.spans[i]);
        let offset = previous.map_or(0, |s| s.end);
        let prior = match previous {
            Some(s) => Some((s.stamp.graph, s.dequeued, s.scheduler)),
            None => anchor
                .filter(|a| a.endpoint == endpoint && a.next == Some(base))
                .map(|a| (a.graph, a.dequeued, a.scheduler)),
        };
        Some(RejectedPacket {
            index,
            expected: offset as u64,
            actual: i128::from(span.stamp.first) - i128::from(base),
            frames: span.end - offset,
            reasons: span.reasons,
            available: span.stamp.available,
            cycles: prior.map(|(g, _, _)| [g.cycle, span.stamp.graph.cycle]),
            tick_frames: prior.and_then(|(g, _, _)| span.stamp.graph.advance(g)),
            dequeue_ns: prior
                .and_then(|(_, at, _)| span.dequeued.checked_duration_since(at))
                .map(|d| d.as_nanos()),
            scheduler: prior.and_then(|(_, _, sample)| span.scheduler?.since(sample?)),
        })
    }

    pub(super) fn packet_count(&self) -> u16 {
        const { assert!(MAX_PACKETS <= u16::MAX as usize) };
        self.spans.len() as u16
    }

    /// Delivery order is preserved when batches are appended or swapped.
    pub(super) fn dispatch_range(&self) -> Option<(Instant, Instant)> {
        Some((self.spans.first()?.dispatch, self.spans.last()?.dispatch))
    }

    pub fn mark_scheduler(&mut self, sample: DispatchSample) {
        for span in &mut self.spans {
            span.scheduler = Some(sample);
        }
    }

    /// Keep an unconsumed discontinuity on the producer, even after
    /// exchanging storage. Only copy samples when the reader is behind.
    pub fn transfer(
        &mut self,
        dest: &mut Self,
        endpoint: Endpoint,
        dispatch: Instant,
    ) -> Result<(), DispatchOverflow> {
        if self.is_empty() {
            return Ok(());
        }
        let offset = dest.pcm.len();
        if self.pcm.len() > MAX_FRAMES - offset || self.spans.len() > MAX_PACKETS - dest.spans.len()
        {
            return Err(DispatchOverflow {
                endpoint,
                queued_frames: offset,
                incoming_frames: self.pcm.len(),
                queued_packets: dest.spans.len(),
                incoming_packets: self.spans.len(),
            });
        }
        for span in &mut self.spans {
            span.end += offset;
            span.dispatch = dispatch;
            #[cfg(feature = "linux-pipewire-verify")]
            {
                self.counters.published += 1;
                span.order.published = self.counters.published;
            }
        }
        if dest.is_empty() {
            std::mem::swap(&mut self.pcm, &mut dest.pcm);
            #[cfg(feature = "linux-pipewire-verify")]
            std::mem::swap(&mut self.original, &mut dest.original);
            std::mem::swap(&mut self.spans, &mut dest.spans);
            return Ok(());
        }
        dest.pcm.append(&mut self.pcm);
        #[cfg(feature = "linux-pipewire-verify")]
        dest.original.append(&mut self.original);
        dest.spans.append(&mut self.spans);
        Ok(())
    }

    pub(super) fn pending_packets(&self) -> Vec<PendingPacket> {
        let mut start = 0;
        self.spans
            .iter()
            .map(|span| {
                let frames = span.end - start;
                start = span.end;
                PendingPacket {
                    first_sample: span.stamp.first,
                    frames,
                    dequeued: span.dequeued,
                    history_key: span.scheduler.as_ref().map(DispatchSample::history_key),
                    dispatch: span.dispatch,
                }
            })
            .collect()
    }

    pub fn drain(&mut self, endpoint: Endpoint, consume: &mut impl FnMut(Packet<'_>)) {
        let mut start = 0;
        for span in self.spans.drain(..) {
            consume(Packet {
                #[cfg(feature = "linux-pipewire-verify")]
                order: Some(&span.order),
                #[cfg(not(feature = "linux-pipewire-verify"))]
                order: None,
                header: span.header,
                endpoint,
                dequeued: span.dequeued,
                requeued: span.requeued,
                dispatch: span.dispatch,
                scheduler: span.scheduler,
                available: span.stamp.available,
                queue: span.stamp.queue,
                graph: span.stamp.graph,
                first_sample: span.stamp.first,
                samples: &self.pcm[start..span.end],
                #[cfg(feature = "linux-pipewire-verify")]
                matches_native: Some(self.original.get(start..span.end).is_some_and(|original| {
                    original
                        .iter()
                        .zip(&self.pcm[start..span.end])
                        .all(|(bytes, frame)| {
                            bytes[..4] == frame[0].to_le_bytes()
                                && bytes[4..] == frame[1].to_le_bytes()
                        })
                })),
                #[cfg(not(feature = "linux-pipewire-verify"))]
                matches_native: None,
                discontinuity: span.reasons.marked(),
                reasons: span.reasons,
                empty_span: span.empty_span,
            });
            start = span.end;
        }
        self.pcm.clear();
        #[cfg(feature = "linux-pipewire-verify")]
        self.original.clear();
    }
}

/// One PipeWire graph clock reading before device and queue corrections.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct GraphTime {
    /// Monotonic cycle time rounded to the nearest 48 kHz frame.
    pub cycle: u64,
    pub ticks: u64,
    /// Seconds per driver tick, numerator and denominator.
    pub rate: (u32, u32),
}

impl GraphTime {
    /// Linux monotonic nanoseconds, on the same clock as PipeWire's cycle
    /// timestamps before conversion to sample positions.
    pub fn monotonic_ns() -> u64 {
        use rustix::time::{ClockId, clock_gettime};
        let now = clock_gettime(ClockId::Monotonic);
        now.tv_sec as u64 * 1_000_000_000 + now.tv_nsec as u64
    }

    pub(super) fn new(now: i64, rate: Fraction, ticks: u64) -> Option<Self> {
        if now <= 0 || rate.num == 0 || rate.denom == 0 {
            return None;
        }
        let cycle = (i128::from(now) * i128::from(SAMPLE_RATE) + 500_000_000) / 1_000_000_000;
        Some(Self {
            cycle: cycle.try_into().ok()?,
            ticks,
            rate: (rate.num, rate.denom),
        })
    }

    /// Elapsed driver ticks in 48 kHz frames. Never span a reset or rate change.
    pub fn advance(self, previous: Self) -> Option<u64> {
        let (num, denom) = self.rate;
        if previous.rate != self.rate || num == 0 || denom == 0 {
            return None;
        }
        let ticks = self.ticks.checked_sub(previous.ticks)?;
        let scale = u128::from(num) * u128::from(SAMPLE_RATE);
        let divisor = u128::from(denom);
        ((u128::from(ticks) * scale + divisor / 2) / divisor)
            .try_into()
            .ok()
    }

    // Device latency is signed and expressed in graph ticks. Queue and
    // resampler depths are negotiated 48 kHz frames after dequeue.
    pub(super) fn first_sample(self, delay: i64, queued: u64, buffered: u64) -> Option<u64> {
        let (num, denom) = self.rate;
        let latency =
            i128::from(delay) * i128::from(num) * i128::from(SAMPLE_RATE) / i128::from(denom);
        (i128::from(self.cycle) - latency - i128::from(queued) - i128::from(buffered))
            .try_into()
            .ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_late_preview_packet_cannot_cross_the_reset_on_either_clock() {
        let mut native = Batch::new();
        let mut queued = Batch::new();
        native.append(48_001, &[0; 8]).unwrap();
        native.gap.insert(GapReasons::HEADER);
        native.reset_timeline(1_000_000_001);
        let now = Instant::now();
        for (first, cycle) in [(48_000, 48_002), (48_001, 48_001), (48_002, 48_000)] {
            let stamp = Stamp {
                first,
                graph: GraphTime {
                    cycle,
                    ..GraphTime::default()
                },
                ..Stamp::default()
            };
            native
                .copy_samples(&[0; 8])
                .unwrap()
                .commit(stamp, now, now, BufferHeader::Missing)
                .unwrap();
        }
        native.transfer(&mut queued, Endpoint::System, now).unwrap();
        // The first transfer swaps storage. A timestamp regression must
        // still be checked against the original preview boundary.
        native.append(47_999, &[0; 8]).unwrap();
        native.append(48_003, &[0; 8]).unwrap();
        native.transfer(&mut queued, Endpoint::System, now).unwrap();
        let mut seen = vec![];
        queued.drain(Endpoint::System, &mut |packet| {
            assert!(!packet.discontinuity);
            assert_eq!(packet.samples.len(), 1);
            seen.push(packet.first_sample);
        });
        assert_eq!(seen, [48_001, 48_003]);
    }

    #[test]
    fn cycle_time_accounts_for_graph_rate_and_signed_latency() {
        let first_sample = |now, rate, delay, queued, buffered| {
            GraphTime::new(now, rate, 0)?.first_sample(delay, queued, buffered)
        };
        let rate = Fraction {
            num: 1,
            denom: 96_000,
        };
        assert_eq!(first_sample(1_000_000_000, rate, 960, 120, 10), Some(47390));
        assert_eq!(first_sample(1_000_000_000, rate, -960, 0, 0), Some(48480));
        assert_eq!(first_sample(1, rate, 480, 0, 0), None);
        assert_eq!(first_sample(0, rate, 0, 0, 0), None);
        assert_eq!(
            first_sample(1, Fraction { num: 1, denom: 0 }, 0, 0, 0),
            None
        );
        assert_eq!(first_sample(i64::MAX, rate, 0, u64::MAX, u64::MAX), None);
    }

    #[test]
    fn graph_ticks_use_exact_deltas_and_reject_resets_and_rate_changes() {
        let start = GraphTime {
            cycle: 0,
            ticks: 1 << 60,
            rate: (1, 96_000),
        };
        let later = GraphTime {
            ticks: start.ticks + 1025,
            ..start
        };
        assert_eq!(later.advance(start), Some(513));
        assert_eq!(start.advance(start), Some(0));
        assert_eq!(start.advance(later), None);
        assert_eq!(
            GraphTime {
                rate: (1, 48_000),
                ..later
            }
            .advance(start),
            None
        );
        assert_eq!(GraphTime::default().advance(GraphTime::default()), None);
        let fast = GraphTime {
            ticks: 0,
            rate: (u32::MAX, 1),
            ..start
        };
        assert_eq!(
            GraphTime {
                ticks: u64::MAX,
                ..fast
            }
            .advance(fast),
            None
        );
    }

    #[cfg(feature = "linux-pipewire-verify")]
    #[test]
    fn planar_verification_checks_both_planes_and_preserves_the_queue() {
        let mut batch = Batch::new();
        let now = Instant::now();
        batch.append(0, &[0; 8]).unwrap();
        let fixed = (batch.pcm.as_ptr(), batch.original.as_ptr());
        for (a, b) in [
            (0, 0),
            (4, 3),
            (3, 3),
            (8, 4),
            (MAX_FRAMES * 4, MAX_FRAMES * 4),
        ] {
            assert!(batch.copy_planar(&vec![0; a], &vec![0; b]).is_err());
        }
        drop(batch.copy_planar(&[0; 4], &[0; 4]).unwrap());
        for (l, r) in [(f32::NAN, 0.), (0., f32::INFINITY)] {
            let copied = batch
                .copy_planar(&l.to_ne_bytes(), &r.to_ne_bytes())
                .unwrap();
            assert_eq!(
                copied.commit(Stamp::default(), now, now, BufferHeader::Missing),
                Err("non-finite PipeWire sample")
            );
        }
        assert_eq!(
            (batch.pcm.len(), batch.original.len(), batch.spans.len()),
            (1, 1, 1)
        );
        let mut left = [0; 9];
        let mut right = [0; 11];
        left[1..5].copy_from_slice(&0.25f32.to_ne_bytes());
        right[7..].copy_from_slice(&(-0.5f32).to_ne_bytes());
        let copied = batch.copy_planar(&left[1..], &right[3..]).unwrap();
        left.fill(0);
        right.fill(0);
        copied
            .commit(
                Stamp {
                    first: 1,
                    ..Stamp::default()
                },
                now,
                now,
                BufferHeader::Missing,
            )
            .unwrap();
        assert_eq!(fixed, (batch.pcm.as_ptr(), batch.original.as_ptr()));
        let mut pending = Batch::new();
        batch.transfer(&mut pending, Endpoint::System, now).unwrap();
        let mut count = 0;
        pending.drain(Endpoint::System, &mut |packet| {
            assert_eq!(packet.matches_native, Some(true));
            if count == 1 {
                assert_eq!(packet.samples, &[[0.25, 0.], [0., -0.5]]);
            }
            count += 1;
        });
        assert_eq!(count, 2);
    }

    #[test]
    fn copied_packet_is_owned_before_validation_and_rollback_preserves_the_batch() {
        let mut batch = Batch::new();
        let storage = batch.pcm.as_ptr();
        batch.append(0, &[0; 8]).unwrap();
        batch.gap.insert(GapReasons::HEADER);
        drop(batch.copy_samples(&[0; 16]).unwrap());
        let mut source = vec![0u8; 1 + 512 * 8];
        for bad in [f32::INFINITY, f32::NEG_INFINITY, f32::NAN] {
            source[4093..].copy_from_slice(&bad.to_le_bytes());
            let copied = batch.copy_samples(&source[1..]).unwrap();
            source.fill(0);
            let now = Instant::now();
            assert_eq!(
                copied.commit(
                    Stamp {
                        first: 1,
                        ..Stamp::default()
                    },
                    now,
                    now,
                    BufferHeader::Missing
                ),
                Err("non-finite PipeWire sample")
            );
            assert_eq!((batch.spans.len(), batch.pcm.len()), (1, 1));
            assert_eq!(batch.gap, GapReasons::HEADER);
        }
        source[1..5].copy_from_slice(&0.25_f32.to_le_bytes());
        source[4093..].copy_from_slice(&(-0.5_f32).to_le_bytes());
        let copied = batch.copy_samples(&source[1..]).unwrap();
        source.fill(0);
        let now = Instant::now();
        copied
            .commit(
                Stamp {
                    first: 640,
                    ..Stamp::default()
                },
                now,
                now,
                BufferHeader::Missing,
            )
            .unwrap();
        assert_eq!(batch.pcm.as_ptr(), storage);
        assert_eq!(batch.pcm.len(), 513);
        assert_eq!(batch.pcm[1], [0.25, 0.0]);
        assert_eq!(batch.pcm[512], [0.0, -0.5]);
        assert_eq!(batch.spans[1].reasons, GapReasons::HEADER);
        assert!(!batch.gap.marked());
    }

    #[test]
    fn finite_validation_checks_every_lane_and_the_tail_of_odd_packets() {
        let mut batch = Batch::new();
        let mut samples = [0.0_f32; 2 * 33];
        for (index, sample) in samples.iter_mut().enumerate() {
            *sample = [f32::MIN, f32::MAX, -0.0, f32::from_bits(1)][index % 4];
        }
        let mut bytes = samples.map(f32::to_le_bytes);
        batch.append(0, bytes.as_flattened()).unwrap();
        batch.gap.insert(GapReasons::HEADER);
        for index in 0..bytes.len() {
            let original = bytes[index];
            for invalid in [
                f32::INFINITY,
                f32::NEG_INFINITY,
                f32::NAN,
                f32::from_bits(0xff80_0001),
            ] {
                bytes[index] = invalid.to_le_bytes();
                assert_eq!(
                    batch.append(33, bytes.as_flattened()),
                    Err("non-finite PipeWire sample")
                );
                assert_eq!(batch.gap, GapReasons::HEADER);
                assert_eq!(batch.spans.len(), 1);
                assert_eq!(batch.pcm.as_flattened(), samples);
            }
            bytes[index] = original;
        }
        batch.append(66, bytes.as_flattened()).unwrap();
        assert_eq!(batch.spans[1].reasons, GapReasons::HEADER);
        assert_eq!(batch.pcm.len(), 66);
    }

    #[test]
    fn invalid_packets_do_not_leak_partial_pcm_or_consume_gap() {
        let mut batch = Batch::new();
        let bytes = [0.25_f32, -0.5].map(f32::to_le_bytes);
        batch.append(42, bytes.as_flattened()).unwrap();
        batch.gap.insert(GapReasons::HEADER);
        assert!(batch.append(43, &[0; 7]).is_err());
        let bad = [0.1_f32, 0.2, f32::NAN, 0.3].map(f32::to_le_bytes);
        assert!(batch.append(43, bad.as_flattened()).is_err());
        batch.append(60, &[0; 8]).unwrap();
        let mut packets = Vec::new();
        batch.drain(Endpoint::Microphone, &mut |p| {
            assert_eq!(p.endpoint, Endpoint::Microphone);
            assert_eq!(p.samples.len(), 1);
            packets.push((p.first_sample, p.samples[0], p.discontinuity));
        });
        assert_eq!(packets, [(42, [0.25, -0.5], false), (60, [0.0; 2], true)]);
        assert!(batch.pcm.is_empty() && batch.spans.is_empty());
    }

    #[test]
    fn skipped_clock_evidence_follows_one_valid_packet_across_queue_exchanges() {
        let mut native = Batch::new();
        let mut pending = Batch::new();
        let span = EmptySpan::Positioned {
            first: 1,
            frames: 512,
            chunks: 1,
        };
        native.append(0, &[0; 8]).unwrap();
        native.empty_span = span;
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        drop(native.copy_samples(&[0; 8]).unwrap());
        assert_eq!(native.empty_span, span);
        native.append(513, &[0; 8]).unwrap();
        native.append(514, &[0; 8]).unwrap();
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        let mut delivered = Vec::new();
        pending.drain(Endpoint::System, &mut |p| delivered.push(p.empty_span));
        assert_eq!(delivered, [EmptySpan::None, span, EmptySpan::None]);
        native.empty_span = span;
        native.clear();
        assert_eq!(native.empty_span, EmptySpan::None);
    }

    #[cfg(feature = "linux-pipewire-verify")]
    #[test]
    fn native_comparison_checks_every_channel_after_swap_append_and_rollback() {
        let mut input = Batch::new();
        let mut output = Batch::new();
        for damage in [
            None,
            Some((0, 0)),
            Some((255, 1)),
            Some((512, 0)),
            Some((1023, 1)),
        ] {
            for i in 0..2 {
                let mut source = vec![0u8; 4097];
                source[1..5].copy_from_slice(&(-0.0f32).to_le_bytes());
                input.append(i, &source[1..]).unwrap();
                source.fill(0xff);
                assert!(input.append(i, &source[1..]).is_err());
                drop(input.copy_samples(&[0; 8]).unwrap());
                input
                    .transfer(&mut output, Endpoint::System, Instant::now())
                    .unwrap();
                assert_eq!(output.original.len(), output.pcm.len());
            }
            if let Some((frame, channel)) = damage {
                // Even a sign-only change of a zero must be detected.
                output.pcm[frame][channel] = -output.pcm[frame][channel];
            }
            let mut seen = 0;
            output.drain(Endpoint::System, &mut |p| {
                assert_eq!(
                    p.matches_native,
                    Some(damage.is_none_or(|(frame, _)| frame / 512 != seen))
                );
                seen += 1;
            });
            assert_eq!(seen, 2);
            assert!(output.original.is_empty());
        }
    }

    #[cfg(feature = "linux-pipewire-verify")]
    #[test]
    fn storage_stays_with_the_original_packet_on_swap_and_append() {
        let mut input = Batch::new();
        let mut pending = Batch::new();
        let now = Instant::now();
        let mut slots = super::super::storage::Storage::new();
        let ids = slots.observe(500, 1000);
        let before = Some(GraphTime {
            cycle: 987,
            ticks: 512,
            rate: (1, 48000),
        });
        input.note_dequeue(before);
        input.note_storage(ids);
        let cpu = Some(super::super::HoldCpu {
            delta_ns: 42,
            start_width_ns: 4,
            end_width_ns: 6,
        });
        input
            .copy_samples(&[0; 8])
            .unwrap()
            .with_hold_cpu(cpu)
            .commit(Stamp::default(), now, now, BufferHeader::Missing)
            .unwrap();
        input.transfer(&mut pending, Endpoint::System, now).unwrap();
        slots.added();
        input.append(0, &[0; 8]).unwrap();
        input.transfer(&mut pending, Endpoint::System, now).unwrap();
        let mut seen = Vec::new();
        pending.drain(Endpoint::System, &mut |p| {
            let order = p.order.unwrap();
            seen.push((order.storage, order.before_dequeue, order.hold_cpu))
        });
        assert_eq!(seen, [(ids, before, cpu), (None, None, None)]);
    }

    #[cfg(feature = "linux-pipewire-verify")]
    #[test]
    fn verify_order_survives_skips_preview_discard_and_backlog() {
        let mut input = Batch::new();
        let mut pending = Batch::new();
        let now = Instant::now();
        input.note_dequeue(None); // empty native chunk
        input.append(42, &[0; 8]).unwrap();
        input.clear(); // accepted preview, never published
        assert!(input.append(43, &[0xff; 8]).is_err());
        for first in [99, 98, 98, 100] {
            input.append(first, &[0; 8]).unwrap();
            if first != 98 {
                input.transfer(&mut pending, Endpoint::System, now).unwrap();
            }
        }
        let mut seen = vec![];
        let mut collect = |p: Packet<'_>| {
            let o = p.order.unwrap();
            seen.push((p.first_sample, o.dequeued, o.accepted, o.published));
        };
        pending.drain(Endpoint::System, &mut collect);
        input.append(97, &[0; 8]).unwrap();
        input.transfer(&mut pending, Endpoint::System, now).unwrap();
        pending.drain(Endpoint::System, &mut collect);
        assert_eq!(
            seen,
            [
                (99, 4, 2, 1),
                (98, 5, 3, 2),
                (98, 6, 4, 3),
                (100, 7, 5, 4),
                (97, 8, 6, 5)
            ]
        );
    }

    #[test]
    fn transfer_swaps_storage_and_preserves_delayed_packets_and_gap_flags() {
        let mut native = Batch::new();
        let mut pending = Batch::new();
        let data = [0.25_f32, -0.5].map(f32::to_le_bytes);
        native.append(73, data.as_flattened()).unwrap();
        let storage = native.pcm.as_ptr();
        native.gap.insert(GapReasons::PAUSE);
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        assert_eq!(pending.pcm.as_ptr(), storage);
        assert_eq!(native.gap, GapReasons::PAUSE);
        assert!(native.is_empty());
        native.gap.untimed(true);
        native.append(99, &[0; 16]).unwrap();
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        native.append(101, data.as_flattened()).unwrap();
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        let mut received = Vec::new();
        pending.drain(Endpoint::System, &mut |p| {
            assert_eq!(p.discontinuity, p.reasons.marked());
            assert_eq!(
                p.reasons.to_string(),
                if p.first_sample == 99 {
                    "skipped_header+no_clock+pause"
                } else {
                    "none"
                }
            );
            received.push((
                p.first_sample,
                p.samples.len(),
                p.samples[0],
                p.discontinuity,
            ));
        });
        assert_eq!(
            received,
            [
                (73, 1, [0.25, -0.5], false),
                (99, 2, [0.0; 2], true),
                (101, 1, [0.25, -0.5], false),
            ]
        );
        assert_eq!(pending.pcm.as_ptr(), storage);
    }

    #[test]
    fn native_delivery_metadata_survives_swap_and_append() {
        let mut input = Batch::new();
        let mut output = Batch::new();
        let start = Instant::now();
        let mut expected = Vec::new();
        for index in 0..3 {
            let time = start + std::time::Duration::from_millis(10 * index);
            let available = 2 - index as u32;
            let queue = super::super::QueueDepth {
                queued_buffers: index as u32,
                queued_size: index * 480,
                buffered_frames: 2 * index + 1,
            };
            let header = [
                BufferHeader::Missing,
                BufferHeader::Untimed,
                BufferHeader::Timed,
            ][index as usize];
            let graph = GraphTime {
                cycle: index + 4,
                ticks: index * 2,
                rate: (1, 96_000),
            };
            let returned = time + std::time::Duration::from_micros(5 + index);
            input
                .copy_samples(&[0; 8])
                .unwrap()
                .commit(
                    Stamp {
                        first: index,
                        available,
                        graph,
                        queue,
                    },
                    time,
                    returned,
                    header,
                )
                .unwrap();
            let dispatch = returned + std::time::Duration::from_micros(300 + index);
            input
                .transfer(&mut output, Endpoint::System, dispatch)
                .unwrap();
            expected.push((
                index, time, returned, dispatch, available, queue, graph, header,
            ));
        }
        let mut received = Vec::new();
        output.drain(Endpoint::System, &mut |p| {
            received.push((
                p.first_sample,
                p.dequeued,
                p.requeued,
                p.dispatch,
                p.available,
                p.queue,
                p.graph,
                p.header,
            ))
        });
        assert_eq!(received, expected);
    }

    #[test]
    fn delayed_transfer_cannot_grow_or_partially_overwrite_a_full_batch() {
        let mut native = Batch::new();
        let mut pending = Batch::new();
        native.append(0, &[0; 8]).unwrap();
        pending.append(1, &vec![0; MAX_FRAMES * 8]).unwrap();
        let error = native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap_err();
        assert_eq!(
            error,
            DispatchOverflow {
                endpoint: Endpoint::System,
                queued_frames: MAX_FRAMES,
                incoming_frames: 1,
                queued_packets: 1,
                incoming_packets: 1,
            }
        );
        assert_eq!(pending.pcm.len(), MAX_FRAMES);
        pending.clear();
        for i in 0..MAX_PACKETS {
            pending.append(i as u64, &[0; 8]).unwrap();
        }
        let error = native
            .transfer(&mut pending, Endpoint::Microphone, Instant::now())
            .unwrap_err();
        assert_eq!(error.endpoint, Endpoint::Microphone);
        assert_eq!(error.queued_packets, MAX_PACKETS);
        assert_eq!(error.queued_frames, MAX_PACKETS);
        assert_eq!(error.incoming_packets, 1);
        assert_eq!(error.incoming_frames, 1);
        assert_eq!(pending.spans.len(), MAX_PACKETS);
        assert_eq!(native.pcm.len(), 1);
        pending.clear();
        native
            .transfer(&mut pending, Endpoint::System, Instant::now())
            .unwrap();
        pending.drain(Endpoint::System, &mut |p| {
            #[cfg(feature = "linux-pipewire-verify")]
            assert_eq!(p.order.unwrap().published, 1);
            #[cfg(not(feature = "linux-pipewire-verify"))]
            assert!(p.order.is_none());
        });
    }

    #[test]
    fn cap_samples_and_packet_count_without_growing_storage() {
        let mut batch = Batch::new();
        let capacity = (batch.pcm.capacity(), batch.spans.capacity());
        batch.append(0, &vec![0; MAX_FRAMES * 8]).unwrap();
        assert!(batch.append(1, &[0; 8]).is_err());
        batch.drain(Endpoint::System, &mut |_| {});
        for i in 0..MAX_PACKETS {
            batch.append(i as u64, &[0; 8]).unwrap();
        }
        assert!(batch.append(999, &[0; 8]).is_err());
        assert_eq!((batch.pcm.capacity(), batch.spans.capacity()), capacity);
    }
}
