//! Use confirmed, mixed host samples as the output clock. A static macOS
//! source can remain idle while its stream continues to send heartbeats.
use crate::host_mix::{HostMix, Input, MixReport};
use std::{collections::VecDeque, io, time::Instant};
use studio_core::audio::MixBlock;
use studio_media::{SAMPLE_RATE, Stereo};

pub const STEP: usize = (SAMPLE_RATE / 30) as usize;
const HISTORY: usize = (SAMPLE_RATE / 10) as usize;
const PICTURES: usize = 7; // One current picture and at most six future ones.

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub struct Interval<'a> {
    pub index: u32,
    pub host: u64,
    pub nv12: &'a [u8],
    pub pcm: &'a [Stereo; STEP],
}

#[derive(Debug, Default)]
pub struct PlayoutReport {
    pub frames: u32,
    pub repeats: u32,
    pub unused: u64,
    pub max_age: u64,
    pub preroll: u64,
    pub tail: u64,
}

struct Timeline<F> {
    emit: F,
    control: Option<crate::Control>,
    preview_slot: Option<u32>,
    #[cfg(test)]
    preview_elapsed: Option<std::time::Duration>,
    record_from: u64,
    bytes: usize,
    limit: u32,
    pictures: VecDeque<(u64, Vec<u8>, Instant)>,
    received: u64,
    usage: crate::control::PictureTracker,
    samples: VecDeque<Stereo>,
    first: Option<u64>,
    end: u64,
    report: PlayoutReport,
    failed: bool,
}

