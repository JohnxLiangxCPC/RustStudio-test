//! Bounded PCM storage. The process callback appends to preallocated
//! memory. Only owned samples and timestamps cross to the mixing thread.
use super::{DispatchSample, EmptySpan, Endpoint, GapReasons, Packet};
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

struct Span {
    dequeued: Instant,
    requeued: Instant,
    dispatch: Instant,
    scheduler: Option<DispatchSample>,
    available: u32,
    graph: GraphTime,
    first: u64,
    end: usize,
    reasons: GapReasons,
    empty_span: EmptySpan,
}

pub(super) struct Batch {
    pcm: Vec<Stereo>,
    spans: Vec<Span>,
    pub gap: GapReasons,
    pub empty_span: EmptySpan,
}

/// Samples copied out of a native lease, still invisible to the mixer.
#[must_use]
pub(super) struct Copied<'a> {
    batch: &'a mut Batch,
    committed: usize,
}

impl Copied<'_> {
    pub fn commit(
        mut self,
        first: u64,
        dequeued: Instant,
        requeued: Instant,
        available: u32,
        graph: GraphTime,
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
        self.committed = self.batch.pcm.len();
        self.batch.spans.push(Span {
            dequeued,
            requeued,
            dispatch: requeued,
            scheduler: None,
            graph,
            available,
            first,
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
    }
}

impl Batch {
    pub fn new() -> Self {
        Self {
            pcm: Vec::with_capacity(MAX_FRAMES),
            spans: Vec::with_capacity(MAX_PACKETS),
            gap: GapReasons::default(),
            empty_span: EmptySpan::None,
        }
    }

    #[cfg(test)]
    pub fn append(&mut self, first: u64, bytes: &[u8]) -> Result<(), &'static str> {
        let now = Instant::now();
        self.copy_samples(bytes)?
            .commit(first, now, now, 0, GraphTime::default())
    }

    pub fn copy_samples(&mut self, bytes: &[u8]) -> Result<Copied<'_>, &'static str> {
        let (frames, tail) = bytes.as_chunks::<8>();
        if !tail.is_empty() || frames.is_empty() {
            return Err("incomplete stereo PCM packet");
        }
        if frames.len() > MAX_FRAMES - self.pcm.len() || self.spans.len() == MAX_PACKETS {
            return Err("PipeWire audio batch exceeded capacity");
        }
        let committed = self.pcm.len();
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
        })
    }

    pub fn clear(&mut self) {
        self.spans.clear();
        self.pcm.clear();
        self.gap = GapReasons::default();
        self.empty_span = EmptySpan::None;
    }

    pub fn is_empty(&self) -> bool {
        self.spans.is_empty()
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
        if dest.is_empty() {
            for span in &mut self.spans {
                span.dispatch = dispatch;
            }
            std::mem::swap(&mut self.pcm, &mut dest.pcm);
            std::mem::swap(&mut self.spans, &mut dest.spans);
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
        dest.pcm.append(&mut self.pcm);
        for mut span in self.spans.drain(..) {
            span.end += offset;
            span.dispatch = dispatch;
            dest.spans.push(span);
        }
        Ok(())
    }

    pub fn drain(&mut self, endpoint: Endpoint, consume: &mut impl FnMut(Packet<'_>)) {
        let mut start = 0;
        for span in self.spans.drain(..) {
            consume(Packet {
                endpoint,
                dequeued: span.dequeued,
                requeued: span.requeued,
                dispatch: span.dispatch,
                scheduler: span.scheduler,
                available: span.available,
                graph: span.graph,
                first_sample: span.first,
                samples: &self.pcm[start..span.end],
                discontinuity: span.reasons.marked(),
                reasons: span.reasons,
                empty_span: span.empty_span,
            });
            start = span.end;
        }
        self.pcm.clear();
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
                copied.commit(1, now, now, 0, GraphTime::default()),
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
            .commit(640, now, now, 0, GraphTime::default())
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
            let graph = GraphTime {
                cycle: index + 4,
                ticks: index * 2,
                rate: (1, 96_000),
            };
            let returned = time + std::time::Duration::from_micros(5 + index);
            input
                .copy_samples(&[0; 8])
                .unwrap()
                .commit(index, time, returned, available, graph)
                .unwrap();
            let dispatch = returned + std::time::Duration::from_micros(300 + index);
            input
                .transfer(&mut output, Endpoint::System, dispatch)
                .unwrap();
            expected.push((index, time, returned, dispatch, available, graph));
        }
        let mut received = Vec::new();
        output.drain(Endpoint::System, &mut |p| {
            received.push((
                p.first_sample,
                p.dequeued,
                p.requeued,
                p.dispatch,
                p.available,
                p.graph,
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
