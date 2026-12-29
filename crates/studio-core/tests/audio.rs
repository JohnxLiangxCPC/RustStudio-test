use studio_core::audio::{FRAMES, MixError, Source, limit};
use studio_media::frame::{AudioBlock, Layout, Timestamp};

fn block(first: u64, rate: u32, layout: Layout, samples: &[f32]) -> AudioBlock<'_> {
    let hz = rate.try_into().unwrap();
    AudioBlock::new(
        first,
        Timestamp {
            ticks: first as i64,
            ticks_per_second: hz,
        },
        hz,
        layout,
        samples,
    )
    .unwrap()
}

#[test]
fn interval_limiter_preserves_the_first_overload_across_batch_edges_and_tails() {
    use studio_core::audio::{Clipping, limit_interval};
    let over = 1.0_f32.next_up();
    for len in [127, 128, 129, 255, 256, 257, 480, 800, 1600] {
        let mut pcm = vec![[1.0, -1.0]; len];
        for first in 0..len {
            let channel = first % 2;
            pcm[first][channel] = if channel == 0 { over } else { -over };
            if first + 1 < len {
                pcm[len - 1] = [over, -over];
            }
            let expected = Clipping {
                first: first as u64,
                frames: if first + 1 < len { 2 } else { 1 },
            };
            assert_eq!(limit_interval(&mut pcm), Some(expected));
            assert!(pcm.iter().all(|&pair| pair == [1.0, -1.0]));
        }
    }
}

#[test]
fn interval_limiter_counts_stereo_frames_and_matches_block_output() {
    use studio_core::audio::{Clipping, limit_interval};
    for length in [0, 1, 480, 800, 1600] {
        let mut pcm = vec![[1.0, -1.0]; length];
        assert_eq!(limit_interval(&mut pcm), None);
        for i in (0..length).step_by(211) {
            pcm[i] = [1.0, -1.01];
            pcm[length - 1] = [-1.25, 1.75];
            let mut expected = pcm.clone();
            for chunk in expected.chunks_mut(FRAMES) {
                let mut block = [[0.0; 2]; FRAMES];
                block[..chunk.len()].copy_from_slice(chunk);
                limit(&mut block);
                chunk.copy_from_slice(&block[..chunk.len()]);
            }
            assert_eq!(
                limit_interval(&mut pcm),
                Some(Clipping {
                    first: i as u64,
                    frames: if i == length - 1 { 1 } else { 2 },
                })
            );
            assert_eq!(pcm, expected);
            assert_eq!(limit_interval(&mut pcm), None);
        }
    }
}

#[test]
fn mix_two_rates_meter_and_limit_after_summing() {
    let mut mic = Source::default();
    let mut system = Source::default();
    let mut mix = [[0.0; 2]; FRAMES];
    let mono = [0.5; 441];
    let stereo = [[0.75, -0.5]; FRAMES];
    let meter = mic
        .add(Some(block(0, 44100, Layout::Mono, &mono)), 1.0, &mut mix)
        .unwrap();
    assert_eq!(meter.levels.peak, 0.5);
    assert_eq!(meter.levels.rms, 0.5);
    system
        .add(
            Some(block(0, 48000, Layout::Stereo, stereo.as_flattened())),
            1.0,
            &mut mix,
        )
        .unwrap();
    assert_eq!(mix, [[1.25, 0.0]; FRAMES]);
    limit(&mut mix);
    assert_eq!(mix, [[1.0, 0.0]; FRAMES]);
}

#[test]
fn mute_preserves_clock_and_missing_input_clears_history() {
    let mut mic = Source::default();
    let mut mix = [[0.0; 2]; FRAMES];
    let loud = [1.0; 441];
    for i in 0..100 {
        let meter = mic
            .add(
                Some(block(i * 441, 44100, Layout::Mono, &loud)),
                0.0,
                &mut mix,
            )
            .unwrap();
        assert_eq!(meter.discontinuity, i == 0);
        assert_eq!(meter.levels.peak, 0.0);
    }
    assert!(mic.add(None, 1.0, &mut mix).unwrap().discontinuity);
    let reconnected = block(44100, 44100, Layout::Mono, &[0.0; 441]);
    assert!(
        mic.add(Some(reconnected), 1.0, &mut mix)
            .unwrap()
            .discontinuity
    );
    assert_eq!(mix, [[0.0; 2]; FRAMES]);
}

