//! Bounded conversion from device time to a 30 or 60 fps output timeline.
use std::{collections::VecDeque, io, time::Duration};
use studio_core::audio::{FRAMES, MixBlock};
use studio_media::{Stereo, codec::RecordingMode};

#[cfg(any(windows, test))]
pub(crate) mod readback;

pub(crate) const MAX_LATENESS: Duration = Duration::from_millis(100);

pub(crate) fn deadline_error(
    profile: impl Into<RecordingMode>,
    hardware: Option<&'static str>,
    stage: crate::PlayoutDeadline,
    excess: Duration,
) -> io::Error {
    use crate::PlayoutDeadline::*;
    let profile = profile.into();
    let description = match stage {
        BeforePoll(slot) => format!(
            "Linux playout crossed the deadline before the final source poll at slot {slot}"
        ),
        AudioPoll(slot) => {
            format!("Linux playout crossed the deadline during audio polling at slot {slot}")
        }
        VideoProcessing(slot) => {
            format!("Linux playout crossed the deadline during video processing at slot {slot}")
        }
        SourcePoll => "Windows playout fell behind the audio clock while polling sources".into(),
        BeforeSubmission if cfg!(windows) => {
            "Windows playout fell behind the audio clock before encoder submission".into()
        }
        BeforeSubmission => {
            "Linux playout fell behind the audio clock before encoder submission".into()
        }
        EncoderQueue if cfg!(windows) => {
            "Windows software encoder queue full at playout deadline".into()
        }
        EncoderQueue if hardware.is_some() => {
            "Linux hardware encoder queue full at playout deadline".into()
        }
        EncoderQueue => "Linux software encoder queue full at playout deadline".into(),
    };
    let detail = format!(
        "{description}. {} {} missed the {} ms playout limit by {:.3} ms.",
        hardware.unwrap_or("Software"),
        profile.name(),
        MAX_LATENESS.as_millis(),
        excess.as_secs_f64() * 1000.0,
    );
    let cause = if hardware.is_some() {
        io::Error::new(io::ErrorKind::TimedOut, detail)
    } else {
        crate::recovery::load_error(profile, io::ErrorKind::TimedOut, detail)
    };
    io::Error::new(
        io::ErrorKind::TimedOut,
        crate::recovery::DeadlineFailure { stage, cause },
    )
}

#[cfg(any(windows, test))]
pub const STEP: usize = RecordingMode::Hd30.ticks_per_frame() as usize;

const PENDING: usize = 6;

/// Keep the first picture in each frame interval. Repeat the last picture
/// during brief gaps, without advancing to a future interval early.
pub struct Pictures<T> {
    mode: RecordingMode,
    pending: VecDeque<(u64, T)>,
    current: Option<(u64, T)>,
    last_slot: Option<u64>,
}

impl<T: Clone> Pictures<T> {
    #[cfg(any(windows, test))]
    pub fn new() -> Self {
        Self::for_mode(RecordingMode::default())
    }

    pub fn for_mode(mode: RecordingMode) -> Self {
        Self {
            mode,
            pending: VecDeque::with_capacity(PENDING),
            current: None,
            last_slot: None,
        }
    }

    pub fn offer(
        &mut self,
        next_slot: u64,
        elapsed: u64,
        convert: impl FnOnce() -> io::Result<T>,
    ) -> io::Result<()> {
        let slot = elapsed / u64::from(self.mode.ticks_per_frame());
        if self.last_slot.is_some_and(|last| slot <= last) {
            return Ok(());
        }
        if !self.can_accept(next_slot) {
            return Err(io::Error::other(
                "capture timestamps exceeded the playout queue",
            ));
        }
        self.pending.push_back((slot, convert()?));
        self.last_slot = Some(slot);
        Ok(())
    }

    /// Check before taking a new capture lease. Reclaim only pictures whose
    /// time has arrived, keeping the newest such picture for repetition.
    pub fn can_accept(&mut self, next_slot: u64) -> bool {
        if self.pending.len() == PENDING {
            self.select(next_slot);
        }
        self.pending.len() < PENDING
    }

    fn select(&mut self, slot: u64) {
        while self.pending.front().is_some_and(|(i, _)| *i <= slot) {
            self.current = self.pending.pop_front();
        }
    }

