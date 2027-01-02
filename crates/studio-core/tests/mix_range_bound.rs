//! Isolated capacity tests for the per-input diagnostic. No capture devices needed.
mod trace {
    use std::{io, ops::Range};
    use studio_core::audio::{BlockCoverage, FRAMES, TimelineBuffer};

    const LIMIT: usize = 256;
    // Per-input mixer positions remain useful after packet history fills up.
    // Reserve the extra 4 KiB only when loss tracing is explicitly enabled.
    const MIX_LIMIT: usize = 512;

    struct Trace {
        packets: Vec<Range<u64>>,
        missing: Vec<Range<u64>>,
        packets_incomplete: bool,
        mix_incomplete: bool,
    }

    impl Trace {
        fn new() -> Self {
            Self {
                packets: Vec::with_capacity(LIMIT),
                missing: Vec::with_capacity(MIX_LIMIT),
                packets_incomplete: false,
                mix_incomplete: false,
            }
        }

        pub(super) fn packet(&mut self, start: u64, frames: usize) {
            if self.packets_incomplete || self.mix_incomplete || frames == 0 {
                return;
            }
            let Some(end) = start.checked_add(frames as u64) else {
                self.packets_incomplete = true;
                return;
            };
            if let Some(last) = self.packets.last_mut()
                && start <= last.end
                && last.start <= end
            {
                last.start = last.start.min(start);
                last.end = last.end.max(end);
            } else if self.packets.len() < LIMIT {
                self.packets.push(start..end);
            } else {
                self.packets_incomplete = true;
            }
        }

        // Dispatch attribution uses the mixer's coverage and the separate graph
        // gap trace. It does not require the union of every raw packet.
        pub(super) fn missing_ranges(&self) -> Option<&[Range<u64>]> {
            (!self.mix_incomplete).then_some(&self.missing)
        }

        pub(super) fn read(&mut self, first: u64, coverage: &BlockCoverage) {
            if self.mix_incomplete {
                return;
            }
            for gap in coverage.missing_ranges() {
                let Some(end) = first.checked_add(gap.end as u64) else {
                    self.mix_incomplete = true;
                    break;
                };
                let start = first + gap.start as u64;
                if let Some(last) = self.missing.last_mut()
                    && last.end == start
                {
                    last.end = end;
                } else if self.missing.len() < MIX_LIMIT {
                    self.missing.push(start..end);
                } else {
                    self.mix_incomplete = true;
                    break;
                }
            }
        }

        fn valid_mix_ranges(&self, origin: u64) -> bool {
            !self.mix_incomplete
                && self.missing.first().is_none_or(|gap| gap.start >= origin)
                && self
                    .missing
                    .windows(2)
                    .all(|pair| pair[1].start >= pair[0].end)
        }

        // Keep the original unavailable marker for packet-aware consumers.
        // Mixer positions alone cannot tell whether a packet arrived late.
        fn write_unclassified(
            &self,
            out: &mut impl io::Write,
            name: &str,
            origin: u64,
        ) -> io::Result<()> {
            writeln!(out, "{name} mix losses: unavailable")?;
            if self.packets_incomplete && self.valid_mix_ranges(origin) {
                writeln!(out, "{name} mix ranges: {} spans", self.missing.len())?;
                for gap in &self.missing {
                    writeln!(
                        out,
                        "{name} mix range: {} for {} frames",
                        gap.start - origin,
                        gap.end - gap.start
                    )?;
                }
            }
            Ok(())
        }
    }

    #[test]
    fn missing_ranges_join_across_words_and_blocks_at_capacity() {
        let mut trace = Trace::new();
        let mut buffer = TimelineBuffer::default();
        let capacity = trace.missing.capacity();
        for i in 0..MIX_LIMIT {
            let first = (i * FRAMES) as u64;
            buffer.push(first + 70, &[[0.; 2]; 1]);
            trace.read(first, &buffer.read_coverage(first, &mut [[0.; 2]; FRAMES]));
            assert_eq!(trace.missing.capacity(), capacity);
            if i + 1 == MIX_LIMIT {
                assert!(trace.mix_incomplete);
                assert_eq!(trace.missing.len(), MIX_LIMIT);
                assert_eq!(trace.missing.last().unwrap().end, first + 70);
            } else {
                assert_eq!(trace.missing.len(), i + 2);
                assert!(!trace.mix_incomplete);
            }
        }
        let mut trace = Trace::new();
        let empty = TimelineBuffer::default().read_coverage(0, &mut [[0.; 2]; FRAMES]);
        trace.read(u64::MAX - FRAMES as u64, &empty);
        assert!(!trace.mix_incomplete);
        assert_eq!(trace.missing[0], u64::MAX - FRAMES as u64..u64::MAX);
        trace.read(u64::MAX - FRAMES as u64 + 1, &empty);
        assert!(trace.mix_incomplete);
    }

    #[test]
    fn full_mixer_history_survives_packet_overflow_but_never_reports_a_prefix() {
        let mut trace = Trace::new();
        let mut buffer = TimelineBuffer::default();
        let mut pcm = [[0.; 2]; FRAMES];
        let mut out = Vec::new();
        for i in 0..=MIX_LIMIT {
            let start = (i * FRAMES) as u64;
            trace.packet(start, 1);
            buffer.push(start, &[[0.; 2]; 1]);
            trace.read(start, &buffer.read_coverage(start, &mut pcm));
            if i + 1 == MIX_LIMIT {
                assert!(trace.packets_incomplete);
                assert_eq!(trace.missing_ranges().unwrap().len(), MIX_LIMIT);
                trace.write_unclassified(&mut out, "system", 0).unwrap();
                let text = std::str::from_utf8(&out).unwrap();
                assert!(text.contains("system mix ranges: 512 spans"));
                assert_eq!(text.matches("system mix range: ").count(), MIX_LIMIT);
                out.clear();
            }
        }
        assert!(trace.missing_ranges().is_none());
        trace.write_unclassified(&mut out, "system", 0).unwrap();
        assert_eq!(out, b"system mix losses: unavailable\n");
    }
}
