//! Explicit CPU path. Only owned, tightly packed pixels leave the callback.
//! The stream has one slot, including time spent in the consumer.
use super::{Source, timeline::SampleTime};
use crate::nv12::{self, Packed};
use std::{
    io,
    time::{Duration, Instant},
};
use studio_media::codec::RecordingProfile;

fn invalid(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

pub(super) struct Frame {
    width: usize,
    height: usize,
    pixels: Vec<u8>,
    ready: Option<(SampleTime, Instant, Duration)>,
}

impl Frame {
    pub(super) fn new(source: Source) -> io::Result<Self> {
        source.check_image_size()?;
        let (width, height) = (source.width as usize, source.height as usize);
        if width == 0 || height == 0 {
            return Err(invalid("Empty BGRA source."));
        }
        let size = width * height * 4;
        let mut pixels = Vec::new();
        pixels.try_reserve_exact(size).map_err(io::Error::other)?;
        pixels.resize(size, 0);
        Ok(Self {
            width,
            height,
            pixels,
            ready: None,
        })
    }

    pub(super) fn accept(
        &mut self,
        time: SampleTime,
        copy: impl FnOnce(&mut [u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        if self.ready.is_none() {
            let start = Instant::now();
            copy(&mut self.pixels)?;
            self.ready = Some((time, start, start.elapsed()));
        }
        Ok(())
    }

    /// Change only the timestamp of an accepted image. Do this before
    /// conversion while the synchronization clock is still available.
    pub(super) fn map_time(
        &mut self,
        map: impl FnOnce(SampleTime) -> io::Result<SampleTime>,
    ) -> io::Result<()> {
        let (time, ..) = self
            .ready
            .as_mut()
            .ok_or_else(|| invalid("No pending screen timestamp."))?;
        *time = map(*time)?;
        Ok(())
    }

    pub(super) fn take(slot: &mut Option<Self>) -> Option<Self> {
        slot.take_if(|f| f.ready.is_some())
    }
}

/// Validate the last visible byte before mapping any row. No trailing
/// padding on the final row is required.
pub(super) fn copy_rows<'a>(
    output: &mut [u8],
    width: usize,
    height: usize,
    stride: usize,
    available: usize,
    mut row: impl FnMut(usize, usize) -> &'a [u8],
) -> io::Result<()> {
    let err = || invalid("Invalid BGRA stride or data size.");
    let visible = width.checked_mul(4).ok_or_else(err)?;
    let end = height
        .checked_sub(1)
        .and_then(|h| h.checked_mul(stride))
        .and_then(|n| n.checked_add(visible))
        .ok_or_else(err)?;
    if visible == 0
        || stride < visible
        || end > available
        || end > isize::MAX as usize
        || visible.checked_mul(height) != Some(output.len())
    {
        return Err(err());
    }
    for (i, target) in output.chunks_exact_mut(visible).enumerate() {
        let bytes = row(i * stride, visible);
        if bytes.len() != visible {
            return Err(err());
        }
        target.copy_from_slice(bytes);
    }
    Ok(())
}

#[derive(Debug, Default)]
pub struct ConversionReport {
    pub converted: u64,
    pub skipped: u64,
    pub copied_bytes: u64,
    pub copy_time: Duration,
    pub conversion_time: Duration,
    pub slowest: Duration,
    pub over_budget: u64,
}

impl std::fmt::Display for ConversionReport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let mean = |sum: Duration| sum.as_secs_f64() * 1000.0 / self.converted.max(1) as f64;
        write!(
            f,
            "NV12: {} converted, {} skipped. BGRA copy: {} bytes, mean {:.3} ms. Conversion: mean {:.3} ms, max {:.3} ms, {} over 1/30 s.",
            self.converted,
            self.skipped,
            self.copied_bytes,
            mean(self.copy_time),
            mean(self.conversion_time),
            self.slowest.as_secs_f64() * 1000.0,
            self.over_budget
        )
    }
}

