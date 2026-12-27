use studio_core::audio::{ClockResets, DeviceClock, RateStats};

#[test]
fn one_hour_of_opposing_device_rates_remains_stable_with_packet_jitter() {
    let mut clocks = [DeviceClock::default(), DeviceClock::default()];
    let mut worst = [0.0_f64; 2];
    let origin = 1_u64 << 56;
    for packet in 0_u64..=360_000 {
        for (i, ppm) in [125_i64, -175].into_iter().enumerate() {
            let stamp = origin + packet * 480 * 1_000_000 / (1_000_000 + ppm) as u64;
            let jitter = (packet * 3) % 7;
            let reading = clocks[i].observe(stamp + jitter, 480, false).unwrap();
            assert_eq!(reading.reset, packet == 0);
            if packet >= 3000 {
                let error = (reading.rate_ppm.unwrap() - ppm as f64).abs();
                worst[i] = worst[i].max(error);
            }
        }
    }
    for (clock, expected) in clocks.iter().zip([125.0, -175.0]) {
        let stats = clock.rate_stats();
        assert_eq!(stats.windows, 3600);
        assert_eq!(stats.input_frames, 3600 * 48_000);
        assert_eq!(stats.interrupted_frames, 0);
        assert_eq!(stats.pending_frames, 480);
        assert_eq!(stats.accepted_frames(), 360_001 * 480);
        assert_eq!(stats.outside_limit, 0);
        assert!((stats.mean_ppm().unwrap() - expected).abs() < 0.05);
    }
    assert!(worst.iter().all(|&error| error < 30.0), "{worst:?}");
}

#[test]
fn gaps_and_device_interruptions_reset_the_estimate_but_old_data_is_ignored() {
    let mut clock = DeviceClock::default();
    assert!(clock.observe(0, 0, false).is_none());
    assert!(clock.observe(0, 9601, false).is_none());
    assert!(clock.observe(u64::MAX, 480, false).is_none());
    for n in 0..100 {
        clock.observe(n * 480, 480, false).unwrap();
    }
    assert!(clock.observe(480, 480, false).is_none());
    assert_eq!(
        clock.observe(48_000, 480, false).unwrap().rate_ppm,
        Some(0.0)
    );
    let gap = clock.observe(49_000, 480, false).unwrap();
    assert!(gap.reset && gap.rate_ppm.is_none());
    let restart = clock.observe(100, 480, true).unwrap();
    assert!(restart.reset && restart.rate_ppm.is_none());
    assert!(!clock.observe(580, 480, false).unwrap().reset);
}

#[test]
fn variable_packets_measure_elapsed_samples_instead_of_packet_count() {
    let mut clock = DeviceClock::default();
    let mut first = 10;
    for _ in 0..50 {
        for frames in [240, 720] {
            clock.observe(first, frames, false).unwrap();
            first += frames as u64;
        }
    }
    assert_eq!(
        clock.observe(first, 240, false).unwrap().rate_ppm,
        Some(0.0)
    );
}

use studio_core::audio::{ClockedInput, FRAMES};

#[test]
fn nominal_rate_is_bit_exact_across_packet_boundaries() {
    let mut stream = ClockedInput::default();
    let samples: [[f32; 2]; FRAMES] =
        std::array::from_fn(|n| [n as f32 / 480.0, -(n as f32) / 480.0]);
    stream.push(100, &samples[..117], false).unwrap();
    stream.push(217, &samples[117..], false).unwrap();
    let mut output = [[0.; 2]; FRAMES];
    assert_eq!(stream.read(100, &mut output), FRAMES);
    assert_eq!(samples, output);
}

#[test]
fn discontinuity_keeps_the_gap_silent_without_blending_the_old_tail() {
    let mut stream = ClockedInput::default();
    stream.push(0, &[[1.; 2]; 240], false).unwrap();
    stream.push(300, &[[-1.; 2]; 180], true).unwrap();
    let mut output = [[0.; 2]; FRAMES];
    assert_eq!(stream.first_skip(), Some(240..300));
    assert_eq!(stream.read(0, &mut output), 420);
    assert_eq!(output[..240], [[1.; 2]; 240]);
    assert_eq!(output[240..300], [[0.; 2]; 60]);
    assert_eq!(output[300..], [[-1.; 2]; 180]);
    assert!(stream.push(300, &[], false).is_none());
    assert!(stream.push(200, &[[0.; 2]], false).is_none());
}

