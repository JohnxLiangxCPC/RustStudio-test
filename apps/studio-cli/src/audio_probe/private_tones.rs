//! Compare the private fixture's tones before source gain and after limiting.
//! Retain tone masks, input activity and optional missing ranges for at most one minute.
use std::{f64::consts::TAU, io};
use studio_core::audio::{FRAMES, MixBlock};
use studio_media::{SAMPLE_RATE, Stereo};

mod native;
mod returns;
mod runs;

const WINDOWS: usize = 60 * SAMPLE_RATE as usize / FRAMES;
const HZ: [f64; 2] = [660.0, 440.0];

#[derive(Clone, Copy, Default)]
struct Bin {
    a: f64,
    b: f64,
}

impl Bin {
    fn add(&mut self, sample: f64, coefficient: f64) {
        (self.a, self.b) = (sample + coefficient * self.a - self.b, self.a);
    }

    fn level(self, coefficient: f64) -> f64 {
        let power = self.a * self.a + self.b * self.b - coefficient * self.a * self.b;
        2.0 * power.max(0.0).sqrt() / FRAMES as f64
    }

    fn weak(self, coefficient: f64) -> bool {
        self.level(coefficient) < 0.02
    }
}

// Coverage has priority: a partially filled block cannot certify silence.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Activity {
    Signal,
    Silent,
    Muted,
    Gap,
}

impl Activity {
    pub(super) fn classify(received: usize, gain: f32, silent: bool) -> Self {
        if received != FRAMES {
            Self::Gap
        } else if gain == 0.0 {
            Self::Muted
        } else if silent {
            Self::Silent
        } else {
            Self::Signal
        }
    }

    fn code(self) -> char {
        match self {
            Self::Signal => 'S',
            Self::Silent => 'Z',
            Self::Muted => 'M',
            Self::Gap => 'G',
        }
    }
}

pub(super) struct Trace {
    native: Option<native::Native>,
    returns: Option<returns::Returns>,
    missing: Option<[runs::Runs; 2]>,
    hann: [f64; FRAMES],
    coefficients: [f64; 2],
    system: (u8, Activity),
    activity: Vec<[Activity; 2]>,
    inputs: Vec<u8>,
    limited: Vec<u8>,
    pending: [[Bin; 2]; 2],
    offset: usize,
}

impl Trace {
    pub fn private_graph() -> Option<Box<Self>> {
        let enabled = std::env::var_os("RUSTSTUDIO_PRIVATE_TONES").as_deref() == Some("1".as_ref())
            && std::env::var_os("PIPEWIRE_REMOTE").as_deref()
                == Some("ruststudio-audio-test".as_ref());
        enabled.then(|| {
            let mut trace = Box::new(Self::new());
            if std::env::var_os("RUSTSTUDIO_PRIVATE_RETURN_TONES").as_deref() == Some("1".as_ref()) {
                trace.returns = Some(returns::Returns::new());
            }
            if std::env::var_os("RUSTSTUDIO_PRIVATE_MIX_RUNS").as_deref() == Some("1".as_ref()) {
                trace.missing = Some(std::array::from_fn(|_| runs::Runs::new()));
            }
            if std::env::var_os("RUSTSTUDIO_PRIVATE_NATIVE_TONES").as_deref() == Some("1".as_ref()) {
                trace.native = Some(native::Native::new());
            }
            trace
        })
    }

    pub(super) fn new() -> Self {
        Self {
            native: None,
            returns: None,
            missing: None,
            hann: std::array::from_fn(|i| 1.0 - (TAU * i as f64 / FRAMES as f64).cos()),
            coefficients: HZ.map(|hz| 2.0 * (TAU * hz / f64::from(SAMPLE_RATE)).cos()),
            system: (0, Activity::Gap),
            activity: Vec::with_capacity(WINDOWS),
            inputs: Vec::with_capacity(WINDOWS),
            limited: Vec::with_capacity(WINDOWS),
            pending: Default::default(),
            offset: 0,
        }
    }

    pub(super) fn packet(&mut self, route: usize, first: u64, samples: &[Stereo], accepted: bool) {
        if let Some(native) = &mut self.native {
            native.packet(route, first, samples, accepted, &self.hann, self.coefficients[route]);
        }
    }

    pub(super) fn freeze_native(&mut self, first: u64) {
        if let Some(native) = &mut self.native {
            native.freeze(first, self.coefficients);
        }
    }

    // Match recording_content.py. Bits 0 and 1 are the system L/R channels,
    // bits 2 and 3 are the microphone. A set bit denotes a weak tone.
    fn mask(&self, route: usize, bins: [Bin; 2]) -> u8 {
        let [left, right] = bins.map(|bin| u8::from(bin.weak(self.coefficients[route])));
        (left | right << 1) << (2 * route)
    }