#[test]
fn interpolation_uses_only_the_contiguous_tail() {
    let mut source = Source::default();
    source
        .add(
            Some(block(0, 44100, Layout::Mono, &[1.0; 441])),
            1.0,
            &mut [[0.0; 2]; FRAMES],
        )
        .unwrap();
    let mut mix = [[0.0; 2]; FRAMES];
    source
        .add(
            Some(block(441, 44100, Layout::Mono, &[0.0; 441])),
            0.5,
            &mut mix,
        )
        .unwrap();
    assert!((mix[0][0] - 0.040625).abs() < 0.000001);
    assert_eq!(mix[1], [0.0; 2]);
    let gap = source
        .add(
            Some(block(1323, 44100, Layout::Mono, &[0.0; 441])),
            1.0,
            &mut mix,
        )
        .unwrap();
    assert!(gap.discontinuity);
}

#[test]
fn malformed_source_cannot_partially_write_to_mix() {
    let mut source = Source::default();
    let mut mix = [[0.25; 2]; FRAMES];
    let mut corrupt = [0.0; 480];
    corrupt[479] = f32::NAN;
    let err = source
        .add(Some(block(0, 48000, Layout::Mono, &corrupt)), 1.0, &mut mix)
        .unwrap_err();
    assert_eq!(err, MixError::InvalidSamples);
    let err = source
        .add(
            Some(block(0, 48000, Layout::Mono, &[0.0; 479])),
            1.0,
            &mut mix,
        )
        .unwrap_err();
    assert_eq!(err, MixError::InvalidLength);
    assert_eq!(mix, [[0.25; 2]; FRAMES]);
}

#[test]
fn offset_devices_align_and_short_packets_leave_silence() {
    use studio_core::audio::TimelineBuffer;
    let mut mic = TimelineBuffer::default();
    let mut system = TimelineBuffer::default();
    let base = 1_000_000;
    mic.push(base + 120, &[[0.5; 2]; 180]);
    mic.push(base + 300, &[[0.5; 2]; 180]);
    system.push(base, &[[1.0; 2]; 480]);
    let mut audio = [[-1.0; 2]; FRAMES];
    assert_eq!(mic.read(base, &mut audio), 360);
    assert_eq!(audio[..120], [[0.0; 2]; 120]);
    assert_eq!(audio[120..], [[0.5; 2]; 360]);
    assert_eq!(system.read(base, &mut audio), 480);
    assert_eq!(audio, [[1.0; 2]; FRAMES]);
    assert_eq!(mic.push(base, &audio), 0);
    assert_eq!(mic.read(base, &mut audio), 0);
    assert_eq!(audio, [[0.0; 2]; FRAMES]);
}

#[test]
fn expired_samples_do_not_reappear_after_ring_wrap_or_large_clock_jump() {
    use studio_core::audio::TimelineBuffer;
    let mut buffer = TimelineBuffer::default();
    buffer.push(0, &[[0.25; 2]; 480]);
    buffer.push(9600, &[[0.5; 2]; 240]);
    let mut out = [[0.0; 2]; FRAMES];
    assert_eq!(buffer.read(0, &mut out), 240);
    assert_eq!(out[..240], [[0.0; 2]; 240]);
    assert_eq!(out[240..], [[0.25; 2]; 240]);
    buffer.push(50_000, &[[0.75; 2]; 480]);
    assert_eq!(buffer.push(9600, &[[0.1; 2]; 240]), 0);
    assert_eq!(buffer.read(9600, &mut out), 0);
    assert_eq!(buffer.read(50_000, &mut out), 480);
    assert_eq!(out, [[0.75; 2]; FRAMES]);
}