#[test]
fn resync_replaces_the_unplayed_tail_across_a_ring_boundary() {
    // A device may explicitly restart, or its next increasing timestamp
    // can overlap the previous packet by more than the 2 ms tolerance.
    for (offset, explicit) in [(0, true), (113, true), (113, false)] {
        let mut stream = ClockedInput::default();
        let first = 9600 - 217;
        stream.push(first, &[[0.75; 2]; FRAMES], false).unwrap();
        let restart = first + offset as u64;
        let replacement = [[-0.25; 2]; 79];
        assert!(stream.push(restart, &replacement, explicit).unwrap().reset);
        let mut output = [[1.; 2]; FRAMES];
        let end = offset + replacement.len();
        assert_eq!(stream.read(first, &mut output), end);
        assert!(output[..offset].iter().all(|&s| s == [0.75; 2]));
        assert_eq!(&output[offset..end], &replacement);
        assert!(output[end..].iter().all(|&s| s == [0.; 2]));
        assert_eq!(stream.gaps().first_buffer_end, Some(first + end as u64));
        assert_eq!(stream.gaps().underrun, (FRAMES - end) as u64);
        assert_eq!(stream.first_skip(), None);
    }
}

#[test]
fn resync_can_rewind_more_than_one_lap_without_revealing_old_samples() {
    let mut stream = ClockedInput::default();
    let first = 1_u64 << 56;
    let distant = first + 3 * 9600;
    stream.push(distant, &[[0.75; 2]; FRAMES], false).unwrap();
    stream.push(first + 120, &[[0.; 2]; 120], true).unwrap();
    let mut output = [[1.; 2]; FRAMES];
    assert_eq!(stream.read(first, &mut output), 120);
    assert_eq!(output, [[0.; 2]; FRAMES]);
    let gaps = stream.gaps();
    assert_eq!((gaps.expired, gaps.holes, gaps.underrun), (0, 120, 240));
    assert_eq!(stream.read(distant, &mut output), 0);
    assert_eq!(output, [[0.; 2]; FRAMES]);
}

#[test]
fn rejected_packets_do_not_truncate_the_current_sequence() {
    let mut stream = ClockedInput::default();
    let data = [[0.5; 2]; FRAMES];
    stream.push(100, &data, false).unwrap();
    assert!(stream.push(0, &[], true).is_none());
    assert!(stream.push(0, &[[0.; 2]], false).is_none());
    assert!(stream.push(100, &[[0.; 2]], false).is_none());
    let mut output = [[0.; 2]; FRAMES];
    assert_eq!(stream.read(100, &mut output), FRAMES);
    assert_eq!(output, data);
}

#[test]
fn resync_never_reopens_consumed_pcm_or_erases_read_time_losses() {
    let mut stream = ClockedInput::default();
    let mut output = [[0.; 2]; FRAMES];
    stream.push(100, &[[1.; 2]; 860], false).unwrap();
    assert_eq!(stream.read(0, &mut output), 380);
    stream.push(300, &[[-1.; 2]; 240], true).unwrap();
    assert_eq!(stream.read(0, &mut output), 0);
    assert_eq!(stream.read(480, &mut output), 60);
    assert_eq!(output[..60], [[-1.; 2]; 60]);
    assert_eq!(output[60..], [[0.; 2]; 420]);
    let gaps = stream.gaps();
    assert_eq!((gaps.holes, gaps.underrun, gaps.runs), (100, 420, 2));
    assert_eq!(gaps.first_buffer_end, Some(960));
}

#[test]
fn corrected_skip_uses_interpolated_end_and_ignores_stale_packets() {
    let mut stream = ClockedInput::default();
    let data = [[0.25; 2]; FRAMES];
    stream.push(100, &data, false).unwrap();
    // Within tolerance, resampling continues at 580 despite a late stamp.
    assert!(!stream.push(610, &data, false).unwrap().reset);
    assert!(stream.push(100, &data, false).is_none());
    assert_eq!(stream.first_skip(), None);
    assert!(stream.push(1480, &data, false).unwrap().reset);
    stream.push(5000, &data, false).unwrap();
    assert_eq!(stream.first_skip(), Some(1060..1480));
}