    pub fn take(&mut self, slot: u64) -> io::Result<T> {
        self.select(slot);
        match &self.current {
            Some((i, picture)) if *i <= slot && slot - *i < u64::from(self.mode.fps()) => {
                Ok(picture.clone())
            }
            Some((i, _)) if *i <= slot => Err(io::Error::new(
                io::ErrorKind::TimedOut,
                studio_platform::DeliveryStall::Screen,
            )),
            _ => Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "no recent capture frame",
            )),
        }
    }
}

pub struct Audio {
    next: u64,
    block: MixBlock,
    offset: usize,
}

impl Audio {
    pub fn new(first: u64) -> Self {
        Self {
            next: first,
            block: [[0.0; 2]; FRAMES],
            offset: FRAMES,
        }
    }

    #[cfg(any(windows, test))]
    pub fn read(
        &mut self,
        mix: impl FnMut(u64) -> io::Result<MixBlock>,
    ) -> io::Result<Box<[Stereo; STEP]>> {
        let mut out = Box::new([[0.0; 2]; STEP]);
        self.fill(&mut out[..], mix)?;
        Ok(out)
    }

    /// Mixer blocks that fill() will actually fetch, including the new
    /// lookahead but excluding any unconsumed samples from the previous fill.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn next_reads(&self, frames: usize) -> std::ops::Range<u64> {
        let blocks = frames.saturating_sub(FRAMES - self.offset).div_ceil(FRAMES);
        self.next..self.next.saturating_add((blocks * FRAMES) as u64)
    }

    /// Carry the unused tail of each mixer block into the next video interval.
    pub fn fill(
        &mut self,
        mut rest: &mut [Stereo],
        mut mix: impl FnMut(u64) -> io::Result<MixBlock>,
    ) -> io::Result<()> {
        while !rest.is_empty() {
            if self.offset == FRAMES {
                self.block = mix(self.next)?;
                self.next += FRAMES as u64;
                self.offset = 0;
            }
            let n = rest.len().min(FRAMES - self.offset);
            rest[..n].copy_from_slice(&self.block[self.offset..self.offset + n]);
            self.offset += n;
            rest = &mut rest[n..];
        }
        Ok(())
    }
}

#[test]
fn capture_time_handles_fast_slow_and_stalled_sources() {
    let mut pictures = Pictures::new();
    pictures.offer(0, 0, || Ok(1)).unwrap();
    pictures
        .offer(0, 800, || panic!("duplicate conversion"))
        .unwrap();
    pictures.offer(0, 3200, || Ok(2)).unwrap();
    assert_eq!(pictures.take(0).unwrap(), 1);
    assert_eq!(pictures.take(1).unwrap(), 1);
    assert_eq!(pictures.take(2).unwrap(), 2);
    assert!(pictures.take(32).is_err());
    for slot in 33..39 {
        pictures.offer(32, slot * 1600, || Ok(3)).unwrap();
    }
    assert!(pictures.offer(32, 39 * 1600, || Ok(4)).is_err());
}

#[test]
fn a_due_picture_does_not_consume_a_future_queue_position() {
    let mut pictures = Pictures::new();
    for slot in 0..=30 {
        // One ready picture followed by six future pictures.
        for incoming in slot..=slot + PENDING as u64 {
            pictures
                .offer(slot, incoming * STEP as u64, || Ok(incoming))
                .unwrap();
        }
        assert_eq!(pictures.pending.len(), PENDING);
        assert_eq!(pictures.take(slot).unwrap(), slot);
    }
}

#[test]
fn defer_the_seventh_future_lease_until_a_slot_is_due() {
    for mode in RecordingMode::ALL {
        let mut pictures = Pictures::for_mode(mode);
        let mut source = 0u64..;
        let step = u64::from(mode.ticks_per_frame());
        for slot in 0..3600 {
            while pictures.can_accept(slot) {
                let frame = source.next().unwrap();
                pictures.offer(slot, frame * step, || Ok(frame)).unwrap();
            }
            assert_eq!(pictures.pending.len(), PENDING);
            assert_eq!(source.start, slot + PENDING as u64 + 1);
            assert!(!pictures.can_accept(slot));
            assert_eq!(pictures.take(slot).unwrap(), slot);
        }
    }
}

#[test]
fn a_full_future_queue_cannot_displace_the_held_picture() {
    let mut pictures = Pictures::new();
    pictures.offer(0, 0, || Ok(0)).unwrap();
    assert_eq!(pictures.take(0).unwrap(), 0);
    for incoming in 2..=7 {
        pictures
            .offer(1, incoming * STEP as u64, || Ok(incoming))
            .unwrap();
    }
    let error = pictures
        .offer(1, 8 * STEP as u64, || panic!("no space"))
        .unwrap_err();
    assert!(error.to_string().contains("exceeded the playout queue"));
    assert_eq!(pictures.take(1).unwrap(), 0);
    pictures.offer(2, 8 * STEP as u64, || Ok(8)).unwrap();
    for slot in 2..=8 {
        assert_eq!(pictures.take(slot).unwrap(), slot);
    }
}