#[test]
fn longest_gap_spans_blocks_but_real_silence_breaks_it() {
    use studio_core::audio::{GapStats, TimelineBuffer};
    let mut buffer = TimelineBuffer::default();
    let mut output = [[0.0; 2]; FRAMES];
    buffer.push(0, &[[0.0; 2]; 470]);
    buffer.push(980, &[[0.0; 2]; 10]);
    assert_eq!(buffer.read(0, &mut output), 470);
    assert_eq!(buffer.read(480, &mut output), 0);
    assert_eq!(buffer.read(960, &mut output), 10);
    assert_eq!(
        buffer.gaps(),
        GapStats {
            runs: 2,
            first_start: Some(470),
            first_buffer_end: Some(990),
            expired: 0,
            holes: 510,
            underrun: 450,
            current_frames: 450,
            latest_run: Some((990, 450)),
            longest_frames: 510,
            longest_start: Some(470),
        }
    );
    assert_eq!(buffer.read(1440, &mut output), 0);
    assert_eq!(
        buffer.gaps(),
        GapStats {
            runs: 2,
            first_start: Some(470),
            first_buffer_end: Some(990),
            expired: 0,
            holes: 510,
            underrun: 930,
            current_frames: 930,
            latest_run: Some((990, 930)),
            longest_frames: 930,
            longest_start: Some(990),
        }
    );
}

#[test]
fn missing_positions_are_classified_at_read_time_even_if_data_arrives_later() {
    use studio_core::audio::TimelineBuffer;
    let mut buffer = TimelineBuffer::default();
    let mut output = [[1.0; 2]; FRAMES];
    buffer.push(0, &[[0.25; 2]; 480]);
    buffer.push(9600, &[[0.0; 2]; 160]);
    // The retained range is [160, 9760). The old first 160 positions
    // have been overwritten by the newest silent samples.
    assert_eq!(buffer.read(0, &mut output), 320);
    assert_eq!(buffer.read(9280, &mut output), 160);
    assert_eq!(buffer.read(9760, &mut output), 0);
    assert_eq!(buffer.push(9760, &[[0.75; 2]; 480]), 0);
    assert_eq!(buffer.read(9760, &mut output), 0);
    let gaps = buffer.gaps();
    assert_eq!(gaps.first_start, Some(0));
    assert_eq!(gaps.first_buffer_end, Some(9760));
    assert_eq!((gaps.expired, gaps.holes, gaps.underrun), (160, 320, 480));
}

#[test]
fn a_timestamp_jump_and_a_late_continuous_packet_have_different_coverage() {
    use studio_core::audio::ClockedInput;
    for late in [true, false] {
        let mut input = ClockedInput::default();
        let mut output = [[0.0; 2]; FRAMES];
        let data = [[0.5; 2]; FRAMES];
        input.push(0, &data, false).unwrap();
        if !late {
            assert!(input.push(960, &data, false).unwrap().reset);
        }
        assert_eq!(input.read(0, &mut output), FRAMES);
        assert_eq!(input.read(480, &mut output), 0);
        if late {
            assert!(!input.push(480, &data, false).unwrap().reset);
            input.push(960, &data, false).unwrap();
        }
        assert_eq!(input.read(960, &mut output), FRAMES);
        let gaps = input.gaps();
        assert_eq!(gaps.first_start, Some(480));
        assert_eq!(gaps.first_buffer_end, Some(if late { 480 } else { 1440 }));
        assert_eq!(
            (gaps.holes, gaps.underrun),
            if late { (0, 480) } else { (480, 0) }
        );
    }
}

#[test]
fn tied_gaps_retain_the_first_absolute_start_and_distinguish_valid_silence() {
    use studio_core::audio::TimelineBuffer;
    let mut buffer = TimelineBuffer::default();
    let mut block = [[0.0; 2]; FRAMES];
    buffer.push(12000, &block);
    buffer.read(12000, &mut block);
    assert_eq!(buffer.gaps().longest_start, None);
    buffer.read(12480, &mut block);
    buffer.read(13440, &mut block);
    assert_eq!(buffer.gaps().runs, 2);
    assert_eq!(buffer.gaps().longest_start, Some(12480));
}