#[test]
fn drifting_constant_signals_do_not_introduce_silent_samples() {
    for rate in [999_800_u64, 1_000_200] {
        let mut stream = ClockedInput::default();
        let mut read = 0;
        for i in 0..1000 {
            let stamp = i * 480 * 1_000_000 / rate;
            stream.push(stamp, &[[0.5, -0.5]; FRAMES], false).unwrap();
            while read + 2400 <= stamp {
                let mut output = [[0.; 2]; FRAMES];
                assert_eq!(stream.read(read, &mut output), FRAMES);
                assert_eq!(output, [[0.5, -0.5]; FRAMES]);
                read += 480;
            }
        }
    }
}

#[test]
fn retain_complete_windows_across_resets_and_ignore_rejected_packets() {
    let mut clock = DeviceClock::default();
    assert_eq!(clock.rate_stats().mean_ppm(), None);
    for n in 0..100 {
        clock.observe(n * 480, 480, false).unwrap();
    }
    assert!(clock.observe(0, 480, false).is_none());
    let reading = clock.observe(48_060, 480, false).unwrap();
    assert_eq!(reading.rate_ppm, Some(-1000.0));
    let stats = clock.rate_stats();
    assert_eq!(stats.windows, 1);
    assert_eq!(stats.outside_limit, 1);
    assert!(stats.min_ppm.unwrap() < -1200.0);
    assert_eq!(stats.mean_ppm(), stats.min_ppm);
    assert!(clock.observe(0, 480, true).unwrap().reset);
    assert_eq!(
        clock.rate_stats(),
        RateStats {
            resets: ClockResets {
                marked: 1,
                ..Default::default()
            },
            interrupted_frames: 480,
            ..stats
        }
    );
    for n in 1..100 {
        clock.observe(n * 480, 480, false).unwrap();
    }
    clock.observe(47_940, 480, false).unwrap();
    let stats = clock.rate_stats();
    assert_eq!(stats.windows, 2);
    assert_eq!(stats.elapsed_ticks, 96_000);
    assert_eq!(stats.outside_limit, 2);
    assert!(stats.max_ppm.unwrap() > 1200.0);
    assert_eq!(stats.mean_ppm(), Some(0.0));
}

#[test]
fn count_only_completed_windows_when_packet_sizes_vary() {
    let mut clock = DeviceClock::default();
    for n in 0..=11 {
        clock.observe(n * 5_000, 5_000, false).unwrap();
    }
    let stats = clock.rate_stats();
    assert_eq!(stats.windows, 1);
    assert_eq!(stats.input_frames, 50_000);
    assert_eq!(stats.elapsed_ticks, 50_000);
    assert!(clock.observe(100_000, 5_000, false).unwrap().reset);
    assert_eq!(
        clock.rate_stats(),
        RateStats {
            resets: ClockResets {
                forward: 1,
                ..Default::default()
            },
            interrupted_frames: 10_000,
            pending_frames: 5_000,
            ..stats
        }
    );
}

#[test]
fn reset_at_output_phase_boundary_does_not_publish_a_spurious_window() {
    let mut stream = ClockedInput::default();
    let packet = [[0.0; 2]; FRAMES];
    for n in 0..99 {
        stream.push(n * 480, &packet, false).unwrap();
    }
    // Two 60-tick steps each pass the 96-tick packet tolerance. Together
    // they move beyond the interpolated output just as a window would close.
    assert!(!stream.push(99 * 480 + 60, &packet, false).unwrap().reset);
    assert!(stream.push(0, &packet, false).is_none());
    let first = 48_000 + 120;
    assert!(stream.push(first, &packet, false).unwrap().reset);
    assert_eq!(stream.rate_stats().windows, 0);
    assert_eq!(stream.rate_stats().interrupted_frames, 48_000);
    assert_eq!(
        stream.rate_stats().resets,
        ClockResets {
            phase: 1,
            ..Default::default()
        }
    );
    assert_eq!(stream.rate_stats().pending_frames, 480);
    for n in 1..=100 {
        stream.push(first + n * 480, &packet, false).unwrap();
    }
    assert_eq!(stream.rate_stats().windows, 1);
    assert_eq!(stream.rate_stats().mean_ppm(), Some(0.0));
}