pub(super) type Consumer<'a> = dyn FnMut(SampleTime, Instant, &[u8]) -> io::Result<()> + 'a;

pub(super) struct Converter<'a> {
    profile: RecordingProfile,
    output: Vec<u8>,
    report: ConversionReport,
    consume: &'a mut Consumer<'a>,
}

impl<'a> Converter<'a> {
    pub(super) fn new(profile: RecordingProfile, consume: &'a mut Consumer<'a>) -> Self {
        Self {
            profile,
            output: vec![0; profile.nv12_bytes()],
            report: ConversionReport::default(),
            consume,
        }
    }

    pub(super) fn deliver(&mut self, frame: &mut Frame) -> io::Result<()> {
        let (time, received, copy) = frame
            .ready
            .take()
            .ok_or_else(|| invalid("No screen pixels to convert."))?;
        let start = Instant::now();
        let pitch = frame.width * 4;
        nv12::convert(
            self.profile,
            Packed::BGRA,
            frame.width,
            frame.height,
            |i| &frame.pixels[i * pitch..(i + 1) * pitch],
            &mut self.output,
        );
        let elapsed = start.elapsed();
        (self.consume)(time, received, &self.output)?;
        let r = &mut self.report;
        r.converted += 1;
        r.copied_bytes += frame.pixels.len() as u64;
        r.copy_time += copy;
        r.conversion_time += elapsed;
        r.slowest = r.slowest.max(elapsed);
        r.over_budget += u64::from(elapsed > Duration::from_secs(1) / 30);
        Ok(())
    }

