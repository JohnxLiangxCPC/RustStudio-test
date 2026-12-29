//! Compare bounded ring reads with an absolute, non-wrapping sample map.
use std::collections::{BTreeMap, BTreeSet};
use studio_core::audio::{FRAMES, TimelineBuffer};

const CAP: usize = FRAMES * 20;

#[test]
fn late_fills_jumps_and_partial_reads_match_absolute_positions() {
    let mut timeline = TimelineBuffer::default();
    let mut reference = BTreeMap::new();
    let mut pending = BTreeSet::new();
    let mut late = studio_core::audio::LateFrames::default();
    let mut gaps = studio_core::audio::GapStats::default();
    let base = (1_u64 << 54) + 9351;
    let mut cursor = base;
    let mut latest = 0;
    let mut consumed = 0;
    let mut seed = 47u64;
    let mut random = |bound| {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
        (seed >> 32) % bound
    };
    for turn in 0..1200 {
        if turn % 67 == 0 {
            cursor += 3 * CAP as u64 + 19;
            reference.clear();
        }
        cursor += random(900);
        let first = cursor + random(4600) - 1200;
        let len = if turn % 127 == 0 {
            CAP + 5
        } else {
            random(1100) as usize
        };
        let packet: Vec<_> = (0..len).map(|n| [turn as f32, n as f32]).collect();
        let end = first + len as u64;
        for pos in first..end.min(consumed) {
            if pending.remove(&pos) {
                match consumed - pos {
                    1..=480 => late.within_10ms += 1,
                    481..=2400 => late.through_50ms += 1,
                    2401..=9600 => late.through_200ms += 1,
                    _ => (),
                }
            }
        }
        if len > 0 && end > consumed {
            latest = latest.max(end);
        }
        let oldest = consumed.max(latest.saturating_sub(CAP as u64));
        let start = first.max(oldest);
        for index in start..end {
            reference.insert(index, packet[(index - first) as usize]);
        }
        assert_eq!(
            timeline.push(first, &packet) as u64,
            end.saturating_sub(start)
        );
        assert_eq!(timeline.late_frames(), late, "turn {turn}");
        let read = cursor.saturating_sub(random(1800));
        let mut actual = [[-1.0; 2]; FRAMES];
        let coverage = timeline.read_coverage(read, &mut actual);
        let mut missing = coverage.missing_offsets();
        if read > consumed {
            gaps.current_frames = 0;
        }
        let mut expected = 0;
        for (n, sample) in actual.iter().enumerate() {
            let index = read + n as u64;
            if index >= consumed && index >= latest {
                pending.insert(index);
            }
            let value = reference.get(&index).filter(|_| index >= oldest);
            expected += usize::from(value.is_some());
            if value.is_some() {
                gaps.current_frames = 0;
            } else {
                assert_eq!(missing.next(), Some(n));
                if index >= consumed {
                    if gaps.first_start.is_none() {
                        gaps.first_start = Some(index);
                        gaps.first_buffer_end = (latest != 0).then_some(latest);
                    }
                    if index < oldest {
                        gaps.expired += 1;
                    } else if index < latest {
                        gaps.holes += 1;
                    } else {
                        gaps.underrun += 1;
                    }
                    gaps.runs += u64::from(gaps.current_frames == 0);
                    gaps.current_frames += 1;
                    gaps.latest_run = Some((index + 1 - gaps.current_frames, gaps.current_frames));
                    if gaps.current_frames > gaps.longest_frames {
                        gaps.longest_frames = gaps.current_frames;
                        gaps.longest_start = Some(index + 1 - gaps.current_frames);
                    }
                }
            }
            assert_eq!(
                *sample,
                value.copied().unwrap_or_default(),
                "turn {turn}, index {index}"
            );
        }
        assert_eq!(missing.next(), None);
        assert_eq!(coverage.received(), expected, "turn {turn}");
        assert_eq!(timeline.gaps(), gaps, "turn {turn}");
        consumed = consumed.max(read + FRAMES as u64);
        pending = pending.split_off(&consumed.saturating_sub(CAP as u64));
        reference = reference.split_off(&consumed.max(oldest));
    }
}

