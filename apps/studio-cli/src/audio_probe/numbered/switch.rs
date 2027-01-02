//! Replay the two +128 frame offsets at the 128 to 256 transition.
//! Supply all packets before reading to exclude scheduler-induced underruns.
use super::super::EndpointStats;
use super::{Mode, Trace, blocks, mixed, sample};
use studio_core::audio::{ClockedInput, FRAMES};

const STEP: usize = 128;

fn replay(jumps: u8, source_jumps: u8, wide: bool, duplicate: bool) {
    let mut stats = EndpointStats::default();
    let mode = Mode::Blocks(blocks::Blocks::new(), mixed::Mixed::new());
    stats.dispatch.numbered = Some(Trace(mode));
    let mut input = ClockedInput::default();
    let mut at = 0;
    let mut source = 0usize;
    let mut expected = vec![];
    let mut losses = vec![];
    for index in 0..8 {
        let boundary = |mask: u8| (1..=2).contains(&index) && mask & (1 << (index - 1)) != 0;
        let before = source.saturating_sub(1);
        if boundary(source_jumps) {
            source += STEP;
        }
        if boundary(jumps) {
            losses.push(format!(
                "system labelled loss: {at} {} {before} {source}",
                at + STEP
            ));
            expected.extend([[0.0; 2]; STEP]);
            at += STEP;
        }
        let width = if wide && index >= 2 { 256 } else { 128 };
        let pcm: Vec<_> = (source..source + width)
            .map(|n| [sample(n as u32); 2])
            .collect();
        stats.observe(&mut input, at as u64, &pcm, false);
        if index == 1 && duplicate {
            // A different valid source sequence at an already accepted start.
            let other = std::array::from_fn::<_, STEP, _>(|i| [sample(5000 + i as u32); 2]);
            stats.observe(&mut input, at as u64, &other, false);
        }
        at += width;
        source += width;
        expected.extend(pcm);
    }

    assert_eq!(stats.size_changes, u64::from(wide));
    assert_eq!(stats.rejected_frames, u64::from(duplicate) * STEP as u64);
    assert_eq!(stats.resyncs, u64::from(jumps.count_ones()));
    let rate = input.rate_stats();
    assert_eq!(rate.accepted_frames(), at as u64 - stats.resyncs * 128);
    assert_eq!(rate.resets.forward, stats.resyncs);
    let trace = stats.dispatch.numbered.as_mut().unwrap();
    for first in [0, FRAMES] {
        let mut out = [[0.0; 2]; FRAMES];
        let mask = input.read_coverage(first as u64, &mut out);
        trace.observe_mix(first as u64, &out, &mask);
        assert_eq!(out[..], expected[first..first + FRAMES]);
    }
    let gaps = input.gaps();
    assert_eq!((gaps.expired, gaps.underrun), (0, 0));
    assert_eq!(gaps.holes, 128 * stats.resyncs);
    let mut out = Vec::new();
    trace.write(&mut out).unwrap();
    let text = String::from_utf8(out).unwrap();
    let observed: Vec<_> = text
        .lines()
        .filter(|s| s.starts_with("system labelled loss:"))
        .collect();
    assert_eq!(observed, losses);
}

#[test]
fn distinguish_spacing_from_content_width_and_rejection() {
    for jumps in 0..4 {
        for source_jumps in 0..4 {
            for wide in [false, true] {
                for duplicate in [false, true] {
                    replay(jumps, source_jumps, wide, duplicate);
                }
            }
        }
    }
}

// The gap return spans two 480-frame reads. Its duplicate can arrive
// either before the first read or after 96 frames have been consumed.
#[test]
fn pre_gain_rejected_source_replay() {
    for delayed in [false, true] {
        for repeated_label in [false, true] {
            let mut stats = EndpointStats::default();
            let mode = Mode::Blocks(blocks::Blocks::new(), mixed::Mixed::new());
            stats.dispatch.numbered = Some(Trace(mode));
            let mut input = ClockedInput::default();
            let read = |first: u64, stats: &mut EndpointStats, input: &mut ClockedInput| {
                let mut out = [[0.0; 2]; FRAMES];
                let mask = input.read_coverage(first, &mut out);
                let trace = stats.dispatch.numbered.as_mut().unwrap();
                trace.observe_mix(first, &out, &mask);
                for (i, pair) in out.iter().enumerate() {
                    let pos = first as u32 + i as u32;
                    let expected = match pos {
                        0..256 => sample(pos),
                        256..384 => 0.0,
                        384..512 => sample(pos - 128),
                        _ if repeated_label => sample(pos - 128),
                        _ => sample(pos),
                    };
                    assert_eq!(*pair, [expected; 2]);
                }
            };
            for p in 0..8_u32 {
                if p == 3 && delayed {
                    read(0, &mut stats, &mut input);
                }
                let start = if p == 2 { 384 } else { p * 128 };
                let source = (p - u32::from(repeated_label && p >= 3)) * 128;
                let pcm = std::array::from_fn::<_, STEP, _>(|i| [sample(source + i as u32); 2]);
                stats.observe(&mut input, u64::from(start), &pcm, false);
                assert_eq!(stats.rejected, u64::from(p >= 3));
            }
            if !delayed {
                read(0, &mut stats, &mut input);
            }
            read(FRAMES as u64, &mut stats, &mut input);
            assert_eq!(input.gaps().holes, 128);
            assert_eq!(stats.rejected_frames, 128);
            assert_eq!(stats.dispatch.rejected_repeat_after_gap, 1);
            let mut out = Vec::new();
            stats.dispatch.numbered.unwrap().write(&mut out).unwrap();
            let text = String::from_utf8(out).unwrap();
            println!("\npre-gain replay {delayed} {repeated_label}\n{text}end replay");
        }
    }
}
