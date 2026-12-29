//! Playback guidance for published Linux files without AAC decoder history.
use super::{Control, Ordering};
use studio_platform::linux_codecs::{AAC_DELAY, AAC_FRAMES};

const WINDOW: u64 = 128;

impl Control {
    /// Inspect the interrupted prefix only. Keep the combined video clock
    /// separate from the last file's local AAC sample positions.
    pub fn linux_aac_tail_advice(&self) -> Option<String> {
        let submitted = u64::from(self.frames()) * u64::from(self.mode().ticks_per_frame());
        if self.linux_aac_edits() || self.published_submission_frames()? >= submitted {
            return None;
        }
        let progress = self.0.publication.get()?;
        let video = progress.published_video_ticks();
        let tail = progress.published_audio_ticks()?.checked_sub(video)?;
        if !(1..AAC_FRAMES as u64).contains(&tail) {
            return None;
        }
        let last = progress.published_audio_span(video.checked_sub(1)?..video)?;
        let end = last.end.checked_add(tail)?;
        if last.last.get() != progress.completed_segments()
            || !end.is_multiple_of(AAC_FRAMES as u64)
        {
            return None;
        }
        Some(format!(
            "Published AAC extends {tail} stereo frames beyond the combined video duration. \
             Before sharing, review audio frames {}..{end} of {:05}.mp4 (48000 Hz, end excluded).",
            last.end, last.last
        ))
    }

    /// After the worker joins, identify the first AAC packet of a later
    /// segment overlapping the 128 frames after the longest shared loss.
    /// This uses input coverage and file ownership, never inferred PCM levels.
    pub fn linux_aac_restart_advice(&self) -> Option<String> {
        if self.linux_aac_edits() {
            return None;
        }
        let gap = self.longest_shared_gap()?;
        let preroll = self.0.mix_preroll.load(Ordering::Relaxed);
        if gap.start < preroll
            || gap.end - gap.start > self.both_missing_frames()
            || gap.end.checked_add(WINDOW)? > self.0.mixed_frames.load(Ordering::Relaxed)
        {
            return None;
        }
        // The black lead is paired with VisualOn delay exactly once. File
        // boundaries are taken from the writer, not the requested duration.
        let start = (gap.end - preroll).checked_add(AAC_DELAY as u64)?;
        let span = self
            .0
            .publication
            .get()?
            .published_audio_span(start..start.checked_add(WINDOW)?)?;
        if span.frames != WINDOW || span.last.get() == 1 {
            return None;
        }
        let local = if span.first == span.last {
            span.start
        } else {
            0
        };
        if local >= AAC_FRAMES as u64 {
            return None;
        }
        Some(format!(
            "The first AAC packet of {:05}.mp4 overlaps the 128 frames after the longest gap in both inputs. \
             Playing this file alone may mute part of that interval. For future recordings, consider --aac-edits if your player supports MP4 edit lists.",
            span.last
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::num::NonZeroU32;
    use studio_core::recording::{RecordingMode, RecordingSession};
    use studio_media::codec::Track;

    #[test]
    fn restart_advice_requires_indexed_post_gap_frames_in_a_later_file() {
        let root = tempfile::tempdir().unwrap();
        for mode in [RecordingMode::Hd30, RecordingMode::Hd60] {
            let control = Control::linux_recording_with_trace(mode, None, None, false);
            let path = root.path().join(mode.name());
            let mut writer = RecordingSession::with_profile(&path, NonZeroU32::MIN, mode).unwrap();
            control.track_publication(writer.progress()).unwrap();
            writer
                .header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
                .unwrap();
            let mut pts = 0;
            let step = i64::from(mode.ticks_per_frame());
            let count = mode.fps() * 2 + 3;
            for slot in 0..count {
                let video = i64::from(slot) * step;
                writer
                    .push(Track::Video, video, vec![0, 0, 1, 0x65, 1])
                    .unwrap();
                while pts < video + step {
                    writer.push(Track::Audio, pts, vec![1]).unwrap();
                    pts += AAC_FRAMES as i64;
                }
            }
            let check = |end: u64, mixed: u64| {
                Control::publish_gap(&control.0.longest_shared_gap, Some(end - WINDOW), 0, WINDOW);
                control.0.mixed_frames.store(mixed, Ordering::Relaxed);
                control.linux_aac_restart_advice()
            };
            let second = 48_128 - AAC_DELAY as u64;
            let third = 96_256 - AAC_DELAY as u64;
            control.0.both_missing.store(WINDOW, Ordering::Relaxed);
            assert!(control.linux_aac_tail_advice().is_none());
            control.submitted(count - mode.fps() / 30);
            assert_eq!(
                control.linux_aac_tail_advice().as_deref(),
                Some(
                    "Published AAC extends 256 stereo frames beyond the combined video duration. Before sharing, review audio frames 47872..48128 of 00002.mp4 (48000 Hz, end excluded)."
                )
            );
            assert!(control.next_attempt().linux_aac_tail_advice().is_none());
            assert_eq!(control.completed_segments(), 2);
            assert_eq!(check(third, third + WINDOW), None);
            assert_eq!(writer.finish(count).unwrap(), 3);
            assert_eq!(control.linux_aac_tail_advice(), None);
            assert_eq!(check(1024, 2048), None);
            assert_eq!(check(second - WINDOW, second), None);
            assert_eq!(check(second, second + WINDOW - 1), None);
            for end in [
                second - WINDOW + 1,
                46_474,
                second,
                46_592,
                46_804,
                second + 1023,
            ] {
                let note = check(end, end + WINDOW).unwrap();
                assert!(note.contains("00002.mp4") && note.contains("--aac-edits"));
            }
            assert_eq!(check(second + 1024, second + 2048), None);
            assert!(check(third, third + WINDOW).unwrap().contains("00003.mp4"));
            let edited = Control::linux_recording_with_trace(mode, None, None, false)
                .with_linux_aac_edits()
                .unwrap();
            // Use the same index to isolate suppression when history is enabled.
            edited
                .track_publication(control.0.publication.get().unwrap().clone())
                .unwrap();
            edited.add_both_missing(128, 0, second - WINDOW..second);
            edited
                .0
                .mixed_frames
                .store(second + WINDOW, Ordering::Relaxed);
            assert_eq!(edited.linux_aac_restart_advice(), None);
            control.set_mix_preroll(1500);
            assert!(check(second + 1500, second + 1500 + WINDOW).is_some());
            assert_eq!(control.next_attempt().linux_aac_restart_advice(), None);
        }
    }
}
