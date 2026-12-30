//! Exercise the shared downmixer independently of the host's channel mixer.
use super::AacInput;
use crate::adts;
use std::f64::consts::TAU;
use std::io::{self, Write};
use studio_core::audio::{FRAMES, MixBlock, Source, limit};
use studio_media::frame::{AudioBlock, Layout, Timestamp};
use studio_media::{SAMPLE_RATE, Stereo};
use studio_platform::linux_codecs::{AAC_DELAY, AAC_FRAMES, AacEncoder};

// The 100 Hz LFE marker should never reach either decoded speaker.
const TONES_51: &[u32] = &[660, 880, 1120, 100, 1820, 2060];
const TONES_71: &[u32] = &[660, 880, 1120, 100, 1360, 1580, 1820, 2060];

fn add_system(
    source: &mut Source,
    mix: &mut MixBlock,
    index: u32,
    rate: u32,
    layout: Layout,
) -> bool {
    let tones = markers(layout);
    assert_eq!(tones.len(), layout.channels());
    let len = rate / 100;
    let start = index * len;
    let samples: Vec<_> = (start..start + len)
        .flat_map(|i| {
            tones
                .iter()
                .map(move |&hz| (TAU * f64::from(hz) * f64::from(i) / f64::from(rate)).sin() as f32)
        })
        .collect();
    add_block(source, mix, start, rate, layout, &samples, 0.4)
}

fn add_block(
    source: &mut Source,
    mix: &mut MixBlock,
    start: u32,
    rate: u32,
    layout: Layout,
    samples: &[f32],
    gain: f32,
) -> bool {
    let hz = rate.try_into().unwrap();
    let at = Timestamp {
        ticks: start.into(),
        ticks_per_second: hz,
    };
    let input = AudioBlock::new(start.into(), at, hz, layout, samples).unwrap();
    source.add(Some(input), gain, mix).unwrap().discontinuity
}

fn markers(layout: Layout) -> &'static [u32] {
    match layout {
        Layout::Mono => &[660],
        Layout::Stereo => &[660, 880],
        Layout::Surround51 => TONES_51,
        Layout::Surround71 => TONES_71,
    }
}

const FORMATS: &[(u32, Layout)] = &[
    (48_000, Layout::Stereo),
    (44_100, Layout::Mono),
    (48_000, Layout::Mono),
    (48_000, Layout::Surround71),
    (44_100, Layout::Surround71),
    (44_100, Layout::Surround51),
    (48_000, Layout::Stereo),
];

fn tone_phase(frame: u32) -> f64 {
    TAU * 440.0 * f64::from(frame) / f64::from(SAMPLE_RATE)
}

// Sweep from 2.5 to 6 kHz over seven seconds, above all system markers.
// The absolute microphone clock must not restart with the playback source.
fn sweep_phase(frame: u32) -> f64 {
    let t = f64::from(frame) / f64::from(SAMPLE_RATE);
    TAU * (2500.0 * t + 250.0 * t * t)
}

// One second per entry. Keep both sources, the pending PCM suffix and the
// encoder live across changes that fall inside an AAC access unit.
fn encode(formats: &[(u32, Layout)], mic_phase: fn(u32) -> f64) -> io::Result<Vec<Stereo>> {
    let mut file = tempfile::NamedTempFile::new()?;
    let mut codec = AacEncoder::open()?;
    let mut pcm = AacInput::default();
    let mut send = |block: &[Stereo; AAC_FRAMES]| {
        let bytes = codec.encode(block)?;
        file.write_all(&adts::header(bytes.len())?)?;
        file.write_all(&bytes)
    };
    let mut system = Source::default();
    let mut mic = Source::default();
    let mut previous = None;
    for (second, &(rate, layout)) in formats.iter().enumerate() {
        for block in 0..100 {
            let index = second as u32 * 100 + block;
            let mut mix = [[0.0; 2]; FRAMES];
            let changed = add_system(&mut system, &mut mix, index, rate, layout);
            assert_eq!(changed, previous != Some((rate, layout)));
            previous = Some((rate, layout));
            let start = index * FRAMES as u32;
            let samples: [f32; FRAMES] =
                std::array::from_fn(|i| mic_phase(start + i as u32).sin() as f32);
            let mic_changed = add_block(
                &mut mic,
                &mut mix,
                start,
                SAMPLE_RATE,
                Layout::Mono,
                &samples,
                0.2,
            );
            assert_eq!(mic_changed, index == 0);
            limit(&mut mix);
            pcm.push(&mix, &mut send)?;
        }
    }
    pcm.push(&[[0.; 2]; AAC_DELAY], &mut send)?;
    pcm.finish(send)?;
    codec.finish()?;

    super::decode_fixture(file.path(), formats.len() * SAMPLE_RATE as usize)
}

