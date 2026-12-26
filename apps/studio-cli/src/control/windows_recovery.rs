//! Snapshot one interrupted Windows attempt before the next picker opens.
use super::Control;
use std::{io, num::NonZeroU32};
use studio_platform::DeliveryStall;

impl Control {
    /// The callback runs after capture cleanup and worker join. Use exact
    /// track ticks, since published milliseconds truncate fractional frames.
    pub fn windows_recovery_report(
        &self,
        error: &io::Error,
        total_seconds: u32,
        segment_seconds: NonZeroU32,
        remaining_seconds: u32,
        same_microphone: bool,
    ) -> Option<String> {
        let source = match DeliveryStall::from_error(error)? {
            DeliveryStall::Screen => "screen",
            DeliveryStall::Microphone => "microphone",
            // Idle WASAPI loopback is allowed and cannot trigger this retry.
            DeliveryStall::Playback => return None,
        };
        let submitted = self.frames();
        let fps = self.mode().fps();
        if fps != 30
            || submitted == 0
            || remaining_seconds == 0
            || total_seconds.checked_sub(submitted.div_ceil(fps))? != remaining_seconds
        {
            return None;
        }
        let ticks = self.0.publication.get()?.published_video_ticks();
        let step = u64::from(self.mode().ticks_per_frame());
        if !ticks.is_multiple_of(step) {
            return None;
        }
        let published = u32::try_from(ticks / step).ok()?;
        let unpublished = submitted.checked_sub(published)?;
        let profile = self.mode().name();
        let microphone = if same_microphone {
            "original"
        } else {
            "default"
        };
        Some(format!(
            "Windows recovery: source={source} profile={profile} total_seconds={total_seconds} segment_seconds={segment_seconds} submitted_frames={submitted} published_frames={published} unpublished_frames={unpublished} remaining_seconds={remaining_seconds} microphone={microphone}"
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_media::codec::Track;

    fn stall(source: DeliveryStall) -> io::Error {
        io::Error::new(io::ErrorKind::TimedOut, source)
    }

    #[test]
    fn windows_recovery_counts_only_published_pictures_but_charges_all_submissions() {
        for (submitted, published, source, label, fixed) in [
            (1, 0, DeliveryStall::Screen, "screen", false),
            (33, 30, DeliveryStall::Microphone, "microphone", true),
        ] {
            let root = tempfile::tempdir().unwrap();
            let control = Control::default();
            let error = crate::record_with_progress(
                &root.path().join("private"),
                NonZeroU32::MIN,
                &control,
                |mut session| {
                    session.header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])?;
                    let mut audio = 0;
                    for i in 0..submitted {
                        let pts = i64::from(i) * 1600;
                        session.push(Track::Video, pts, vec![0, 0, 1, 0x65, 1])?;
                        while audio < pts + 1600 {
                            session.push(Track::Audio, audio, vec![1])?;
                            audio += 1024;
                        }
                        control.submitted(i + 1);
                    }
                    Err::<(), _>(stall(source))
                },
            )
            .unwrap_err();
            let remaining = 5 - submitted.div_ceil(30);
            let row = control
                .windows_recovery_report(&error, 5, NonZeroU32::MIN, remaining, fixed)
                .unwrap();
            let microphone = if fixed { "original" } else { "default" };
            assert_eq!(
                row,
                format!(
                    "Windows recovery: source={label} profile=720p30 total_seconds=5 segment_seconds=1 submitted_frames={submitted} published_frames={published} unpublished_frames={} remaining_seconds={remaining} microphone={microphone}",
                    submitted - published
                )
            );
            assert!(
                control
                    .windows_recovery_report(&error, 5, NonZeroU32::MIN, remaining + 1, fixed)
                    .is_none()
            );
            assert!(
                control
                    .next_attempt()
                    .windows_recovery_report(&error, 5, NonZeroU32::MIN, remaining, fixed)
                    .is_none()
            );
        }
    }

    #[test]
    fn windows_recovery_excludes_cleanup_worker_and_untyped_errors() {
        let root = tempfile::tempdir().unwrap();
        let control = Control::default();
        let session =
            studio_core::recording::RecordingSession::new(&root.path().join("capture")).unwrap();
        control.track_publication(session.progress()).unwrap();
        control.submitted(31);
        let screen = || stall(DeliveryStall::Screen);
        let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
            Err(screen()),
            [Err(io::Error::other("failed to close"))],
        )
        .unwrap_err();
        let worker = crate::encoder_queue::windows_result(
            Err(screen()),
            Err(io::ErrorKind::StorageFull.into()),
        )
        .unwrap_err();
        for failure in [
            cleanup,
            worker,
            stall(DeliveryStall::Playback),
            io::Error::new(io::ErrorKind::TimedOut, screen().to_string()),
        ] {
            assert!(
                control
                    .windows_recovery_report(&failure, 5, NonZeroU32::MIN, 3, false)
                    .is_none()
            );
        }
        assert!(
            control
                .windows_recovery_report(&screen(), 2, NonZeroU32::MIN, 0, false)
                .is_none()
        );
    }
}