    pub fn coverage(&mut self, route: usize, coverage: &studio_core::audio::BlockCoverage) {
        if self.inputs.len() < WINDOWS
            && let Some(runs) = &mut self.missing
        {
            // Both reads precede committing the microphone mask for this block.
            let base = self.inputs.len() * FRAMES;
            for gap in coverage.missing_ranges() {
                runs[route].push((base + gap.start) as u32..(base + gap.end) as u32);
            }
        }
    }

    pub fn input(&mut self, route: usize, block: &MixBlock, state: Activity) {
        if let Some(samples) = &mut self.returns {
            samples.push(route, block);
        }
        if self.inputs.len() == WINDOWS {
            return;
        }
        let mut bins = [Bin::default(); 2];
        for (pair, &weight) in block.iter().zip(&self.hann) {
            for (bin, &value) in bins.iter_mut().zip(pair) {
                bin.add(f64::from(value) * weight, self.coefficients[route]);
            }
        }
        let mask = self.mask(route, bins);
        if route == 0 {
            self.system = (mask, state);
        } else {
            self.inputs.push(self.system.0 | mask);
            self.activity.push([self.system.1, state]);
        }
    }

    // 800/1600-frame video intervals can end inside a 480-frame window.
    pub fn limited(&mut self, samples: &[Stereo]) {
        if let Some(trace) = &mut self.returns {
            trace.push(2, samples);
        }
        for pair in samples {
            if self.limited.len() == WINDOWS {
                return;
            }
            for (channel, &value) in pair.iter().enumerate() {
                let sample = f64::from(value) * self.hann[self.offset];
                for (bins, &coefficient) in self.pending.iter_mut().zip(&self.coefficients) {
                    bins[channel].add(sample, coefficient);
                }
            }
            self.offset += 1;
            if self.offset == FRAMES {
                let [system, mic] = std::mem::take(&mut self.pending);
                self.limited.push(self.mask(0, system) | self.mask(1, mic));
                self.offset = 0;
            }
        }
    }

    pub fn write_return(&self, out: impl io::Write, first: u64, submitted: u64) -> io::Result<()> {
        if let Some(samples) = &self.returns {
            samples.write(out, first, submitted, &self.hann, self.coefficients)?;
        }
        Ok(())
    }

    pub fn write(&self, mut out: impl io::Write, submitted: u64) -> io::Result<()> {
        // Exclude an attempted submission, partial windows and mixer lookahead.
        let count = (submitted / FRAMES as u64).min(WINDOWS as u64) as usize;
        if count == 0
            || count > self.limited.len()
            || count > self.inputs.len()
            || count > self.activity.len()
        {
            return Ok(());
        }
        if let Some(native) = &self.native {
            native.write(&mut out, count)?;
        }
        if let Some(runs) = &self.missing {
            for (source, name) in runs.iter().zip(["system", "microphone"]) {
                source.write(&mut out, name, (count * FRAMES) as u32)?;
            }
        }
        let mut masks = String::with_capacity(2 * count);
        for i in 0..count {
            for mask in [self.inputs[i], self.limited[i]] {
                masks.push(char::from_digit(u32::from(mask), 16).unwrap());
            }
        }
        writeln!(
            out,
            "Private tones: {count} windows, input and limited {masks}"
        )?;
        let codes: String = self.activity[..count]
            .iter()
            .flatten()
            .map(|a| a.code())
            .collect();
        writeln!(
            out,
            "Private activity: {count} windows, system and microphone {codes}"
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pair(i: usize) -> Stereo {
        HZ.map(|hz| (0.2 * (TAU * i as f64 * hz / 48000.0).sin()) as f32)
    }

    #[test]
    fn speaker_masks_survive_interval_edges_and_exclude_unsubmitted_audio() {
        for step in [800, 1600] {
            let mut trace = Trace::new();
            let mut output = Vec::new();
            for block in 0..12 {
                let pcm = std::array::from_fn(|i| pair(block * FRAMES + i));
                trace.input(0, &pcm, Activity::Signal);
                trace.input(1, &pcm, Activity::Signal);
                // Swap speakers after mixing. The expected weak masks
                // are system R + mic L (6), then system L + mic R (9).
                output.extend(pcm.map(|[l, r]| [r, l]));
            }
            for samples in output.chunks(step) {
                trace.limited(samples);
            }
            let mut text = Vec::new();
            trace.write(&mut text, 4800 + 479).unwrap();
            assert_eq!(
                String::from_utf8(text).unwrap(),
                format!(
                    "Private tones: 10 windows, input and limited {}\nPrivate activity: 10 windows, system and microphone {}\n",
                    "69".repeat(10),
                    "SS".repeat(10)
                )
            );
        }
    }
}