impl<F: FnMut(Interval<'_>) -> io::Result<()>> Timeline<F> {
    fn new(bytes: usize, limit: u32, emit: F) -> Self {
        Self {
            emit,
            control: None,
            preview_slot: None,
            #[cfg(test)]
            preview_elapsed: None,
            record_from: 0,
            bytes,
            limit,
            pictures: VecDeque::with_capacity(PICTURES),
            received: 0,
            usage: Default::default(),
            samples: VecDeque::with_capacity(HISTORY),
            first: None,
            end: 0,
            report: PlayoutReport::default(),
            failed: false,
        }
    }

    // One native batch can contain several complete intervals. Recheck
    // here as well as in the driver so the final drain cannot overshoot.
    fn complete(&self) -> bool {
        self.report.frames == self.limit
            || self
                .control
                .as_ref()
                .is_some_and(|c| c.stopping(self.report.frames))
    }

    #[cfg(test)]
    fn video(&mut self, host: u64, nv12: &[u8]) -> io::Result<()> {
        self.video_at(host, Instant::now(), nv12)
    }

    fn video_at(&mut self, host: u64, received: Instant, nv12: &[u8]) -> io::Result<()> {
        if self.failed
            || nv12.len() != self.bytes
            || self.pictures.back().is_some_and(|(t, ..)| host <= *t)
        {
            return Err(invalid("Invalid or nonadvancing host video frame."));
        }
        self.received += 1;
        if self.complete() {
            return Ok(());
        }
        // Recycle a picture already superseded at the next audio boundary.
        // Before audio starts, retain the most recent bounded history.
        let next = self.end - self.samples.len() as u64;
        let recycle = self.pictures.get(1).is_some_and(|(t, ..)| *t <= next)
            || (self.pictures.len() == PICTURES
                && self.report.frames == 0
                && self.preview_slot.unwrap_or(0) == 0);
        let mut pixels = if recycle {
            self.pictures.pop_front().unwrap().1
        } else if self.pictures.len() == PICTURES {
            return Err(invalid("Video exceeds the host playout queue."));
        } else {
            vec![0; self.bytes]
        };
        pixels.copy_from_slice(nv12);
        self.pictures.push_back((host, pixels, received));
        self.drain()
    }

    fn audio(&mut self, host: u64, block: &MixBlock) -> io::Result<()> {
        if self.failed || (self.first.is_some() && self.end != host) {
            return Err(invalid("Discontinuous host mix."));
        }
        self.end = host
            .checked_add(block.len() as u64)
            .ok_or_else(|| invalid("Host mix overflow."))?;
        self.first.get_or_insert(host);
        if self.complete() {
            return Ok(());
        }
        // Only the first image can be absent. Trim old preroll before
        // appending a complete block so this ring never needs to grow.
        let drop = (self.samples.len() + block.len()).saturating_sub(HISTORY);
        self.samples.drain(..drop);
        self.samples.extend(block);
        self.drain()
    }

    fn drain(&mut self) -> io::Result<()> {
        let (Some(first), Some(&(earliest, ..))) = (self.first, self.pictures.front()) else {
            return Ok(());
        };
        let mut host = self.end - self.samples.len() as u64;
        if host < earliest {
            let trim = (earliest - host).min(self.samples.len() as u64);
            self.samples.drain(..trim as usize);
            host += trim;
        }
        while self.samples.len() >= STEP && !self.complete() {
            while self.pictures.get(1).is_some_and(|(t, ..)| *t <= host) {
                self.pictures.pop_front();
            }
            let (time, image, received) = self.pictures.front().unwrap();
            if *time > host {
                return Err(invalid("No eligible screen frame."));
            }
            let composed = self.control.as_ref().and_then(|c| c.overlay().map(|o| (c.mode(), o)))
                .map(|(mode, overlay)| overlay.compose(mode, studio_platform::Yuv420Layout::Nv12, image))
                .transpose()?;
            let image = composed.as_ref().unwrap_or(image);
            if let Some(slot) = &mut self.preview_slot {
                self.samples.drain(..STEP);
                if self.samples.len() < STEP {
                    self.control.as_ref().unwrap().show(
                        *slot,
                        (studio_platform::Yuv420Layout::Nv12, image),
                        *received,
                        || std::time::Duration::ZERO,
                    );
                }
                *slot = slot.wrapping_add(1);
                host += STEP as u64;
                continue;
            }
            let started = std::time::Instant::now();
            let mut pcm = [[0.0; 2]; STEP];
            for (dst, src) in pcm.iter_mut().zip(self.samples.drain(..STEP)) {
                *dst = src;
            }
            let clipping = studio_core::audio::limit_interval(&mut pcm);
            self.failed = true;
            (self.emit)(Interval {
                index: self.report.frames,
                host,
                nv12: image,
                pcm: &pcm,
            })?;
            self.failed = false;
            if self.report.frames == 0 {
                self.report.preroll = host - first;
                if let Some(control) = &self.control {
                    control.set_mix_preroll(self.report.preroll);
                }
            }
            if self.usage.observe(*time) {
                self.report.repeats += 1;
            }
            self.report.max_age = self.report.max_age.max(host - *time);
            self.report.frames += 1;
            if let Some(control) = &self.control {
                control.accept_audio(self.report.frames - 1, clipping);
                control.submitted(self.report.frames);
                if self.samples.len() < STEP {
                    control.show(
                        self.report.frames - 1,
                        (studio_platform::Yuv420Layout::Nv12, image),
                        *received,
                        || {
                            #[cfg(test)]
                            if let Some(elapsed) = self.preview_elapsed {
                                return elapsed;
                            }
                            started.elapsed()
                        },
                    );
                }
            }
            host += STEP as u64;
        }
        Ok(())
    }

    fn finish(mut self) -> io::Result<PlayoutReport> {
        if self.failed || self.report.frames == 0 {
            return Err(invalid(
                "No complete synchronized output or failed consumer.",
            ));
        }
        let r = &mut self.report;
        r.unused = self.received - u64::from(r.frames - r.repeats);
        r.tail = self.end - self.first.unwrap() - r.preroll - u64::from(r.frames) * STEP as u64;
        Ok(self.report)
    }
}

impl std::fmt::Display for PlayoutReport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "Host playout: {} frames at 30 fps, {} stereo frames, {} repeats, {} unused pictures, max age {:.3} ms, {} preroll and {} tail samples per channel.",
            self.frames,
            u64::from(self.frames) * STEP as u64,
            self.repeats,
            self.unused,
            self.max_age as f64 * 1000.0 / f64::from(SAMPLE_RATE),
            self.preroll,
            self.tail
        )
    }
}

struct Driver<F> {
    mix: HostMix,
    timeline: Timeline<F>,
}