#[test]
fn unrequested_intervals_and_replayed_blocks_do_not_count_as_dropouts() {
    use studio_core::audio::{ClockedInput, GapStats};
    let mut input = ClockedInput::default();
    let mut output = [[0.0; 2]; FRAMES];
    for first in [0, 960, 960, 1440] {
        assert_eq!(input.read(first, &mut output), 0);
    }
    assert_eq!(
        input.gaps(),
        GapStats {
            runs: 2,
            first_start: Some(0),
            first_buffer_end: None,
            expired: 0,
            holes: 0,
            underrun: 1440,
            current_frames: 960,
            latest_run: Some((960, 960)),
            longest_frames: 960,
            longest_start: Some(960),
        }
    );
}

#[test]
fn overlap_counts_positions_across_word_boundaries_and_keeps_valid_silence() {
    use studio_core::audio::TimelineBuffer;
    let coverage = |origin: u64, gap: std::ops::Range<usize>| {
        let mut timeline = TimelineBuffer::default();
        let silent = [[0.0; 2]; FRAMES];
        timeline.push(origin, &silent[..gap.start]);
        timeline.push(origin + gap.end as u64, &silent[gap.end..]);
        let mut output = [[1.0; 2]; FRAMES];
        let mask = timeline.read_coverage(origin, &mut output);
        assert_eq!(output, silent);
        assert_eq!(mask.received(), FRAMES - gap.len());
        assert!(mask.missing_offsets().eq(gap));
        mask
    };
    let a = coverage(101, 63..201);
    let b = coverage(101, 125..263);
    assert_eq!(a.shared_missing(&b), Some(76));
    assert_eq!(a.shared_missing(&coverage(101, 201..339)), Some(0));
    assert_eq!(a.shared_missing(&coverage(102, 63..201)), None);
    let empty = coverage(101, 0..FRAMES);
    assert_eq!(empty.shared_missing(&empty), Some(FRAMES));
    assert_eq!(empty.shared_missing(&coverage(101, 479..480)), Some(1));
}

#[test]
fn missing_offsets_skip_silence_and_mask_padding_across_a_ring_wrap() {
    use studio_core::audio::TimelineBuffer;
    let mut timeline = TimelineBuffer::default();
    let first = 9600 - 64;
    let silent = [[0.0; 2]; FRAMES];
    let gaps = [0, 1, 63, 64, 127, 383, 478, 479];
    for offset in 0..FRAMES {
        if !gaps.contains(&offset) {
            timeline.push(first + offset as u64, &silent[..1]);
        }
    }
    let block = timeline.read_coverage(first, &mut [[0.0; 2]; FRAMES]);
    assert!(block.missing_offsets().eq(gaps));
    timeline.push(first + FRAMES as u64, &silent);
    let full = timeline.read_coverage(first + FRAMES as u64, &mut [[0.0; 2]; FRAMES]);
    assert_eq!(full.missing_offsets().next(), None);
    assert!(block.missing_offsets().eq(gaps));
}

#[test]
fn shared_trace_merges_word_and_block_edges_and_stops_at_complete_runs() {
    use studio_core::audio::{SharedGaps, TimelineBuffer};
    let mut traced = SharedGaps::traced();
    let mut normal = SharedGaps::default();
    let mut source = TimelineBuffer::default();
    // Present silence separates 63 isolated misses and a trailing 64th run.
    for i in (1..126).step_by(2) {
        source.push(i, &[[0.0; 2]]);
    }
    source.push(1000, &[[0.0; 2]]);
    source.push(1002, &[[0.0; 2]]);
    let mut other = TimelineBuffer::default();
    for start in [0, 480, 960, 1440] {
        let a = source.read_coverage(start, &mut [[0.0; 2]; FRAMES]);
        let b = other.read_coverage(start, &mut [[0.0; 2]; FRAMES]);
        assert_eq!(traced.observe(&a, &b), normal.observe(&a, &b));
        assert_eq!(traced.totals(), normal.totals());
        assert_eq!(traced.longest(), normal.longest());
    }
    assert!(normal.trace().is_none());
    let (runs, omitted) = traced.trace().unwrap();
    assert_eq!(runs.len(), 64);
    assert_eq!(runs[0], 0..1);
    assert_eq!(runs[62], 124..125);
    assert_eq!(runs[63], 126..1000);
    assert_eq!(omitted, 2);
    assert_eq!(traced.longest(), Some(1003..1920));
}