#[test]
fn exact_rate_keeps_the_tail_for_the_first_fractional_step() {
    let mut input = ClockedInput::default();
    let base = (1_u64 << 56) + 17;
    let mut packet = [[0.25, -0.25]; 512];
    packet[511] = [1.0, -1.0];
    input.push(base, &packet, false).unwrap();
    // A timestamp 48 ticks later than expected stretches the first
    // transition by 1000 ppm. Its left value is the previous packet tail.
    let next = input.push(base + 560, &[[0.0; 2]; FRAMES], false).unwrap();
    assert!(!next.reset);
    let mut out = [[0.0; 2]; FRAMES];
    assert_eq!(input.read(base + 512, &mut out), FRAMES);
    let tail = 1.0 - (1.0 / 1.001_f64) as f32;
    assert_eq!(out[0], [tail, -tail]);
    assert!(out[1..].iter().all(|&sample| sample == [0.0; 2]));
}

#[test]
fn aligned_late_packet_advances_even_when_the_mixer_consumed_its_prefix() {
    let mut input = ClockedInput::default();
    let mut out = [[0.0; 2]; FRAMES];
    assert_eq!(input.read(0, &mut out), 0);
    input.push(0, &[[0.25; 2]; 512], false).unwrap();
    input.push(512, &[[0.5; 2]; 512], false).unwrap();
    assert_eq!(input.read(480, &mut out), FRAMES);
    assert!(out[..32].iter().all(|&sample| sample == [0.25; 2]));
    assert!(out[32..].iter().all(|&sample| sample == [0.5; 2]));
    assert_eq!(input.first_skip(), None);
    assert_eq!(input.gaps().underrun, 480);
    assert_eq!(input.late_frames().within_10ms, 480);
}

#[test]
fn account_for_each_accepted_frame_across_overshoot_and_repeated_resets() {
    let mut clock = DeviceClock::default();
    for n in 0..5 {
        clock.observe(n * 9_599, 9_599, false).unwrap();
    }
    clock.observe(47_995, 9_600, false).unwrap();
    let before = clock.rate_stats();
    assert_eq!(before.pending_frames, 57_595);
    assert!(clock.observe(47_995, 5, false).is_none());
    assert!(clock.observe(u64::MAX, 1, true).is_none());
    assert_eq!(clock.rate_stats(), before);

    clock.observe(0, 240, true).unwrap();
    clock.observe(0, 100, true).unwrap();
    let stats = clock.rate_stats();
    assert_eq!(stats.interrupted_frames, 57_835);
    assert_eq!(stats.pending_frames, 100);
    assert_eq!(stats.accepted_frames(), 57_935);
    assert_eq!(stats.mean_ppm(), None);
}

#[test]
fn count_each_established_clock_restart_once_at_packet_boundaries() {
    let mut input = ClockedInput::default();
    let packet = [[0.1; 2]; FRAMES];
    assert!(input.push(0, &packet, true).unwrap().reset);
    assert!(!input.push(576, &packet, false).unwrap().reset); // +96
    assert!(!input.push(960, &packet, false).unwrap().reset); // -96
    assert!(input.push(1537, &packet, false).unwrap().reset); // +97, also out of phase
    assert!(input.push(1920, &packet, false).unwrap().reset); // -97
    assert!(input.push(0, &packet, true).unwrap().reset);
    let before = input.rate_stats();
    assert_eq!(
        before.resets,
        ClockResets {
            marked: 1,
            forward: 1,
            overlap: 1,
            phase: 0
        }
    );
    assert_eq!(before.resets.total(), 3);
    assert_eq!(before.interrupted_frames, 5 * 480);
    assert!(input.push(0, &packet, false).is_none());
    assert!(input.push(480, &[], true).is_none());
    assert!(input.push(u64::MAX, &packet, true).is_none());
    assert_eq!(input.rate_stats(), before);
}