    pub(super) fn finish(mut self, complete: u64) -> io::Result<ConversionReport> {
        if self.report.converted == 0 || self.report.converted > complete {
            return Err(invalid("Incomplete NV12 screen delivery."));
        }
        self.report.skipped = complete - self.report.converted;
        Ok(self.report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::macos::SourceKind;

    fn source() -> Source {
        Source {
            kind: SourceKind::Window,
            width: 2,
            height: 2,
            scale: 1.0,
        }
    }
    fn stamp(ticks: i64) -> SampleTime {
        SampleTime::new(ticks, 600, 4).unwrap()
    }

    #[test]
    fn only_visible_pixels_are_copied_and_invalid_layouts_are_never_read() {
        let data = [1, 2, 3, 4, 9, 9, 5, 6, 7, 8];
        let mut pixels = [0; 8];
        copy_rows(&mut pixels, 1, 2, 6, data.len(), |i, n| &data[i..i + n]).unwrap();
        assert_eq!(pixels, [1, 2, 3, 4, 5, 6, 7, 8]);
        for (w, h, stride, len) in [
            (0, 2, 4, 8),
            (1, 0, 4, 8),
            (1, 2, 3, 8),
            (1, 2, 6, 9),
            (2, 2, 8, 16),
            (1, 2, usize::MAX, usize::MAX),
            (usize::MAX, 2, 8, 16),
        ] {
            assert!(
                copy_rows(&mut pixels, w, h, stride, len, |_, _| panic!(
                    "unexpected read"
                ))
                .is_err()
            );
        }
    }

    #[test]
    fn one_slot_holds_the_first_picture_until_delivery_and_reuses_both_allocations() {
        let mut slot = Some(Frame::new(source()).unwrap());
        let address = slot.as_ref().unwrap().pixels.as_ptr();
        assert!(Frame::take(&mut slot).is_none());
        for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
            let mut previous = None;
            let receipt = std::cell::Cell::new(Instant::now());
            let mut consume = |pts: SampleTime, received: Instant, data: &[u8]| {
                assert_eq!(received, receipt.get());
                assert_eq!(pts.epoch, 4);
                let center = (profile.height() / 2) * profile.width() + profile.width() / 2;
                let uv = profile.width() * profile.height() + center / 2 + profile.width() / 4;
                assert_eq!(data.len(), profile.nv12_bytes());
                assert_eq!(data[0], 16);
                if pts.pts.ticks == -7 {
                    assert_eq!(data[center], 63);
                    assert_eq!(&data[uv..uv + 2], &[102, 240]);
                    previous = Some(data.as_ptr());
                } else {
                    assert_eq!(pts.pts.ticks, 33);
                    assert_eq!(previous, Some(data.as_ptr()));
                    assert_eq!(data[center], 235);
                    assert_eq!(&data[uv..uv + 2], &[128, 128]);
                }
                Ok(())
            };
            let mut converter = Converter::new(profile, &mut consume);
            for (pts, pixel) in [(-7, [0, 0, 255, 0]), (33, [255; 4])] {
                let frame = slot.as_mut().unwrap();
                assert_eq!(address, frame.pixels.as_ptr());
                frame
                    .accept(stamp(pts), |buf| {
                        buf.as_chunks_mut::<4>().0.fill(pixel);
                        Ok(())
                    })
                    .unwrap();
                frame
                    .accept(stamp(pts + 1), |_| panic!("busy slot must not copy"))
                    .unwrap();
                receipt.set(frame.ready.unwrap().1);
                frame.map_time(Ok).unwrap();
                let mut ready = Frame::take(&mut slot).unwrap();
                assert!(slot.is_none());
                converter.deliver(&mut ready).unwrap();
                assert!(converter.deliver(&mut ready).is_err());
                slot = Some(ready);
            }
            let report = converter.finish(4).unwrap();
            assert_eq!(
                (report.converted, report.skipped, report.copied_bytes),
                (2, 2, 32)
            );
            assert!(report.slowest <= report.conversion_time);
            assert!(report.over_budget <= 2);
            assert!(report.to_string().contains("2 converted, 2 skipped"));
        }
    }

    #[test]
    fn bad_geometry_copy_and_consumer_errors_do_not_report_a_frame() {
        assert!(
            Frame::new(Source {
                width: 0,
                ..source()
            })
            .is_err()
        );
        assert!(
            Frame::new(Source {
                width: u32::MAX,
                ..source()
            })
            .is_err()
        );
        let mut frame = Frame::new(source()).unwrap();
        assert!(
            frame
                .accept(stamp(0), |_| Err(io::Error::other("copy")))
                .is_err()
        );
        assert!(frame.ready.is_none());
        frame
            .accept(stamp(1), |data| {
                data.fill(0);
                Ok(())
            })
            .unwrap();
        let mut reject = |_: SampleTime, _: Instant, _: &[u8]| Err(io::Error::other("consumer"));
        let mut converter = Converter::new(RecordingProfile::Hd30, &mut reject);
        assert_eq!(
            converter.deliver(&mut frame).unwrap_err().to_string(),
            "consumer"
        );
        assert!(converter.finish(1).is_err());
    }
}

#[test]
fn report_separates_copy_from_conversion_and_uses_only_delivered_frames() {
    let report = ConversionReport {
        converted: 2,
        skipped: 8,
        copied_bytes: 96,
        copy_time: Duration::from_micros(500),
        conversion_time: Duration::from_millis(45),
        slowest: Duration::from_millis(40),
        over_budget: 1,
    };
    assert_eq!(
        report.to_string(),
        "NV12: 2 converted, 8 skipped. BGRA copy: 96 bytes, mean 0.250 ms. Conversion: mean 22.500 ms, max 40.000 ms, 1 over 1/30 s."
    );
}

#[test]
#[ignore = "requires FFmpeg with the scale filter"]
fn padded_screen_color_bars_match_ffmpeg() {
    use super::SourceKind;
    use std::{
        io::Write,
        process::{Command, Stdio},
    };

    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let (w, h) = (profile.width(), profile.height());
        let stride = w * 4 + 32;
        let mut padded = vec![0xab; stride * h];
        for (i, row) in padded.chunks_exact_mut(stride).enumerate() {
            for (x, pixel) in row[..w * 4].as_chunks_mut::<4>().0.iter_mut().enumerate() {
                // All eight RGB cube corners. Reverse the bars halfway
                // down to make skipped or duplicated rows detectable.
                let n = (8 * x / w) ^ if i >= h / 2 { 7 } else { 0 };
                *pixel = [
                    if n & 1 == 0 { 0 } else { 255 },
                    if n & 2 == 0 { 0 } else { 255 },
                    if n & 4 == 0 { 0 } else { 255 },
                    255,
                ];
            }
        }
        let mut child = Command::new("ffmpeg")
            .args([
                "-nostdin",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pixel_format",
                "bgra",
                "-video_size",
                &format!("{w}x{h}"),
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=out_color_matrix=bt709:out_range=tv:flags=neighbor",
                "-pix_fmt",
                "nv12",
                "-threads",
                "1",
                "-f",
                "rawvideo",
                "pipe:1",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        {
            let mut pipe = child.stdin.take().unwrap();
            for row in padded.chunks_exact(stride) {
                pipe.write_all(&row[..w * 4]).unwrap();
            }
        }
        let reference = child.wait_with_output().unwrap();
        assert!(reference.status.success());
        assert_eq!(reference.stdout.len(), profile.nv12_bytes());
        let mut frame = Frame::new(Source {
            kind: SourceKind::Display,
            width: w as u32,
            height: h as u32,
            scale: 1.0,
        })
        .unwrap();
        frame
            .accept(SampleTime::new(1, 30, 0).unwrap(), |dst| {
                copy_rows(dst, w, h, stride, padded.len(), |i, n| &padded[i..i + n])
            })
            .unwrap();
        let mut compare = |_: SampleTime, _: Instant, actual: &[u8]| {
            assert_eq!(actual.len(), reference.stdout.len());
            let max = actual
                .iter()
                .zip(&reference.stdout)
                .map(|(a, b)| a.abs_diff(*b))
                .max()
                .unwrap();
            eprintln!(
                "{} NV12 samples {}, peak difference {max}",
                profile.name(),
                actual.len()
            );
            assert!(max <= 1);
            Ok(())
        };
        let mut driver = Converter::new(profile, &mut compare);
        driver.deliver(&mut frame).unwrap();
        assert_eq!(driver.finish(1).unwrap().copied_bytes, (w * h * 4) as u64);
    }
}

#[test]
fn video_and_playback_share_the_host_clock_and_rounding() {
    use super::{
        SourceKind,
        handoff::{Batch, host_position},
    };
    let source = Source {
        width: 1,
        height: 1,
        kind: SourceKind::Window,
        scale: 1.0,
    };
    let mut frame = Frame::new(source).unwrap();
    let stream = SampleTime::new(-300, 600, 7).unwrap();
    frame
        .accept(stream, |buf| {
            buf.fill(255);
            Ok(())
        })
        .unwrap();
    assert!(
        frame
            .map_time(|_| Err(io::Error::other("clock lost")))
            .is_err()
    );
    let host = |time: SampleTime| {
        assert_eq!(time.pts.ticks, -300);
        assert_eq!(time.epoch, 7);
        SampleTime::new(1_000_020_833, 1_000_000_000, 0)
    };
    frame.map_time(host).unwrap();
    let mut video = None;
    let mut consume = |time: SampleTime, _: Instant, _: &[u8]| {
        video = Some(host_position(time)?);
        Ok(())
    };
    Converter::new(RecordingProfile::Hd30, &mut consume)
        .deliver(&mut frame)
        .unwrap();
    assert_eq!(video, Some(48_000));
    let mut batch = Batch::new();
    batch.playback(stream, &[[0.1; 2]]).unwrap();
    batch
        .microphone(SampleTime::new(48_000, 48_000, 0).unwrap(), &[0.1])
        .unwrap();
    let mut audio = vec![];
    batch
        .drain(host, &mut |_, time, _| {
            audio.push(time);
            Ok(())
        })
        .unwrap();
    assert_eq!(audio, [48_000, 48_000]);
    assert!(host_position(stream).is_err());
}