#[test]
fn first_longest_shared_gap_spans_words_and_blocks_but_not_skipped_time() {
    use studio_core::audio::{SharedGaps, TimelineBuffer};
    let coverage = |origin: u64, gaps: &[std::ops::Range<usize>]| {
        let mut timeline = TimelineBuffer::default();
        for i in 0..FRAMES {
            if !gaps.iter().any(|gap| gap.contains(&i)) {
                timeline.push(origin + i as u64, &[[0.0; 2]]);
            }
        }
        timeline.read_coverage(origin, &mut [[0.0; 2]; FRAMES])
    };
    let mut shared = SharedGaps::traced();
    let left = coverage(100, &[0..155, 161..163, 351..480]);
    let right = coverage(100, &[60..157, 161..162, 345..480]);
    assert_eq!(shared.observe(&left, &coverage(101, &[])), None);
    assert_eq!(shared.longest(), None);
    assert_eq!(shared.observe(&left, &right), Some(95 + 1 + 129));
    assert_eq!(shared.longest(), Some(451..580));
    let next = coverage(580, &[0..200, 479..480]);
    assert_eq!(shared.observe(&next, &next), Some(201));
    assert_eq!(shared.longest(), Some(451..780));
    let tied = coverage(1200, &[0..329, 400..403]);
    assert_eq!(shared.observe(&tied, &tied), Some(332));
    assert_eq!(shared.longest(), Some(451..780));
    let empty = TimelineBuffer::default().read_coverage(1680, &mut [[0.0; 2]; FRAMES]);
    assert_eq!(shared.observe(&empty, &empty), Some(FRAMES));
    assert_eq!(shared.longest(), Some(1680..2160));
    let (runs, omitted) = shared.trace().unwrap();
    assert_eq!(omitted, 0);
    assert_eq!(
        runs,
        [
            160..255,
            261..262,
            451..780,
            1059..1060,
            1200..1529,
            1600..1603,
            1680..2160
        ]
    );
    assert_eq!(
        shared.observe(&coverage(2160, &[]), &coverage(2160, &[])),
        Some(0)
    );
}

#[test]
fn incomplete_audio_continues_across_input_changes_but_not_present_or_skipped_frames() {
    use studio_core::audio::{SharedGaps, TimelineBuffer};
    let coverage = |start: u64, missing: std::ops::Range<usize>| {
        let mut timeline = TimelineBuffer::default();
        for i in 0..FRAMES {
            if !missing.contains(&i) {
                timeline.push(start + i as u64, &[[0.0; 2]]);
            }
        }
        timeline.read_coverage(start, &mut [[0.0; 2]; FRAMES])
    };
    let mut gaps = SharedGaps::default();
    let a = coverage(100, 63..128);
    let b = coverage(100, 128..480);
    assert_eq!(gaps.observe(&a, &b), Some(0));
    assert_eq!(gaps.current_incomplete_frames(), 417);
    assert_eq!(gaps.longest(), None);
    let c = coverage(580, 0..65);
    assert_eq!(gaps.observe(&a, &c), None);
    assert_eq!(gaps.current_incomplete_frames(), 417);
    assert_eq!(gaps.observe(&c, &coverage(580, 64..83)), Some(1));
    assert_eq!(gaps.longest(), Some(644..645));
    assert_eq!(gaps.longest_incomplete(), Some(163..663));
    assert_eq!(gaps.current_incomplete_frames(), 0);
    let full = coverage(1060, 0..480);
    gaps.observe(&full, &full).unwrap();
    let tie = coverage(1540, 0..20);
    gaps.observe(&tie, &tie).unwrap();
    assert_eq!(gaps.longest_incomplete(), Some(163..663));
    for start in [2020, 2501] {
        let block = coverage(start, 0..480);
        gaps.observe(&block, &block).unwrap();
        assert_eq!(gaps.current_incomplete_frames(), 480);
        assert_eq!(gaps.longest_incomplete(), Some(163..663));
    }
    // An overlapping observation covers the previous end but starts a new read.
    let overlap = coverage(2800, 181..480);
    gaps.observe(&overlap, &overlap).unwrap();
    assert_eq!(gaps.current_incomplete_frames(), 299);
    assert_eq!(gaps.longest_incomplete(), Some(163..663));
}

