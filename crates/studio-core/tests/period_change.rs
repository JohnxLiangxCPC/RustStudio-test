//! Controlled replay of a 1024-to-256 frame period change. Keep the
//! timestamps and PCM identical when varying the discontinuity flags.
use studio_core::audio::{BlockCoverage, ClockedInput, FRAMES, SharedGaps};

const PREVIOUS_END: u64 = 114_471;
const BLOCK: u64 = 114_240;

fn replay(offset: u64, marked: bool, expected_reset: bool) -> BlockCoverage {
    let mut input = ClockedInput::default();
    let signal = [0.5, -0.5];
    input
        .push(PREVIOUS_END - 1024, &[signal; 1024], false)
        .unwrap();
    let next = input
        .push(PREVIOUS_END + offset, &[signal; 256], marked)
        .unwrap();
    assert_eq!(next.reset, expected_reset);
    let mut mixed = [[0.0; 2]; FRAMES];
    let coverage = input.read_coverage(BLOCK, &mut mixed);
    let gap = PREVIOUS_END..PREVIOUS_END + offset;
    for (i, frame) in mixed.iter().enumerate() {
        let missing = expected_reset && gap.contains(&(BLOCK + i as u64));
        if missing {
            assert_eq!(*frame, [0.0; 2]);
        } else {
            assert!((frame[0] - signal[0]).abs() < 1e-6 && (frame[1] - signal[1]).abs() < 1e-6);
        }
    }
    assert_eq!(
        coverage.received(),
        FRAMES - if expected_reset { offset as usize } else { 0 }
    );
    coverage
}

#[test]
fn shared_short_gap_requires_both_clocks_to_restart_at_the_same_positions() {
    for system in [false, true] {
        for mic in [false, true] {
            let a = replay(23, system, system);
            let b = replay(23, mic, mic);
            let mut gaps = SharedGaps::traced();
            let shared = system && mic;
            assert_eq!(gaps.observe(&a, &b), Some(if shared { 23 } else { 0 }));
            let (spans, omitted) = gaps.trace().unwrap();
            assert_eq!(omitted, 0);
            if shared {
                assert_eq!(spans.len(), 1);
                assert_eq!(spans[0], 114_471..114_494);
            } else {
                assert!(spans.is_empty());
            }
        }
    }
}

#[test]
fn unmarked_period_change_respects_the_two_millisecond_threshold() {
    replay(96, false, false);
    replay(97, false, true);
    replay(96, true, true);
}
