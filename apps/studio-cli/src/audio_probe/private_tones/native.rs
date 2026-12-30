//! Opt-in synthetic graph only. Accumulate spectral bins on the native
//! timestamp grid, then freeze each bin at its corresponding mixer read.
//! No PCM, device identities or absolute clock values enter the report.
use super::{Bin, FRAMES, Stereo, WINDOWS};
use std::io;

#[derive(Clone, Copy, Default)]
struct Channel {
    full: Bin,
    halves: [Bin; 2],
    peak: f32,
}

impl Channel {
    fn code(self, coefficient: f64) -> u8 {
        if self.peak == 0.0 {
            b'Z'
        } else if !self.full.weak(coefficient) {
            b'P'
        } else if self.halves.iter().all(|half| !half.weak(coefficient)) {
            b'H'
        } else {
            b'W'
        }
    }
}

#[derive(Clone, Default)]
struct Window {
    channels: [Channel; 2],
    next: usize,
    invalid: bool,
}

pub(super) struct Native {
    origin: Option<u64>,
    windows: [Vec<Window>; 2],
    // Two speakers per route, in the same order as the pre-gain mask.
    frozen: Vec<[u8; 4]>,
}

impl Native {
    pub(super) fn new() -> Self {
        Self {
            origin: None,
            windows: std::array::from_fn(|_| vec![Window::default(); WINDOWS]),
            frozen: Vec::with_capacity(WINDOWS),
        }
    }

    pub(super) fn packet(
        &mut self,
        route: usize,
        first: u64,
        samples: &[Stereo],
        accepted: bool,
        hann: &[f64; FRAMES],
        coefficient: f64,
    ) {
        // Before the first mix the window boundaries are unknown. Never
        // substitute the first arriving packet for the common mix origin.
        let Some(origin) = self.origin else { return };
        let skip = origin.saturating_sub(first).min(samples.len() as u64) as usize;
        let positions = first.saturating_sub(origin)..(WINDOWS * FRAMES) as u64;
        for (at, pair) in positions.zip(&samples[skip..]) {
            let index = at as usize / FRAMES;
            let offset = at as usize % FRAMES;
            let window = &mut self.windows[route][index];
            if !accepted || offset != window.next || !pair.iter().all(|v| v.is_finite()) {
                window.invalid = true;
                continue;
            }
            window.next += 1;
            for (channel, &value) in window.channels.iter_mut().zip(pair) {
                channel.peak = channel.peak.max(value.abs());
                channel
                    .full
                    .add(f64::from(value) * hann[offset], coefficient);
                // The 5 ms Hann uses every other coefficient. Double the
                // input to reuse the full-window amplitude normalization.
                channel.halves[offset / (FRAMES / 2)].add(
                    2.0 * f64::from(value) * hann[2 * offset % FRAMES],
                    coefficient,
                );
            }
        }
    }

    pub(super) fn freeze(&mut self, first: u64, coefficients: [f64; 2]) {
        let index = self.frozen.len();
        if index == WINDOWS {
            return;
        }
        let origin = *self.origin.get_or_insert(first);
        let mut codes = [b'U'; 4];
        if first.checked_sub(origin) == Some((index * FRAMES) as u64) {
            for (route, coefficient) in coefficients.into_iter().enumerate() {
                let w = &self.windows[route][index];
                if w.invalid {
                    codes[2 * route..2 * route + 2].fill(b'X');
                } else if w.next == FRAMES {
                    for (ch, channel) in w.channels.iter().enumerate() {
                        codes[2 * route + ch] = channel.code(coefficient);
                    }
                }
            }
        }
        self.frozen.push(codes);
    }

    pub(super) fn write(&self, mut out: impl io::Write, count: usize) -> io::Result<()> {
        if let Some(rows) = self.frozen.get(..count) {
            let codes: String = rows.iter().flatten().copied().map(char::from).collect();
            writeln!(
                out,
                "Private native tones: {count} windows, system and microphone LR {codes}"
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio_probe::private_tones::Trace;

    #[test]
    fn packets_split_across_windows_keep_native_strength_and_phase_reversal() {
        let t = Trace::new();
        let mut n = Native::new();
        n.freeze(1000, t.coefficients);
        let pcm: Vec<_> = (0..2 * FRAMES)
            .map(|i| {
                let value =
                    (0.2 * (std::f64::consts::TAU * 660.0 * i as f64 / 48000.0).sin()) as f32;
                if i < FRAMES {
                    [value, if i < FRAMES / 2 { value } else { -value }]
                } else {
                    [0.0, value * 0.01]
                }
            })
            .collect();
        for (i, block) in pcm.chunks(128).enumerate() {
            n.packet(
                0,
                1480 + (128 * i) as u64,
                block,
                true,
                &t.hann,
                t.coefficients[0],
            );
        }
        n.freeze(1480, t.coefficients);
        n.freeze(1960, t.coefficients);
        assert_eq!(n.frozen, [*b"UUUU", *b"PHUU", *b"ZWUU"]);
        let mut output = Vec::new();
        n.write(&mut output, 2).unwrap();
        assert_eq!(
            output,
            b"Private native tones: 2 windows, system and microphone LR UUUUPHUU\n"
        );
    }

    #[test]
    fn clip_native_packets_to_both_edges_without_wrapping() {
        let t = Trace::new();
        let mut n = Native::new();
        n.freeze(20, t.coefficients);
        let end = 20 + (WINDOWS * FRAMES) as u64;
        let mut feed = |first, samples: &[Stereo]| {
            n.packet(0, first, samples, true, &t.hann, t.coefficients[0])
        };
        feed(18, &[[0.0; 2]; 4]);
        // A valid final window must start at offset zero.
        feed(end - FRAMES as u64, &[[0.0; 2]; FRAMES - 1]);
        feed(end - 1, &[[0.0; 2]; 4]);
        feed(u64::MAX, &[[0.0; 2]; 4]);
        assert_eq!(n.windows[0][0].next, 2);
        assert_eq!(n.windows[0][WINDOWS - 1].next, FRAMES);
        assert!(!n.windows[0][WINDOWS - 1].invalid);
        assert_eq!(n.frozen, [*b"UUUU"]);
    }

    #[test]
    fn missing_duplicate_rejected_and_late_payloads_never_manufacture_silence() {
        let t = Trace::new();
        let mut n = Native::new();
        let zero = [[0.0; 2]; FRAMES];
        n.packet(0, 0, &zero, true, &t.hann, t.coefficients[0]);
        n.freeze(0, t.coefficients);
        for (i, (len, accepted)) in [(479, true), (480, true), (480, false)]
            .into_iter()
            .enumerate()
        {
            let start = ((i + 1) * FRAMES) as u64;
            n.packet(1, start, &zero[..len], accepted, &t.hann, t.coefficients[1]);
            if i == 1 {
                n.packet(1, start, &zero[..1], true, &t.hann, t.coefficients[1]);
            }
            n.freeze(start, t.coefficients);
            n.packet(1, start + 479, &zero[..1], true, &t.hann, t.coefficients[1]);
        }
        assert_eq!(n.frozen, [*b"UUUU", *b"UUUU", *b"UUXX", *b"UUXX"]);
    }
}