#[test]
fn shared_loss_reasons_use_each_read_snapshot_and_the_earliest_tie() {
    use studio_core::audio::{GapBreakdown, SharedGaps, TimelineBuffer};
    let mut a = TimelineBuffer::default();
    let mut b = TimelineBuffer::default();
    let mut gaps = SharedGaps::default();
    let mut block = [[0.0; 2]; FRAMES];
    assert_eq!(gaps.longest_breakdown(), [GapBreakdown::default(); 2]);
    // A has advanced 137 frames past the start of retained history.
    // B has delivered nothing yet. Only B's next read will see the hole.
    a.push(9600 + 136, &[[0.0; 2]]);
    gaps.observe(
        &a.read_coverage(0, &mut block),
        &b.read_coverage(0, &mut block),
    );
    b.push(960, &[[0.0; 2]]);
    gaps.observe(
        &a.read_coverage(480, &mut block),
        &b.read_coverage(480, &mut block),
    );
    let expected = [
        GapBreakdown {
            expired: 137,
            holes: 823,
            underrun: 0,
        },
        GapBreakdown {
            expired: 0,
            holes: 480,
            underrun: 480,
        },
    ];
    assert_eq!(gaps.longest(), Some(0..960));
    let totals = gaps.totals();
    assert_eq!(totals.expired.underrun, 137);
    assert_eq!(totals.holes.underrun, 343);
    assert_eq!(totals.holes.holes, 480);
    assert_eq!(gaps.longest_breakdown(), expected);
    // A later tie has different causes and must not replace the first run.
    for first in [12000, 12480, 12960] {
        gaps.observe(
            &a.read_coverage(first, &mut block),
            &b.read_coverage(first, &mut block),
        );
        if first < 12960 {
            assert_eq!(gaps.longest_breakdown(), expected);
        }
    }
    assert_eq!(gaps.longest(), Some(12000..13440));
    assert_eq!(
        gaps.longest_breakdown(),
        [GapBreakdown {
            underrun: 1440,
            ..Default::default()
        }; 2]
    );
}

#[test]
fn simultaneous_loss_pairs_all_read_conditions_without_reclassifying_late_input() {
    use studio_core::audio::{GapBreakdown, SharedGaps, SharedLoss, TimelineBuffer};
    let mut shared = SharedGaps::default();
    assert_eq!(shared.totals(), SharedLoss::default());
    let mut first = 1_u64 << 36;
    let mut expected = [[0; 3]; 3];
    // Select a distinct shared length for each combination. Present silence
    // between missing positions must never contribute to any counter.
    for (left, row) in expected.iter_mut().enumerate() {
        for (right, count) in row.iter_mut().enumerate() {
            let missing = 71 + left * 27 + right * 3;
            let input = |kind| {
                let mut buffer = TimelineBuffer::default();
                let end = first + FRAMES as u64;
                match kind {
                    0 => {
                        // Only the first missing positions are expired.
                        let boundary = first + missing as u64;
                        buffer.push(boundary, &vec![[0.0; 2]; FRAMES - missing]);
                        buffer.push(boundary + 9599, &[[0.0; 2]]);
                    }
                    1 => {
                        buffer.push(first + missing as u64, &vec![[0.0; 2]; FRAMES - missing]);
                    }
                    _ => {
                        // No data has arrived as of this read.
                    }
                }
                let block = buffer.read_coverage(first, &mut [[0.0; 2]; FRAMES]);
                buffer.push(end, &[[0.0; 2]; FRAMES]);
                block
            };
            let a = input(left);
            let b = input(right);
            let n = if left == 2 && right == 2 {
                FRAMES
            } else {
                missing
            };
            *count = n as u64;
            assert_eq!(shared.observe(&a, &b), Some(n));
            first += FRAMES as u64 * 2;
        }
    }
    let [expired, holes, underrun] = expected.map(|[expired, holes, underrun]| GapBreakdown {
        expired,
        holes,
        underrun,
    });
    let totals = SharedLoss {
        expired,
        holes,
        underrun,
    };
    assert_eq!(shared.totals(), totals);
    let mut empty = TimelineBuffer::default();
    let a = empty.read_coverage(0, &mut [[0.0; 2]; FRAMES]);
    let b = empty.read_coverage(1, &mut [[0.0; 2]; FRAMES]);
    assert_eq!(shared.observe(&a, &b), None);
    assert_eq!(shared.totals(), totals);
}