#[test]
fn never_replay_a_prior_lap_as_future_or_wrapped_audio() {
    let mut timeline = TimelineBuffer::default();
    let start = u64::MAX - CAP as u64 - 32;
    let full = vec![[1.0; 2]; CAP];
    assert_eq!(timeline.push(start, &full), CAP);
    let mut out = [[1.0; 2]; FRAMES];
    assert_eq!(timeline.read(u64::MAX - 34, &mut out), 2);
    assert!(out[2..].iter().all(|s| *s == [0.0; 2]));
    assert_eq!(timeline.gaps().longest_start, Some(u64::MAX - 32));
    assert_eq!(timeline.push(u64::MAX - 10, &full), 0);
}

#[test]
fn wholly_missing_blocks_clear_stale_pcm_and_only_charge_the_unread_tail() {
    let first = (1_u64 << 54) + 127;
    let mut out = [[0.5; 2]; FRAMES];
    for future in [false, true] {
        let mut timeline = TimelineBuffer::default();
        timeline.push(first - CAP as u64, &vec![[0.75; 2]; CAP]);
        if future {
            // Retention starts 32 frames into the first missing block.
            timeline.push(first + CAP as u64 + 31, &[[1.0; 2]]);
        }
        for offset in [0, 37, 37, 0] {
            out.fill([0.5; 2]);
            let coverage = timeline.read_coverage(first + offset, &mut out);
            assert!(coverage.missing_offsets().eq(0..FRAMES));
            assert_eq!(out, [[0.0; 2]; FRAMES]);
        }
        let gaps = timeline.gaps();
        assert_eq!(gaps.runs, 1);
        assert_eq!(gaps.longest_start, Some(first));
        assert_eq!(gaps.longest_frames, 517);
        assert_eq!(gaps.current_frames, 517);
        assert_eq!(
            (gaps.expired, gaps.holes, gaps.underrun),
            if future { (32, 485, 0) } else { (0, 0, 517) }
        );
        timeline.push(first, &[[0.0; 2]; 517]);
        assert_eq!(timeline.late_frames().total(), if future { 0 } else { 517 });
        timeline.push(first + 517, &[[0.0; 2]; FRAMES]);
        assert_eq!(timeline.read(first + 517, &mut out), FRAMES);
        assert_eq!(timeline.gaps().current_frames, 0);
    }
}

#[test]
fn wrapped_silent_block_ends_a_gap_only_when_present() {
    for split in [1, 63, 64, 127, 256, 479] {
        let first = (CAP - split) as u64;
        let mut timeline = TimelineBuffer::default();
        let mut out = [[1.0; 2]; FRAMES];
        assert_eq!(timeline.read(first - FRAMES as u64, &mut out), 0);
        let gap = timeline.gaps();
        assert_eq!(gap.current_frames, FRAMES as u64);
        let silent = [[0.0; 2]; FRAMES];
        timeline.push(first, &silent);
        assert_eq!(timeline.read(first, &mut out), FRAMES);
        assert_eq!(out, silent);
        assert_eq!(timeline.gaps().current_frames, 0);
        assert_eq!(timeline.gaps().longest_start, gap.longest_start);
        assert_eq!(timeline.read(first, &mut out), 0);
        assert_eq!(timeline.gaps().current_frames, 0);

        let mut sparse = TimelineBuffer::default();
        sparse.push(first, &silent[..split]);
        sparse.push(first + split as u64 + 1, &silent[split + 1..]);
        assert_eq!(sparse.read(first, &mut out), FRAMES - 1);
        assert_eq!(sparse.gaps().first_start, Some(CAP as u64));
        assert_eq!(sparse.gaps().longest_frames, 1);
    }
}

#[test]
fn count_late_underruns_once_without_replaying_or_reclassifying_them() {
    let mut timeline = TimelineBuffer::default();
    let base = (1_u64 << 56) + 17;
    let mut block = [[0.0; 2]; FRAMES];
    for i in 0..21 {
        timeline.read(base + i * FRAMES as u64, &mut block);
    }
    let gaps = timeline.gaps();
    assert_eq!(gaps.underrun, 21 * 480);
    let late = vec![[0.; 2]; CAP + FRAMES];
    assert_eq!(timeline.push(base, &late), 0);
    assert_eq!(timeline.push(base, &late), 0);
    let counted = timeline.late_frames();
    assert_eq!(counted.within_10ms, 480);
    assert_eq!(counted.through_50ms, 1920);
    assert_eq!(counted.through_200ms, 7200);
    assert_eq!(counted.total(), 9600);
    assert_eq!(timeline.gaps(), gaps);
    assert_eq!(timeline.read(base + 20 * 480, &mut block), 0);
}