#[test]
fn mixer_blocks_survive_thirty_fps_boundaries() {
    let mut audio = Audio::new(5000);
    let mut next = 5000;
    for _ in 0..30 {
        let output = audio
            .read(|first| Ok(std::array::from_fn(|i| [(first + i as u64) as f32; 2])))
            .unwrap();
        for sample in output.iter() {
            assert_eq!(*sample, [next as f32; 2]);
            next += 1;
        }
    }
    assert_eq!(next, 53000);
}

#[test]
fn expired_picture_is_a_live_stall_only_after_real_delivery() {
    use studio_platform::DeliveryStall;
    let mut pictures = Pictures::new();
    let empty = pictures.take(0).unwrap_err();
    assert_eq!(DeliveryStall::from_error(&empty), None);
    pictures.offer(0, 0, || Ok(1)).unwrap();
    assert_eq!(pictures.take(0).unwrap(), 1);
    pictures.offer(29, 31 * STEP as u64, || Ok(2)).unwrap();
    assert_eq!(pictures.take(29).unwrap(), 1);
    let expired = pictures.take(30).unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&expired),
        Some(DeliveryStall::Screen)
    );
    assert_eq!(pictures.take(31).unwrap(), 2);
}

#[test]
fn sixty_fps_selects_the_first_picture_per_slot_and_expires_after_one_second() {
    let mut pictures = Pictures::for_mode(RecordingMode::Hd60);
    pictures.offer(0, 0, || Ok(1)).unwrap();
    pictures
        .offer(0, 799, || panic!("duplicate conversion"))
        .unwrap();
    pictures.offer(0, 800, || Ok(2)).unwrap();
    assert_eq!(pictures.take(0).unwrap(), 1);
    assert_eq!(pictures.take(1).unwrap(), 2);
    assert_eq!(pictures.take(60).unwrap(), 2);
    assert_eq!(
        pictures.take(61).unwrap_err().kind(),
        io::ErrorKind::TimedOut
    );
}

#[test]
fn sixty_fps_mixes_exactly_one_minute_without_losing_a_block_tail() {
    let mut audio = Audio::new(123);
    let mut next = 123;
    let mut samples = [[0.0; 2]; 800];
    for slot in 0..3600 {
        audio
            .fill(&mut samples, |first| {
                assert_eq!(first, next);
                next += FRAMES as u64;
                Ok(std::array::from_fn(|i| [(first + i as u64) as f32; 2]))
            })
            .unwrap();
        let start = 123 + slot * 800;
        for (i, sample) in samples.iter().enumerate() {
            assert_eq!(*sample, [(start + i) as f32; 2]);
        }
    }
    assert_eq!(next, 123 + 60 * 48000);
    assert_eq!(audio.offset, FRAMES);
}

#[test]
fn deadline_stage_survives_publication_but_not_cleanup_or_copied_text() {
    use crate::PlayoutDeadline::{self, *};
    use studio_core::recording::RecordingSession;
    let root = tempfile::tempdir().unwrap();
    let session = RecordingSession::new(&root.path().join("take")).unwrap();
    for stage in [
        BeforePoll(7),
        AudioPoll(141),
        VideoProcessing(3),
        SourcePoll,
        BeforeSubmission,
        EncoderQueue,
    ] {
        for hardware in [None, Some("vah264enc")] {
            let error = || {
                deadline_error(
                    RecordingMode::FullHd30,
                    hardware,
                    stage,
                    Duration::from_millis(15),
                )
            };
            let published = session.progress().failure(error());
            assert_eq!(PlayoutDeadline::from_error(&published), Some(stage));
            assert_eq!(
                crate::suggested_profile(&published).is_some(),
                hardware.is_none()
            );
            assert_eq!(crate::input_retry_hint(&published), None);
            let copy = io::Error::new(io::ErrorKind::TimedOut, published.to_string());
            assert_eq!(PlayoutDeadline::from_error(&copy), None);
            let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
                Err(error()),
                [Err(io::Error::other("cleanup failed"))],
            )
            .unwrap_err();
            assert_eq!(PlayoutDeadline::from_error(&cleanup), None);
        }
    }
}