impl<F: FnMut(Interval<'_>) -> io::Result<()>> Driver<F> {
    fn controlled(control: &crate::Control, bytes: usize, limit: u32, emit: F) -> Self {
        let mut timeline = Timeline::new(bytes, limit, emit);
        timeline.control = Some(control.clone());
        timeline.usage = crate::control::PictureTracker::new(control);
        timeline.preview_slot = control.waiting().then_some(0);
        Self {
            mix: HostMix::with_control(control),
            timeline,
        }
    }

    // A static screen may never send a second complete picture. Retain
    // the selected image history but start both PCM tracks and all counters
    // afresh. Native callbacks may still deliver audio queued before Start.
    fn check_start(&mut self, now: impl FnOnce() -> io::Result<u64>) -> io::Result<()> {
        let timeline = &mut self.timeline;
        if timeline.preview_slot.is_some() {
            let control = timeline.control.as_ref().unwrap();
            if !control.waiting() {
                timeline.record_from = now()?;
                timeline.preview_slot = None;
                timeline.samples.clear();
                timeline.first = None;
                timeline.end = 0;
                self.mix = HostMix::with_control(control);
            }
        }
        Ok(())
    }

    fn audio(&mut self, kind: Input, host: u64, data: &[Stereo]) -> io::Result<()> {
        let skip = self.timeline.record_from.saturating_sub(host);
        if skip > 0 && skip >= data.len() as u64 {
            return Ok(());
        }
        let data = &data[skip as usize..];
        let host = host + skip;
        self.mix.push_with_mix(
            kind,
            host,
            data,
            |first, block| self.timeline.audio(first, block),
            |_, _| Ok(()),
        )
    }

    fn finish(self, converted: u64) -> io::Result<(MixReport, PlayoutReport)> {
        let mix = self.mix.finish()?;
        let sync = self.timeline.finish()?;
        let played = u64::from(sync.frames) * STEP as u64;
        if mix.mixed != sync.preroll + played + sync.tail
            || converted != u64::from(sync.frames - sync.repeats) + sync.unused
        {
            return Err(invalid("Host playout accounting mismatch."));
        }
        Ok((mix, sync))
    }
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub struct Report {
    pub capture: studio_platform::macos::DualReport,
    pub conversion: studio_platform::macos::ConversionReport,
    pub mix: MixReport,
    pub playout: PlayoutReport,
}

/// Deliver only paired intervals on the driver thread. Cancellation produces
/// no report. A recording consumer must also wait for successful teardown.
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub fn capture(
    seconds: u32,
    cursor: bool,
    profile: crate::RecordingProfile,
    emit: impl FnMut(Interval<'_>) -> io::Result<()>,
) -> io::Result<Option<Report>> {
    capture_controlled(
        seconds,
        cursor,
        &crate::Control::with_profile(profile),
        emit,
    )
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn capture_controlled(
    seconds: u32,
    cursor: bool,
    control: &crate::Control,
    emit: impl FnMut(Interval<'_>) -> io::Result<()>,
) -> io::Result<Option<Report>> {
    use studio_platform::macos::{
        CaptureAction, HostSample, InputKind, capture_host_av_with_microphone,
    };
    let profile = control.profile();
    let limit = seconds
        .checked_mul(30)
        .ok_or_else(|| invalid("Invalid playout duration."))?;
    let mut driver = Driver::controlled(control, profile.nv12_bytes(), limit, emit);
    let action = || {
        let frames = control.frames();
        if !control.stopping(frames) {
            if control.waiting() {
                CaptureAction::Preview
            } else {
                CaptureAction::Continue
            }
        } else if frames == 0 {
            CaptureAction::Cancel
        } else {
            CaptureAction::Finish
        }
    };
    let result = capture_host_av_with_microphone(
        seconds,
        cursor,
        profile,
        control.microphone_pin().map(AsRef::as_ref),
        action,
        |event| {
            driver.check_start(studio_platform::macos::host_position_now)?;
            match event {
                HostSample::Video(time, received, bytes) => {
                    driver.timeline.video_at(time, received, bytes)
                }
                HostSample::Audio(kind, time, data) => {
                    let input = match kind {
                        InputKind::Playback => Input::Playback,
                        InputKind::Microphone => Input::Microphone,
                    };
                    driver.audio(input, time, data)
                }
            }
        },
    )
    .inspect_err(|_| driver.mix.interrupted())?;
    // A stop may arrive during the last batch, before the first complete
    // interval. The native result above already validated teardown.
    if control.frames() == 0 && control.stop_requested() {
        return Ok(None);
    }
    result
        .map(|(capture, conversion)| {
            let (mix, playout) = driver.finish(conversion.converted)?;
            Ok(Report {
                capture,
                conversion,
                mix,
                playout,
            })
        })
        .transpose()
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::audio::FRAMES;

    #[test]
    fn overlay_changes_use_original_held_pixels_and_leave_the_audio_clock_alone() {
        let control = crate::Control::default();
        let size = control.mode().nv12_bytes();
        let mut scene = vec![[0; 4]; 320 * 180];
        scene[0]=[255, 0, 0, 255];
        control.apply_overlay(&scene).unwrap();
        let mut emitted = Vec::new();
        let mut driver = Driver::controlled(&control, size, 2, |interval| {
            emitted.push((interval.host,interval.nv12[0],interval.nv12[5]));
            control.clear_overlay();
            Ok(())
        });
        driver.timeline.video(10_120,&vec![16;size]).unwrap();
        for n in 0..=8 {
            for input in [Input::Playback,Input::Microphone] {
                driver.audio(input,10_000 + n*480,&[[0.;2];480]).unwrap();
            }
        }
        drop(driver);
        assert_eq!(emitted,[(10_120,63,16),(11_720,16,16)]);
    }


    #[test]
    fn paired_output_uses_limited_mix_and_accounts_for_every_host_sample() {
        for order in [
            [Input::Playback, Input::Microphone],
            [Input::Microphone, Input::Playback],
        ] {
            let mut count = 0;
            let mut driver = Driver {
                mix: HostMix::default(),
                timeline: Timeline::new(2, 60, |interval: Interval<'_>| {
                    assert_eq!(interval.index, count);
                    assert_eq!(interval.host, 50_120 + 1600 * u64::from(count));
                    assert_eq!(interval.nv12, [10, 20]);
                    assert!(interval.pcm.iter().all(|pair| *pair == [1.0, 0.0]));
                    count += 1;
                    Ok(())
                }),
            };
            driver.timeline.video(50_120, &[10, 20]).unwrap();
            for n in 0..=100 {
                for input in order {
                    let value = match input {
                        Input::Playback => [0.75, -0.5],
                        Input::Microphone => [0.5; 2],
                    };
                    driver
                        .audio(input, 50_000 + 480 * n, &[value; 480])
                        .unwrap();
                }
            }
            let (mix, playout) = driver.finish(1).unwrap();
            assert_eq!(count, 29);
            assert_eq!(mix.mixed, 48_000);
            assert_eq!((playout.preroll, playout.tail), (120, 1480));
            assert_eq!(playout.repeats, 28);
            assert!(
                playout
                    .to_string()
                    .contains("29 frames at 30 fps, 46400 stereo frames")
            );
        }
    }

    #[test]
    fn clipped_host_samples_exclude_preroll_tail_and_failed_output() {
        use studio_core::audio::Clipping;
        for fail in [true, false] {
            let control = crate::Control::default();
            let mut driver = Driver::controlled(&control, 1, 2, |interval| {
                assert!(interval.pcm.iter().flatten().all(|s| s.abs() <= 1.0));
                if fail && interval.index == 1 {
                    return Err(invalid("rejected interval"));
                }
                Ok(())
            });
            driver.timeline.video(10_120, &[1]).unwrap();
            let result = (0..=8).try_for_each(|n| {
                let first = 10_000 + n * 480;
                let samples: MixBlock = std::array::from_fn(|i| match n * 480 + i as u64 {
                    119 | 127 | 1719 | 1720 | 3320 => [0.75, -0.75],
                    _ => [0.25, -0.25],
                });
                driver.audio(Input::Playback, first, &samples)?;
                driver.audio(Input::Microphone, first, &samples)
            });
            assert_eq!(result.is_err(), fail);
            assert_eq!(
                control.submitted_clipping(),
                Some(Clipping {
                    first: 7,
                    frames: if fail { 2 } else { 3 },
                })
            );
        }
    }

    #[test]
    fn rejected_host_interval_keeps_first_picture_offset_in_interrupted_mix() {
        let control = crate::Control::default();
        let mut driver = Driver::controlled(&control, 1, 2, |interval| {
            if interval.index == 1 {
                return Err(invalid("rejected interval"));
            }
            Ok(())
        });
        driver.timeline.video(10_120, &[1]).unwrap();
        let result = (0..=8).try_for_each(|n| {
            let first = 10_000 + n * 480;
            driver.audio(Input::Playback, first, &[[0.0; 2]; 480])?;
            if n != 3 {
                driver.audio(Input::Microphone, first, &[[0.0; 2]; 480])?;
            }
            Ok::<_, io::Error>(())
        });
        assert_eq!(result.unwrap_err().to_string(), "rejected interval");
        assert_eq!(control.frames(), 1);
        let report = control.interrupted_mix().unwrap();
        assert!(report.ends_with("Interrupted input coverage: 3360 mixed, 120 preroll, 480 incomplete, longest 480 from 1440 at 48000 Hz"), "{report}");
    }

    #[test]
    fn host_gap_straddles_the_five_second_cut_in_the_recovery_trial() {
        // The host clock starts 120 samples before the first eligible picture.
        // Skip microphone block 500, then deliver timestamps on both tracks
        // up to the last confirmed block before a simulated screen timeout.
        const ORIGIN: u64 = 7000;
        const PREROLL: u64 = 120;
        let control = crate::Control::with_profile(crate::RecordingProfile::FullHd30);
        let mut driver = Driver::controlled(&control, 1, 18 * 30, |interval| {
            assert_eq!(interval.nv12, [interval.index as u8]);
            assert_eq!(
                interval.host,
                ORIGIN + PREROLL + u64::from(interval.index) * 1600
            );
            for (i, pair) in interval.pcm.iter().enumerate() {
                let position = interval.host - ORIGIN + i as u64;
                let missing = (240_000..240_480).contains(&position);
                assert_eq!(*pair, [0.25, if missing { 0.0 } else { 0.25 }]);
            }
            Ok(())
        });
        let mut picture = 0;
        for block in 0..=584 {
            let time = ORIGIN + block * FRAMES as u64;
            let next = ORIGIN + PREROLL + picture * STEP as u64;
            if next <= time {
                driver.timeline.video(next, &[picture as u8]).unwrap();
                picture += 1;
            }
            driver
                .audio(Input::Playback, time, &[[0.25, 0.0]; FRAMES])
                .unwrap();
            if block != 500 {
                driver
                    .audio(Input::Microphone, time, &[[0.0, 0.25]; FRAMES])
                    .unwrap();
            }
        }
        assert_eq!(control.frames(), 175);
        assert_eq!(driver.timeline.samples.len(), 200);
        driver.mix.interrupted();
        drop(driver);
        let report = format!(
            "{}\n{}",
            control.picture_use().unwrap(),
            control.interrupted_mix().unwrap()
        );
        let fixture = include_str!("../tests/fixtures/macos-interrupted-mix.txt");
        assert!(report.lines().eq(fixture.lines()), "{report}");
    }

    #[test]
    fn delivery_counts_must_match_the_capture_summary() {
        let mut driver = Driver {
            mix: HostMix::default(),
            timeline: Timeline::new(1, 30, |_: Interval<'_>| Ok(())),
        };
        driver.timeline.video(0, &[1]).unwrap();
        for i in 0..=4 {
            for input in [Input::Playback, Input::Microphone] {
                driver.audio(input, i * 480, &[[0.0; 2]; 480]).unwrap();
            }
        }
        assert!(driver.finish(2).is_err());
    }

    fn sequence(i: u64) -> MixBlock {
        std::array::from_fn(|k| [(i as usize * FRAMES + k) as f32 / 131072.0, 0.0])
    }

    #[test]
    fn trims_inside_a_block_and_never_borrows_a_future_picture() {
        for audio_first in [true, false] {
            let mut observed = vec![];
            let mut stream = Timeline::new(1, 30, |s: Interval<'_>| {
                assert_eq!(s.host, 10_120 + u64::from(s.index) * 1600);
                for (i, pair) in s.pcm.iter().enumerate() {
                    assert_eq!(pair[0] * 131072.0, (s.host - 10_000 + i as u64) as f32);
                }
                observed.push(s.nv12[0]);
                Ok(())
            });
            if audio_first {
                stream.audio(10_000, &sequence(0)).unwrap();
            }
            stream.video(10_120, &[1]).unwrap();
            stream.video(11_721, &[2]).unwrap();
            stream.video(14_920, &[3]).unwrap();
            for i in u64::from(audio_first)..14 {
                stream.audio(10_000 + i * 480, &sequence(i)).unwrap();
            }
            let r = stream.finish().unwrap();
            assert_eq!(observed, [1, 1, 2, 3]);
            assert_eq!((r.frames, r.repeats, r.unused, r.max_age), (4, 1, 0, 1600));
            assert_eq!((r.preroll, r.tail), (120, 200));
        }
    }

    #[test]
    fn bounded_audio_preroll_static_frames_and_requested_end() {
        let mut stream = Timeline::new(1, 60, |s: Interval<'_>| {
            assert_eq!(s.host, 4800 + u64::from(s.index) * 1600);
            assert_eq!(s.nv12, [7]);
            Ok(())
        });
        for i in 0..20 {
            stream.audio(i * 480, &sequence(i)).unwrap();
        }
        assert_eq!(stream.samples.len(), HISTORY);
        stream.video(0, &[7]).unwrap();
        for i in 20..212 {
            stream.audio(i * 480, &sequence(i)).unwrap();
        }
        let r = stream.finish().unwrap();
        assert_eq!(
            (r.frames, r.repeats, r.preroll, r.tail),
            (60, 59, 4800, 960)
        );
    }

    #[test]
    fn late_audio_keeps_bounded_video_history_and_superseded_counts() {
        let mut stream = Timeline::new(1, 30, |s: Interval<'_>| {
            assert_eq!(s.nv12, [19]);
            Ok(())
        });
        for n in 0..20u8 {
            stream.video(u64::from(n) * 1600, &[n]).unwrap();
        }
        assert_eq!(stream.pictures.len(), PICTURES);
        for i in 0..4 {
            stream.audio(32_000 + i * 480, &sequence(i)).unwrap();
        }
        let r = stream.finish().unwrap();
        assert_eq!((r.frames, r.unused, r.tail), (1, 19, 320));
    }

    #[test]
    fn clock_and_queue_failures_never_select_unavailable_pixels() {
        let mut stream = Timeline::new(1, 30, |_: Interval<'_>| Ok(()));
        assert!(stream.video(1, &[]).is_err());
        stream.video(1, &[1]).unwrap();
        assert!(stream.video(1, &[1]).is_err());
        for i in 0..4 {
            stream.audio(i * 480, &sequence(i)).unwrap();
        }
        assert!(stream.audio(1921, &sequence(4)).is_err());
        for i in 1..=6 {
            stream.video(1601 + i * 1600, &[1]).unwrap();
        }
        assert!(stream.video(1601 + 7 * 1600, &[1]).is_err());
        let mut short = Timeline::new(1, 30, |_: Interval<'_>| panic!("no overlap"));
        short.audio(5, &sequence(0)).unwrap();
        short.video(485, &[2]).unwrap();
        assert!(short.finish().is_err());
    }

    #[test]
    fn failed_consumer_stops_further_delivery_and_report() {
        let mut stream = Timeline::new(1, 30, |_: Interval<'_>| Err(io::Error::other("sink")));
        stream.video(0, &[0]).unwrap();
        for i in 0..3 {
            stream.audio(i * 480, &sequence(i)).unwrap();
        }
        assert_eq!(
            stream.audio(1440, &sequence(3)).unwrap_err().to_string(),
            "sink"
        );
        assert!(stream.video(1800, &[1]).is_err());
        assert!(stream.finish().is_err());
    }

    #[test]
    fn rejected_repeated_picture_is_excluded_from_the_interruption_report() {
        let control = crate::Control::default();
        let mut driver = Driver::controlled(&control, 1, 30, |i: Interval<'_>| {
            if i.index == 2 {
                return Err(io::Error::other("queue full"));
            }
            Ok(())
        });
        driver.timeline.video(0, &[1]).unwrap();
        for i in 0..9 {
            driver.timeline.audio(i * 480, &sequence(i)).unwrap();
        }
        assert!(driver.timeline.audio(4320, &sequence(9)).is_err());
        drop(driver);
        assert_eq!(control.frames(), 2);
        assert_eq!(
            control.picture_use().unwrap().to_string(),
            "Source pictures: 2 submitted, repeats 1, longest 1 from frame 1"
        );
        assert_eq!(
            control
                .picture_use()
                .unwrap()
                .cadence_report(control.mode())
                .unwrap(),
            "Picture cadence  ·  1 new selection in 2 submitted frames (15.00/s at 30 fps)  ·  Repeat runs 1"
        );
    }

    #[test]
    fn preview_uses_no_recording_slots_and_discards_pending_audio_at_start() {
        check_preview_handoff(std::time::Duration::ZERO);
    }

    #[test]
    fn overdue_preview_yields_without_losing_recording_slots_at_start() {
        check_preview_handoff(std::time::Duration::from_millis(34));
    }

    fn check_preview_handoff(elapsed: std::time::Duration) {
        for profile in [
            crate::RecordingProfile::Hd30,
            crate::RecordingProfile::FullHd30,
        ] {
            let control = crate::Control::preview_for(profile);
            let mut driver =
                Driver::controlled(&control, profile.nv12_bytes(), 3, |i: Interval<'_>| {
                    assert_eq!(i.host, 12_000 + u64::from(i.index) * STEP as u64);
                    assert!(i.pcm.iter().all(|v| *v == [0.25; 2]));
                    assert_eq!(i.nv12[0], 235);
                    Ok(())
                });
            // The recording thumbnail has a 1/30 s budget. Exercise both
            // outcomes independently of scheduling on the test host.
            driver.timeline.preview_elapsed = Some(elapsed);
            let mut image = vec![128; profile.nv12_bytes()];
            image[..profile.width() * profile.height()].fill(235);
            let received = Instant::now() - std::time::Duration::from_secs(1);
            driver.timeline.video_at(0, received, &image).unwrap();
            for n in 0..=20 {
                driver.check_start(|| panic!("not recording")).unwrap();
                for input in [Input::Playback, Input::Microphone] {
                    // A microphone gap confined to preview must not appear
                    // in the diagnostics of the subsequent recording.
                    if n != 3 || matches!(input, Input::Playback) {
                        driver.audio(input, n * 480, &[[0.375; 2]; 480]).unwrap();
                    }
                }
            }
            assert_eq!(control.frames(), 0);
            assert_eq!(control.take_peaks(), [0.375; 2]);
            let preview = control.take_pending_preview().unwrap();
            assert_eq!(preview.rgb[..3], [255; 3]);
            assert_eq!(preview.received, received);
            assert!(!preview.recording);
            control.add_both_missing(50, 100, 100..150);
            control.start();
            driver.check_start(|| Ok(12_000)).unwrap();
            assert_eq!(control.rms(), [0.0; 2]);
            assert_eq!(control.both_missing_frames(), 0);
            for input in [Input::Playback, Input::Microphone] {
                driver.audio(input, 11_000, &[[0.5; 2]; 480]).unwrap();
                let mut crossing = [[0.125; 2]; 960];
                crossing[..480].fill([0.5; 2]);
                driver.audio(input, 11_520, &crossing).unwrap();
            }
            for n in 1..=10 {
                driver.check_start(|| panic!("duplicate start")).unwrap();
                for input in [Input::Playback, Input::Microphone] {
                    driver
                        .audio(input, 12_000 + n * 480, &[[0.125; 2]; 480])
                        .unwrap();
                }
            }
            let (mix, report) = driver.finish(1).unwrap();
            assert_eq!((report.frames, control.frames(), report.repeats), (3, 3, 2));
            let pictures = control.picture_use().unwrap();
            assert_eq!(pictures.repeated, report.repeats);
            assert_eq!(pictures.longest_repeat(), Some(1..3));
            assert_eq!((mix.mixed, report.preroll, report.tail), (4800, 0, 0));
            assert_eq!(mix.timing, [crate::InputTiming::default(); 2]);
            assert_eq!(
                control.input_diagnostics().unwrap().map(|row| row.timing),
                mix.timing.map(Some)
            );
            assert_eq!(control.take_peaks(), [0.125; 2]);
            if elapsed.is_zero() {
                let held = control.take_pending_preview().unwrap();
                assert_eq!(held.received, received);
                assert!(held.recording);
                assert_eq!(control.preview_deadline_skips(), 0);
            } else {
                assert!(control.take_pending_preview().is_none());
                assert_eq!(control.preview_deadline_skips(), 1);
                assert_eq!(control.preview_pause(), Some(crate::PreviewPause::Deadline));
            }
        }
    }

    #[test]
    fn live_control_uses_mix_block_gains_and_preserves_muted_coverage() {
        let control = crate::Control::default();
        control.set_volume([50, 0]);
        control.add_both_missing(50, 100, 100..150);
        let mut driver = Driver::controlled(&control, 1, 30, |i: Interval<'_>| {
            for (j, v) in i.pcm.iter().enumerate() {
                let block = (i.index as usize * STEP + j) / FRAMES;
                let expected = match block {
                    0..=3 => 0.25,
                    4..=6 => 0.125,
                    _ => 0.0,
                };
                assert_eq!(*v, [expected; 2]);
            }
            Ok(())
        });
        driver.timeline.video(5000, &[1]).unwrap();
        for n in 0..=10 {
            let host = 5000 + 480 * n;
            driver
                .audio(Input::Playback, host, &[[0.5; 2]; 480])
                .unwrap();
            driver
                .audio(Input::Microphone, host, &[[0.125; 2]; 480])
                .unwrap();
            if n == 4 {
                assert_eq!(control.frames(), 1);
                assert_eq!(control.take_peaks(), [0.25, 0.0]);
                control.set_volume([0, 100]);
            }
            if n == 7 {
                assert_eq!(control.frames(), 2);
                assert_eq!(control.take_peaks(), [0.0, 0.125]);
                assert_eq!(control.rms(), [0.0, 0.125]);
                control.set_volume([0, 0]);
                control.stop();
            }
        }
        let (mix, playout) = driver.finish(1).unwrap();
        assert_eq!((playout.frames, control.frames()), (3, 3));
        assert_eq!(control.take_peaks(), [0.0; 2]);
        assert_eq!(mix.missing, [0; 2]);
        assert_eq!(mix.shared, 0);
        assert_eq!(mix.peak, 0.25);
    }

    #[test]
    fn requested_stop_caps_pending_batches_at_the_first_shared_boundary() {
        for after in 1..=6 {
            let control = crate::Control::default();
            let mut timeline = Timeline::new(1, 30, |interval: Interval<'_>| {
                assert_eq!(control.frames(), interval.index);
                if interval.index + 1 == after {
                    control.stop();
                    control.stop();
                }
                Ok(())
            });
            timeline.control = Some(control.clone());
            timeline.video(101, &[1]).unwrap();
            for packet in 0..30 {
                timeline.audio(packet * 480, &[[0.0; 2]; 480]).unwrap();
            }
            timeline.video(14000, &[2]).unwrap();
            let r = timeline.finish().unwrap();
            assert_eq!(r.frames, after.next_multiple_of(3));
            assert_eq!(r.frames, control.frames());
            assert_eq!(r.preroll, 101);
            assert_eq!(r.unused, 1);
            assert_eq!(r.tail + 101 + u64::from(r.frames) * 1600, 14400);
        }
    }

    #[test]
    fn stop_without_delivery_never_counts_a_frame_or_hides_sink_failure() {
        for cancel in [true, false] {
            let control = crate::Control::default();
            let mut timeline = Timeline::new(1, 30, |_: Interval<'_>| {
                assert!(!cancel);
                control.stop();
                Err(io::Error::other("queue full"))
            });
            timeline.control = Some(control.clone());
            timeline.video(0, &[1]).unwrap();
            if cancel {
                control.stop();
            }
            let result = (0..4).try_for_each(|n| timeline.audio(n * 480, &[[0.0; 2]; 480]));
            if cancel {
                result.unwrap();
            } else {
                assert_eq!(result.unwrap_err().to_string(), "queue full");
            }
            assert_eq!(control.frames(), 0);
            assert!(timeline.finish().is_err());
        }
    }

    #[test]
    fn continuous_host_time() {
        // Keep debug tests short. Release exercises an hour of media time
        // with the same mixer and timeline, using timestamps in place of video pixels.
        const SECONDS: u64 = if cfg!(debug_assertions) { 3 } else { 3600 };
        const FRAMES: u32 = SECONDS as u32 * 30;
        const BASE: u64 = 2_500_000_000;
        let mut delivered = 0u32;
        let mut driver = Driver {
            mix: HostMix::default(),
            timeline: Timeline::new(8, FRAMES, |i: Interval<'_>| {
                assert_eq!(i.index, delivered);
                assert_eq!(i.host, BASE + u64::from(delivered) * 1600);
                let image = u64::from_le_bytes(i.nv12.try_into().unwrap());
                assert!(image <= i.host && i.host - image < 3200);
                assert!(i.pcm.iter().all(|v| v == &[0.75, 0.0]));
                delivered += 1;
                Ok(())
            }),
        };
        let mut frame = 0u64;
        for packet in 0..=SECONDS * 100 {
            let t = BASE + 480 * packet;
            while frame < SECONDS * 30 && BASE + 1600 * frame <= t {
                if frame % 37 != 36 {
                    let pts = BASE + 1600 * frame;
                    driver.timeline.video(pts, &pts.to_le_bytes()).unwrap();
                }
                frame += 1;
            }
            driver
                .audio(Input::Playback, t, &[[0.25, -0.5]; 480])
                .unwrap();
            driver
                .audio(Input::Microphone, t, &[[0.5; 2]; 480])
                .unwrap();
            assert!(driver.timeline.pictures.len() <= PICTURES);
            assert!(driver.timeline.samples.len() <= HISTORY);
        }
        let count = driver.timeline.received;
        let (mix, r) = driver.finish(count).unwrap();
        assert_eq!(delivered, FRAMES);
        assert_eq!(mix.mixed, SECONDS * 48000);
        assert_eq!(mix.missing, [0; 2]);
        assert_eq!(r.repeats, FRAMES / 37);
        assert_eq!(r.max_age, STEP as u64);
        assert_eq!((r.tail, r.preroll, r.unused), (0, 0, 0));
        println!("{}\n{}", r, mix);
    }
}

#[cfg(any(
    test,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
mod clip;
#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
mod recording;
#[cfg(any(
    test,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
mod worker;
#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
pub use clip::Encoded;
#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
pub use recording::{record, record_segmented, record_with_control, synthetic_segments};

#[cfg(any(
    test,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
pub use crate::with_recovery;