#[test]
fn project_rate_mono_and_stereo_preserve_levels_gain_and_continuity() {
    for (layout, samples, right) in [
        (Layout::Mono, vec![0.75; FRAMES], 0.375),
        (Layout::Stereo, [0.75, -0.25].repeat(FRAMES), -0.125),
    ] {
        let mut input = Source::default();
        let mut mix = [[0.25, -0.5]; FRAMES];
        let muted = input
            .add(Some(block(0, 48000, layout, &samples)), 0.0, &mut mix)
            .unwrap();
        assert!(muted.discontinuity);
        assert_eq!(muted.levels, Default::default());
        assert_eq!(mix, [[0.25, -0.5]; FRAMES]);
        let meter = input
            .add(Some(block(480, 48000, layout, &samples)), 0.5, &mut mix)
            .unwrap();
        assert!(!meter.discontinuity);
        assert_eq!(mix, [[0.625, right - 0.5]; FRAMES]);
        assert_eq!(meter.levels.peak, 0.375);
        assert_eq!(
            meter.levels.rms,
            ((0.375_f32.powi(2) + right.powi(2)) / 2.0).sqrt()
        );
        let before = mix;
        let mut invalid = samples;
        *invalid.last_mut().unwrap() = f32::NAN;
        assert_eq!(
            input
                .add(Some(block(960, 48000, layout, &invalid)), 0.0, &mut mix)
                .unwrap_err(),
            MixError::InvalidSamples
        );
        assert_eq!(mix, before);
    }
}

#[test]
fn direct_peak_uses_both_channels_and_validates_every_magnitude_before_mixing() {
    for layout in [Layout::Mono, Layout::Stereo] {
        let mut samples = vec![-0.0; FRAMES * layout.channels()];
        samples[0] = 0.875;
        *samples.last_mut().unwrap() = -1.0;
        let mut source = Source::default();
        let mut mix = [[0.25; 2]; FRAMES];
        let meter = source
            .add(Some(block(0, 48000, layout, &samples)), 1.75, &mut mix)
            .unwrap();
        assert_eq!(meter.levels.peak, 1.75);
        assert_eq!(mix[FRAMES - 1][1], -1.5);

        let before = mix;
        let over = f32::from_bits(1.0_f32.to_bits() + 1);
        for bad in [over, -over, f32::NEG_INFINITY, f32::from_bits(0xff80_0001)] {
            for index in [0, samples.len() / 2, samples.len() - 1] {
                let saved = samples[index];
                samples[index] = bad;
                for gain in [0.0, 1.0] {
                    let input = block(480, 48000, layout, &samples);
                    assert_eq!(
                        source.add(Some(input), gain, &mut mix).unwrap_err(),
                        MixError::InvalidSamples
                    );
                    assert_eq!(mix, before);
                }
                samples[index] = saved;
            }
        }
        let resumed = source
            .add(Some(block(480, 48000, layout, &samples)), 1.0, &mut mix)
            .unwrap();
        assert!(resumed.discontinuity);
    }
}