#[test]
fn distinguish_late_prefixes_from_holes_skips_and_old_ring_laps() {
    let mut timeline = TimelineBuffer::default();
    let mut block = [[1.0; 2]; FRAMES];
    timeline.push(240, &[[0.0; 2]; 120]);
    assert_eq!(timeline.read(0, &mut block), 120);
    assert_eq!(timeline.push(0, &[[1.; 2]; 600]), 120);
    assert_eq!(timeline.late_frames().total(), 120);
    assert_eq!(timeline.read(480, &mut block), 120);
    assert!(block[..120].iter().all(|sample| *sample == [1.; 2]));
    assert!(block[120..].iter().all(|sample| *sample == [0.; 2]));
    let lap = 151 * 64;
    timeline.read(lap + 960, &mut block);
    // The first 960 positions of this lap were never requested.
    timeline.push(lap, &[[0.; 2]; 960]);
    assert_eq!(timeline.late_frames().total(), 120);
    timeline.push(lap + 1100, &[[0.; 2]; 20]);
    timeline.push(lap + 1110, &[[0.; 2]; 30]);
    assert_eq!(timeline.late_frames().total(), 160);
}

#[test]
fn every_word_alignment_preserves_wrapped_masks_and_clips_the_final_word() {
    for shift in 0..64 {
        let mut timeline = TimelineBuffer::default();
        let first = (CAP * 2 - 128 + shift) as u64;
        let mut block = [[1.0; 2]; FRAMES];
        // The previous lap is full. Leave holes across the ring boundary,
        // then restore only selected samples, including valid silence.
        timeline.push(first - CAP as u64, &vec![[0.75; 2]; CAP]);
        timeline.push(first + 478, &[[0.25; 2]]);
        for offset in [0, 1, 62, 63, 64, 65, 127, 128, 255, 448, 477] {
            timeline.push(first + offset, &[[0.0; 2]]);
        }
        let coverage = timeline.read_coverage(first, &mut block);
        let missing: Vec<_> = (0..FRAMES)
            .filter(|i| !matches!(i, 0 | 1 | 62..=65 | 127 | 128 | 255 | 448 | 477 | 478))
            .collect();
        assert_eq!(coverage.missing_offsets().collect::<Vec<_>>(), missing);
        assert_eq!(coverage.received(), 12);
        assert_eq!(block[478], [0.25; 2]);
        block[478] = [0.0; 2];
        assert_eq!(block, [[0.0; 2]; FRAMES]);
        let gaps = timeline.gaps();
        assert_eq!((gaps.holes, gaps.underrun), (467, 1));
        let repeated = timeline.read_coverage(first, &mut block);
        assert!(repeated.missing_offsets().eq(0..FRAMES));
        assert_eq!(timeline.gaps(), gaps);
    }
}

#[cfg(not(debug_assertions))]
#[test]
#[ignore = "run alone with --release --nocapture"]
fn compare_gap_patterns() {
    use std::{hint::black_box, time::Instant};
    const BLOCKS: u64 = 30_000;
    let packet = [[0.35; 2]; FRAMES];
    for (pattern, expected) in [
        ("full", 480),
        ("hole", 296),
        ("interrupted", 120),
        ("late", 0),
    ] {
        let mut times = Vec::new();
        for round in 0..22 {
            let mut ring = TimelineBuffer::default();
            let mut output = packet;
            let mut count = 0;
            let start = Instant::now();
            for i in 0..BLOCKS {
                let first = (1 << 54) + 111 + i * FRAMES as u64;
                match pattern {
                    "hole" => {
                        ring.push(first, black_box(&packet[..139]));
                        ring.push(first + 323, black_box(&packet[323..]));
                    }
                    "late" => (),
                    "interrupted" if i % 4 != 3 => (),
                    _ => {
                        ring.push(first, black_box(&packet));
                    }
                }
                let coverage = ring.read_coverage(first, black_box(&mut output));
                count += black_box(&coverage).received() as u64;
                black_box(&output);
                if pattern == "late" {
                    ring.push(first, black_box(&packet));
                }
            }
            let elapsed = start.elapsed();
            assert_eq!(count, BLOCKS * expected);
            let late = if pattern == "late" {
                BLOCKS * FRAMES as u64
            } else {
                0
            };
            assert_eq!(ring.late_frames().total(), late);
            if round >= 2 {
                times.push(elapsed);
            }
        }
        times.sort_unstable();
        let ns = (times[9] + times[10]).as_nanos() / (2 * u128::from(BLOCKS));
        eprintln!("{pattern}: {ns} ns/block");
    }
}