fn components(window: &[Stereo], side: usize, frequency: u32) -> (f64, f64) {
    let step = TAU * f64::from(frequency) / f64::from(SAMPLE_RATE);
    project(window, side, |i| i as f64 * step)
}

fn project(window: &[Stereo], side: usize, phase: impl Fn(usize) -> f64) -> (f64, f64) {
    let (mut x, mut y) = (0., 0.);
    for (index, pair) in window.iter().enumerate() {
        let (sin, cos) = phase(index).sin_cos();
        x += f64::from(pair[side]) * sin;
        y += f64::from(pair[side]) * cos;
    }
    let scale = 2. / window.len() as f64;
    (x * scale, y * scale)
}

// Independent reference for the normalized speaker coefficients.
fn weight(layout: Layout, hz: u32, side: usize) -> f64 {
    let Some(speaker) = markers(layout).iter().position(|&tone| tone == hz) else {
        return 0.;
    };
    let (front, centre, surround) = match layout {
        Layout::Mono => return 1.,
        Layout::Stereo => (1., 0., 0.),
        Layout::Surround51 => (0.414214, 0.292893, 0.292893),
        Layout::Surround71 => (0.369398, 0.261204, 0.184699),
    };
    match speaker {
        2 => centre,
        3 => 0.,
        i if i % 2 != side => 0.,
        0 | 1 => front,
        _ => surround,
    }
}

fn check_window(window: &[Stereo], layout: Layout, tones: &[u32]) -> f64 {
    let mut max_error = 0.0_f64;
    for side in 0..2 {
        let mut check = |hz, target: f64| {
            let (sin, cos) = components(window, side, hz);
            let error = (sin.hypot(cos) - target).abs();
            assert!(
                error < 0.01,
                "{layout:?} side {side}, {hz} Hz error {error}"
            );
            max_error = max_error.max(error);
        };
        check(440, 0.2);
        for &hz in tones {
            check(hz, 0.4 * weight(layout, hz, side));
        }
    }
    max_error
}

// A 440 Hz sine starts at phase zero in every 100 ms window. An amplitude
// check alone would miss a phase change in this independent 48 kHz source.
fn mic_error(window: &[Stereo], side: usize) -> f64 {
    let (sin, cos) = components(window, side, 440);
    (sin - 0.2).hypot(cos)
}

#[test]
fn mic_reference_detects_a_one_sample_shift_at_equal_amplitude() {
    let pcm: Vec<_> = (0..4801)
        .map(|i| [0.2 * (TAU * 440.0 * f64::from(i) / 48000.0).sin() as f32; 2])
        .collect();
    assert!(mic_error(&pcm[..4800], 0) < 1e-6);
    let (sin, cos) = components(&pcm[1..], 0, 440);
    assert!((sin.hypot(cos) - 0.2).abs() < 1e-6);
    assert!(mic_error(&pcm[1..], 0) > 0.01);
}