#[test]
fn surround_routes_each_speaker_before_gain_and_metering_at_both_rates() {
    for (layout, front, centre, surround) in [
        (Layout::Surround51, 0.41421357, 0.29289323, 0.29289323),
        (Layout::Surround71, 0.36939806, 0.26120389, 0.18469903),
    ] {
        let channels = layout.channels();
        for rate in [44_100, 48_000] {
            for speaker in 0..channels {
                let mut frame = vec![0.; channels];
                frame[speaker] = 1.;
                let data = frame.repeat((rate / 100) as usize);
                let [l, r]: [f32; 2] = match speaker {
                    0 => [front, 0.],
                    1 => [0., front],
                    2 => [centre; 2],
                    3 => [0.; 2],
                    4 | 6 => [surround, 0.],
                    5 | 7 => [0., surround],
                    _ => unreachable!(),
                };
                let mut mix = [[0.25, -0.25]; FRAMES];
                let meter = Source::default()
                    .add(Some(block(0, rate, layout, &data)), 0.5, &mut mix)
                    .unwrap();
                assert!(
                    mix.iter()
                        .all(|&[left, right]| (left - 0.25 - l * 0.5).abs() < 1e-6
                            && (right + 0.25 - r * 0.5).abs() < 1e-6)
                );
                assert!((meter.levels.peak - 0.5 * l.max(r)).abs() < 1e-6);
                assert!((meter.levels.rms - 0.5 * ((l * l + r * r) * 0.5).sqrt()).abs() < 1e-6);
            }
        }
    }
}

#[test]
fn surround_keeps_muted_interpolation_history_and_resets_on_layout_change() {
    for (layout, other) in [
        (Layout::Surround51, Layout::Surround71),
        (Layout::Surround71, Layout::Surround51),
    ] {
        let mut source = Source::default();
        let mut mix = [[0.; 2]; FRAMES];
        let mut data = vec![0.; 441 * layout.channels()];
        data[440 * layout.channels()..].fill(1.);
        let muted = source
            .add(Some(block(0, 44100, layout, &data)), 0., &mut mix)
            .unwrap();
        assert!(muted.discontinuity);
        assert_eq!(mix, [[0.; 2]; FRAMES]);
        let silent = vec![0.; data.len()];
        let meter = source
            .add(Some(block(441, 44100, layout, &silent)), 1., &mut mix)
            .unwrap();
        assert!(!meter.discontinuity);
        assert!((mix[0][0] - 39. / 480.).abs() < 1e-6);
        assert_eq!(mix[0][0], mix[0][1]);
        assert!(mix[1..].iter().all(|s| *s == [0.; 2]));
        source
            .add(Some(block(882, 44100, layout, &data)), 0., &mut mix)
            .unwrap();
        let before = mix;
        let changed = vec![0.; 441 * other.channels()];
        let meter = source
            .add(Some(block(1323, 44100, other, &changed)), 1., &mut mix)
            .unwrap();
        assert!(meter.discontinuity);
        assert_eq!(mix, before);
    }
}

#[test]
fn surround_preserves_headroom_and_validates_even_ignored_lfe_and_muted_input() {
    for layout in [Layout::Surround51, Layout::Surround71] {
        let mut data = vec![1.; FRAMES * layout.channels()];
        let mut mix = [[0.25; 2]; FRAMES];
        let mut source = Source::default();
        source
            .add(Some(block(0, 48000, layout, &data)), 1., &mut mix)
            .unwrap();
        assert_eq!(mix, [[1.25; 2]; FRAMES]);
        for (gain, bad) in [(0., f32::NAN), (1., f32::INFINITY), (1., -1.1)] {
            data[(FRAMES - 1) * layout.channels() + 3] = bad;
            assert_eq!(
                source
                    .add(Some(block(480, 48000, layout, &data)), gain, &mut mix)
                    .unwrap_err(),
                MixError::InvalidSamples
            );
            assert_eq!(mix, [[1.25; 2]; FRAMES]);
        }
        limit(&mut mix);
        assert_eq!(mix, [[1.; 2]; FRAMES]);
    }
}