#[test]
#[ignore = "requires GStreamer VisualOn AAC and FFmpeg"]
fn decoded_stereo_preserves_speaker_weights_and_mono_mic() -> io::Result<()> {
    for layout in [Layout::Surround51, Layout::Surround71] {
        for rate in [44_100, SAMPLE_RATE] {
            let pcm = encode(&[(rate, layout)], tone_phase)?;
            let active = &pcm[AAC_DELAY..AAC_DELAY + SAMPLE_RATE as usize];
            let (windows, _) = active.as_chunks::<4800>();
            let mut max_error = 0.0_f64;
            for window in &windows[1..9] {
                max_error = max_error.max(check_window(window, layout, markers(layout)));
            }
            println!("{layout:?} {rate} Hz, maximum amplitude error {max_error:.6}");
        }
    }
    Ok(())
}

#[test]
#[ignore = "requires GStreamer VisualOn AAC and FFmpeg"]
fn switch_layout_and_rate_without_restarting_aac_or_microphone() -> io::Result<()> {
    let pcm = encode(FORMATS, tone_phase)?;
    let mut max_error = 0.0_f64;
    let mut max_mic_error = 0.0_f64;
    for (second, &(_, layout)) in FORMATS.iter().enumerate() {
        let start = AAC_DELAY + second * SAMPLE_RATE as usize;
        let (windows, _) = pcm[start..start + SAMPLE_RATE as usize].as_chunks::<4800>();
        // Include the old speakers which should disappear. Do not skip
        // any window at a format change or flush between intervals.
        for (i, window) in windows.iter().enumerate() {
            max_error = max_error.max(check_window(window, layout, TONES_71));
            for side in 0..2 {
                let error = mic_error(window, side);
                assert!(
                    error < 0.01,
                    "microphone error {error} at second {second}, window {i}, side {side}"
                );
                max_mic_error = max_mic_error.max(error);
            }
        }
    }
    println!(
        "{} format intervals, maximum amplitude error {max_error:.6}, microphone vector error {max_mic_error:.6}",
        FORMATS.len()
    );
    Ok(())
}

// Project a full window onto the expected sweep, with no lag search or
// phase correction that could hide inserted or dropped samples.
fn sweep_error(window: &[Stereo], side: usize, start: u32) -> f64 {
    let (sin, cos) = project(window, side, |i| sweep_phase(start + i as u32));
    (sin - 0.2).hypot(cos)
}

#[test]
fn sweep_distinguishes_dropped_and_repeated_microphone_samples() {
    let start = SAMPLE_RATE * 3;
    let window = |phase: fn(u32) -> f64, at: u32| -> Vec<Stereo> {
        (at..at + 4800)
            .map(|i| [0.2 * phase(i).sin() as f32; 2])
            .collect()
    };
    // 25 ms is eleven cycles of the original reference.
    assert!(mic_error(&window(tone_phase, start + 1200), 0) < 1e-6);
    assert!(sweep_error(&window(sweep_phase, start), 0, start) < 0.01);
    for offset in [1, FRAMES as u32, 1200, 4800, SAMPLE_RATE] {
        for at in [start - offset, start + offset] {
            let error = sweep_error(&window(sweep_phase, at), 0, start);
            assert!(
                error > 0.01,
                "undetected microphone shift at {at}, error {error}"
            );
        }
    }
}

#[test]
#[ignore = "requires GStreamer VisualOn AAC and FFmpeg"]
fn switched_aac_keeps_absolute_microphone_sweep_time() -> io::Result<()> {
    let pcm = encode(FORMATS, sweep_phase)?;
    let active = &pcm[AAC_DELAY..AAC_DELAY + FORMATS.len() * SAMPLE_RATE as usize];
    let mut max_error = 0.0_f64;
    let (windows, tail) = active.as_chunks::<4800>();
    assert!(tail.is_empty(), "incomplete microphone sweep window");
    for (i, window) in windows.iter().enumerate() {
        for side in 0..2 {
            let error = sweep_error(window, side, (i * 4800) as u32);
            assert!(
                error < 0.01,
                "sweep error {error} at window {i}, side {side}"
            );
            max_error = max_error.max(error);
        }
    }
    println!(
        "{} sweep windows, maximum microphone sweep error {max_error:.6}",
        windows.len()
    );
    Ok(())
}
