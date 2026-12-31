//! A failure can leave the last part of the mix outside any published MP4.
//! Keep measured mix loss separate from its overlap with confirmed files.
use super::{Control, Ordering};
use std::{fmt::Write, ops::Range};
use studio_core::recording::PublishedAudioSpan;

/// Portion of the longest missing-input interval in confirmed MP4s.
/// Counts are 48 kHz stereo frames. File offsets require an indexed range.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct InputGapPublication {
    pub published_frames: u64,
    pub outside_frames: u64,
    pub span: Option<PublishedAudioSpan>,
}

// These frames were received. Never count zeros inserted by the mixer
// during the final gap, or claim more frames than the input supplied.
fn longer_zero_run(
    mixed: u64,
    missing: u64,
    tail: u64,
    [left, right]: [u16; 2],
) -> Option<Range<u64>> {
    let length = u64::from(left.max(right));
    if tail == 0
        || tail > missing
        || left == right
        || length > 2400
        || length > mixed.checked_sub(missing)?
    {
        return None;
    }
    let end = mixed - tail;
    Some(end - length..end)
}

pub fn incomplete_frames([system, mic]: [u64; 2], both: u64) -> Option<u64> {
    if both > mic {
        return None;
    }
    system.checked_sub(both)?.checked_add(mic)
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
fn restart_overlap(span: PublishedAudioSpan) -> u64 {
    // Only the part in a later file begins with a fresh decoder.
    if span.last.get() == 1 {
        return 0;
    }
    let start = if span.first == span.last { span.start } else { 0 };
    let packet = studio_platform::linux_codecs::AAC_FRAMES as u64;
    span.end.min(packet).saturating_sub(start)
}

impl Control {
    fn saved_counts(&self) -> Option<([u64; 2], u64)> {
        let (inputs, shared, _) = self.saved_counts_and_holes()?;
        Some((inputs, shared))
    }

    /// Simultaneous buffered holes in the confirmed video prefix, before gain.
    /// Outside picture history, require a single pure hole on each affected input.
    pub fn published_shared_buffer_holes(&self) -> Option<u64> {
        let (_, shared, [outside, ..]) = self.saved_counts_and_holes()?;
        let holes = self.shared_buffer_holes()?.checked_sub(outside)?;
        (holes <= shared).then_some(holes)
    }

    /// Buffered holes per input inside confirmed files, including shared holes
    /// in each total. Read after join, with the same cut as the shared count.
    pub fn published_input_buffer_holes(&self) -> Option<[u64; 2]> {
        let (missing, _, [_, system, mic]) = self.saved_counts_and_holes()?;
        let inputs = self.input_diagnostics()?;
        let saved = [
            inputs[0].gaps.holes.checked_sub(system)?,
            inputs[1].gaps.holes.checked_sub(mic)?,
        ];
        (saved[0] <= missing[0] && saved[1] <= missing[1]).then_some(saved)
    }

    fn saved_counts_and_holes(&self) -> Option<([u64; 2], u64, [u64; 3])> {
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        let saved = self.published_mix_range()?;
        let step = self.mode().ticks_per_frame();
        let [a, b] = self.missing_audio_frames();
        let total_shared = self.both_missing_frames();
        let [system, mic, both, holes, left, right] = {
            let guard = self.0.diagnostics.lock().ok()?;
            let data = guard.as_ref()?;
            data.intervals
                .outside(mixed, saved.clone(), step)
                .or_else(|| {
                    if a == 0 && b == 0 || data.shared_reads.holes.holes != total_shared {
                        return None;
                    }
                    for (input, count) in data.inputs.iter().zip([a, b]) {
                        let gaps = input.gaps;
                        if gaps.expired != 0 || gaps.underrun != 0 || gaps.holes != count {
                            return None;
                        }
                    }
                    data.intervals.outside_single_holes(
                        mixed,
                        saved.clone(),
                        self.longest_audio_gaps(),
                        [a, b],
                        total_shared,
                    )
                })?
        };
        let inputs = [a.checked_sub(system)?, b.checked_sub(mic)?];
        let shared = total_shared.checked_sub(both)?;
        (holes <= both
            && holes <= left.min(right)
            && left <= system
            && right <= mic
            && incomplete_frames(inputs, shared)? <= saved.end - saved.start)
            .then_some((inputs, shared, [holes, left, right]))
    }


    /// The host mixer can start before the first usable screen image.
    #[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
    pub(crate) fn set_mix_preroll(&self, frames: u64) {
        self.0.mix_preroll.store(frames, Ordering::Relaxed);
    }

    /// Location of the longest pre-gain input interruption in confirmed files.
    /// Read after worker join. A gap entirely in preroll or the uncommitted
    /// tail has no location, even if the final AAC packet contains padding.
    pub fn published_input_gap(&self) -> Option<PublishedAudioSpan> {
        self.input_gap_publication()?.span
    }

    /// Snapshot after worker join, including gaps entirely outside saved video.
    pub fn input_gap_publication(&self) -> Option<InputGapPublication> {
        self.gap_publication(self.longest_incomplete_gap()?)
    }

    /// Saved portion of the longer pre-gain zero run just before an
    /// ongoing loss, system first. Read after the worker has joined.
    pub fn pre_gap_zero_publications(&self) -> [Option<InputGapPublication>; 2] {
        let Some(inputs) = self.input_diagnostics() else {
            return [None; 2];
        };
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        let tails = self.current_audio_gaps();
        let totals = self.missing_audio_frames();
        std::array::from_fn(|i| {
            let zeros = inputs[i].before_gap_zeros?;
            let range = longer_zero_run(mixed, totals[i], tails[i], zeros)?;
            self.gap_publication(range)
        })
    }

    /// Locate only the confirming window after the longest recovered wait.
    /// This is an interval of valid input, even when the PCM is silent.
    pub(crate) fn append_stable_return(&self, report: &mut String, first: u64, mixed: u64) {
        let Some(end) = first.checked_add(studio_core::audio::FRAMES as u64) else {
            return;
        };
        if end <= mixed
            && let Some(saved) = self.published_mix_range()
            && !saved.is_empty()
            && saved.end <= mixed
            && let Some(window) = self.gap_publication(first..end)
        {
            append_publication(
                report,
                "Stable 10 ms after longest recovered wait",
                "Saved return at 48 kHz",
                window,
            );
            #[cfg(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))]
            if !self.linux_aac_edits()
                && let Some(span) = window.span
            {
                let overlap = restart_overlap(span);
                if overlap > 0 {
                    write!(
                        report,
                        "\nStandalone AAC playback  ·  The first packet of {:05}.mp4 covers {overlap}/480 stable return frames. Compare continuous playback with opening this file alone. The start may sound quieter.",
                        span.last
                    )
                    .unwrap();
                }
            }
        }
    }

    // The bounded file index can run out before the recording ends. Keep
    // the exact overlap even if the local positions cannot be recovered.
    fn gap_publication(&self, gap: Range<u64>) -> Option<InputGapPublication> {
        let progress = self.0.publication.get()?;
        let preroll = self.0.mix_preroll.load(Ordering::Relaxed);
        let mode = self.mode();
        let lead = u64::from(crate::recording_lead_frames(mode) * mode.ticks_per_frame());
        let start = gap.start.saturating_sub(preroll) + lead;
        let end = (gap.end.saturating_sub(preroll) + lead).min(progress.published_video_ticks());
        let published_frames = end.saturating_sub(start);
        Some(InputGapPublication {
            published_frames,
            outside_frames: gap.end - gap.start - published_frames,
            span: progress.published_audio_span(start..end),
        })
    }

    /// Read after a failed recording worker has joined. Exclude preview,
    /// preflight and clean input coverage, even when the user muted an input.
    pub fn interrupted_mix(&self) -> Option<String> {
        if self.frames() == 0 || self.waiting() {
            return None;
        }
        let [system, mic] = self.missing_audio_frames();
        if system == 0 && mic == 0 {
            return None;
        }
        let [system_gap, mic_gap] = self.longest_audio_gaps();
        let mut message =
            String::from("Interrupted mix (48 kHz, before volume). May include unsaved audio.");
        append(&mut message, "System", system, system_gap);
        append(&mut message, "Microphone", mic, mic_gap);
        append(
            &mut message,
            "Both inputs",
            self.both_missing_frames(),
            self.longest_shared_gap(),
        );
        if let Some(inputs) = self.input_diagnostics() {
            for ((name, missing), input) in [("System", system), ("Microphone", mic)]
                .into_iter()
                .zip(inputs)
            {
                if missing == 0 {
                    continue;
                }
                let gaps = input.gaps;
                let late = input.late.total();
                // An incomplete read must not attribute loss to the wrong class.
                if gaps.expired + gaps.holes + gaps.underrun == missing && late <= gaps.underrun {
                    write!(message, "\n{name} loss in frames: expired {}, holes {}, underrun {} ({} arrived late)",
                        gaps.expired, gaps.holes, gaps.underrun, late).unwrap();
                }
            }
        }
        // Keep exact mix positions independent of rounded UI times and the
        // publication count. A rejected slot can already have consumed PCM.
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        let preroll = self.0.mix_preroll.load(Ordering::Relaxed);
        let both = self.both_missing_frames();
        if let Some(gap) = self.longest_incomplete_gap()
            && both <= system.min(mic)
            && let Some(affected) = (system - both).checked_add(mic)
            && affected <= mixed
            && preroll < mixed
            && gap.end <= mixed
            && gap.end - gap.start <= affected
        {
            write!(message,
                "\nInterrupted input coverage: {mixed} mixed, {preroll} preroll, {affected} incomplete, longest {} from {} at 48000 Hz",
                gap.end - gap.start, gap.start).unwrap();
            if let Some(publication) = self.gap_publication(gap) {
                append_publication(
                    &mut message,
                    "Longest input gap",
                    "Published gap range",
                    publication,
                );
            }
        }
        // A shorter final run need not coincide with the longest interruption.
        let tail = self.current_audio_gaps();
        if append_ending_loss(&mut message, tail, [system, mic]) {
            for (length, label, range) in [
                (tail[0], "System ending gap", "System ending range"),
                (tail[1], "Microphone ending gap", "Microphone ending range"),
            ] {
                if length > 0
                    && let Some(start) = mixed.checked_sub(length)
                    && let Some(publication) = self.gap_publication(start..mixed)
                {
                    append_publication(&mut message, label, range, publication);
                }
            }
        }
        if let Some((inputs, shared)) = self.saved_counts() {
            for (label, total, saved) in [
                ("System input loss", system, inputs[0]),
                ("Microphone input loss", mic, inputs[1]),
                ("Simultaneous input loss", both, shared),
            ] {
                if total != 0 {
                    write!(message, "\n{label} (stereo frames): {saved} in published MP4s, {} outside", total-saved).unwrap();
                }
            }
        }
        if let Some(inputs) = self.input_diagnostics() {
            let saved = self.published_input_buffer_holes();
            for (i, (name, missing)) in [("System", system), ("Microphone", mic)].into_iter().enumerate() {
                let holes = inputs[i].gaps.holes;
                if !(1..=missing).contains(&holes) {
                    continue;
                }
                write!(message, "\n{name} buffer gaps (stereo frames): ").unwrap();
                if let Some(count) = saved.map(|pair| pair[i]) {
                    write!(message, "{count} in published MP4s, {} outside", holes - count).unwrap();
                } else {
                    write!(message, "{holes} measured, saved amount unknown").unwrap();
                }
            }
        }
        if let Some(summary) = self.shared_read_summary() {
            write!(message, "\n{summary}").unwrap();
        }
        if let Some(holes) = self.shared_buffer_holes()
            && (1..=both).contains(&holes)
            && both <= system.min(mic)
        {
            message.push_str("\nSimultaneous buffer gaps (stereo frames): ");
            if let Some(saved) = self.published_shared_buffer_holes() {
                write!(message, "{saved} in published MP4s, {} outside", holes - saved).unwrap();
            } else {
                write!(message, "{holes} measured, saved amount unknown").unwrap();
            }
        }
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        if matches!(
            self.encoder(),
            Some(super::RecordingEncoder::OpenH264 { .. } | super::RecordingEncoder::LinuxHardware { .. })
        ) && !self.linux_aac_edits()
            && let Some(span) = self.published_input_gap()
        {
            let overlap = restart_overlap(span);
            if overlap > 0 {
                write!(
                    message,
                    "\nAAC at input gap  ·  The first packet of {:05}.mp4 overlaps {overlap} frames of the longest input gap. Opening this file alone may change sound levels. Compare with continuous playback.",
                    span.last
                )
                .unwrap();
            }
        }
        Some(message)
    }
}

fn append_publication(
    message: &mut String,
    label: &str,
    range: &str,
    publication: InputGapPublication,
) {
    write!(
        message,
        "\n{label} (stereo frames): {} in published MP4s, {} outside",
        publication.published_frames, publication.outside_frames
    )
    .unwrap();
    if let Some(span) = publication.span {
        write!(
            message,
            "\n{range}: {:05}.mp4 frame {} to {:05}.mp4 frame {} (end excluded)",
            span.first, span.start, span.last, span.end
        )
        .unwrap();
    }
}

// Timestamp jumps require a subsequent packet. The mixer can still
// measure an uninterrupted run of missing samples after the final packet.
fn append_ending_loss(report: &mut String, tail: [u64; 2], totals: [u64; 2]) -> bool {
    if tail == [0; 2] || tail.iter().zip(totals).any(|(&n, total)| n > total) {
        return false;
    }
    let [system, mic] = tail.map(|n| {
        let unit = if n == 1 { "frame" } else { "frames" };
        format!("{n} {unit} ({} ms)", n.div_ceil(48))
    });
    write!(
        report,
        "\nMissing through end of mix  ·  System audio {system}, microphone {mic}\n\
         These consecutive frames are included in the totals. Timestamp gaps require a later packet."
    )
    .unwrap();
    true
}

fn append(message: &mut String, name: &str, missing: u64, gap: Option<Range<u64>>) {
    if missing == 0 {
        return;
    }
    write!(
        message,
        "\n{name} missing {missing} {} ({} ms)",
        if missing == 1 { "frame" } else { "frames" },
        missing.div_ceil(48)
    )
    .unwrap();
    if let Some(gap) = gap
        && let Some(length) = gap.end.checked_sub(gap.start)
        && (1..=missing).contains(&length)
    {
        let ms = gap.start / 48;
        write!(
            message,
            ", longest {} ms at {:02}:{:02}:{:02}.{:03}",
            length.div_ceil(48),
            ms / 3_600_000,
            ms / 60_000 % 60,
            ms / 1000 % 60,
            ms % 1000,
        )
        .unwrap();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::audio::{FRAMES, GapStats};

    #[test]
    fn trailing_loss_counts_only_the_final_run_on_each_input() {
        let mut text = String::new();
        append_ending_loss(&mut text, [0, 0], [56, 44_518]);
        append_ending_loss(&mut text, [57, 1], [56, 44_518]);
        assert!(text.is_empty());
        append_ending_loss(&mut text, [49, 44_518], [56, 44_518]);
        assert!(text.contains("System audio 49 frames (2 ms), microphone 44518 frames (928 ms)"));
        text.clear();
        append_ending_loss(&mut text, [0, 480], [9_600, 1_920]);
        assert!(text.contains("System audio 0 frames (0 ms), microphone 480 frames (10 ms)"));
        assert!(text.contains("Timestamp gaps require a later packet"));
        text.clear();
        append_ending_loss(&mut text, [1, 0], [1, 0]);
        assert!(text.contains("System audio 1 frame (1 ms)"));
    }

    #[test]
    fn longer_zero_run_excludes_missing_and_inconsistent_frames() {
        assert_eq!(
            longer_zero_run(5400, 3000, 2880, [2400, 1]),
            Some(120..2520)
        );
        assert_eq!(
            longer_zero_run(5400, 3000, 2880, [0, 480]),
            Some(2040..2520)
        );
        for (missing, tail, zeros) in [
            (3000, 0, [480, 0]),
            (3000, 3001, [480, 0]),
            (3000, 3000, [480, 480]),
            (3001, 2880, [2400, 0]),
            (5401, 1, [1, 0]),
            (100, 100, [2401, 0]),
        ] {
            assert_eq!(longer_zero_run(5400, missing, tail, zeros), None);
        }
        assert_eq!(Control::default().pre_gap_zero_publications(), [None; 2]);
    }

    fn loss(control: &Control, index: usize, start: u64, length: usize) {
        control.audio_coverage(
            index,
            FRAMES - length,
            9000,
            &GapStats {
                longest_start: Some(9000 + start),
                longest_frames: length as u64,
                ..Default::default()
            },
        );
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    #[test]
    fn aac_restart_uses_only_the_final_files_first_packet() {
        use std::num::NonZeroU32;
        let span = |first, start, last, end| PublishedAudioSpan {
            first: NonZeroU32::new(first).unwrap(),
            last: NonZeroU32::new(last).unwrap(),
            start,
            end,
            frames: if first == last { end - start } else { 48128 - start + end },
        };
        assert_eq!(restart_overlap(span(1, 0, 1, 100)), 0);
        assert_eq!(restart_overlap(span(1, 47999, 2, 500)), 500);
        assert_eq!(restart_overlap(span(1, 47999, 2, 2000)), 1024);
        assert_eq!(restart_overlap(span(2, 1023, 2, 1100)), 1);
        assert_eq!(restart_overlap(span(2, 1024, 2, 1100)), 0);
    }

    #[test]
    fn interrupted_report_tracks_the_actual_published_part_of_the_gap() {
        use std::num::NonZeroU32;
        use studio_core::recording::RecordingSession;
        use studio_media::codec::Track;

        let root = tempfile::tempdir().unwrap();
        let control = Control::default();
        let mut session =
            RecordingSession::segmented(&root.path().join("take"), NonZeroU32::MIN).unwrap();
        let lead = if cfg!(target_os = "linux") { 1600 } else { 0 };
        let start = 47_900 - lead;
        control.submitted(33);
        loss(&control, 1, start, 480);
        control.0.mixed_frames.store(52_800, Ordering::Relaxed);
        Control::publish_gap(&control.0.longest_incomplete, Some(start), 0, 480);
        let report = || control.interrupted_mix().unwrap();
        assert!(!report().contains("Longest input gap"));
        control.track_publication(session.progress()).unwrap();
        assert!(report().ends_with("0 in published MP4s, 480 outside"));

        session
            .header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
            .unwrap();
        let mut audio = 0;
        for i in 0..33 {
            let pts = i * 1600;
            session
                .push(Track::Video, pts, vec![0, 0, 1, 0x65, 1])
                .unwrap();
            while audio < pts + 1600 {
                session.push(Track::Audio, audio, vec![1]).unwrap();
                audio += 1024;
            }
        }
        // Before the second publication neither the first AAC packet's
        // overhang nor the partial successor counts towards saved time.
        assert!(report().ends_with(
            "100 in published MP4s, 380 outside\n\
            Published gap range: 00001.mp4 frame 47900 to 00001.mp4 frame 48000 (end excluded)"
        ));
        // The microphone stops first, then playback stops 40 frames
        // before the end. Only the microphone loss reaches the first file.
        let ending = Control::default();
        ending.submitted(30);
        ending.track_publication(session.progress()).unwrap();
        ending.0.mixed_frames.store(start + 480, Ordering::Relaxed);
        loss(&ending, 1, start, 480);
        loss(&ending, 0, start + 440, 40);
        ending.add_both_missing(40, 0, start + 440..start + 480);
        Control::publish_gap(&ending.0.longest_incomplete, Some(start), 0, 480);
        ending.0.current_gap[1].store(480, Ordering::Relaxed);
        ending.0.current_gap[0].store(40, Ordering::Relaxed);
        let tails = || ending.interrupted_mix().unwrap();
        assert!(tails().ends_with(
            "System ending gap (stereo frames): 0 in published MP4s, 40 outside\n\
             Microphone ending gap (stereo frames): 100 in published MP4s, 380 outside\n\
             Microphone ending range: 00001.mp4 frame 47900 to 00001.mp4 frame 48000 (end excluded)"
        ));
        assert_eq!(session.finish(33).unwrap(), 2);
        assert!(tails().ends_with(
            "System ending gap (stereo frames): 40 in published MP4s, 0 outside\n\
             System ending range: 00002.mp4 frame 212 to 00002.mp4 frame 252 (end excluded)\n\
             Microphone ending gap (stereo frames): 480 in published MP4s, 0 outside\n\
             Microphone ending range: 00001.mp4 frame 47900 to 00002.mp4 frame 252 (end excluded)"
        ));
        ending.set_mix_preroll(start + 120);
        assert!(tails().ends_with(&format!(
            "Microphone ending gap (stereo frames): 360 in published MP4s, 120 outside\n\
             Microphone ending range: 00001.mp4 frame {lead} to 00001.mp4 frame {} (end excluded)",
            lead + 360
        )));
        assert!(report().ends_with(
            "480 in published MP4s, 0 outside\n\
            Published gap range: 00001.mp4 frame 47900 to 00002.mp4 frame 252 (end excluded)"
        ));
        control.set_mix_preroll(start + 120);
        assert!(report().ends_with(&format!(
            "360 in published MP4s, 120 outside\n\
            Published gap range: 00001.mp4 frame {lead} to 00001.mp4 frame {} (end excluded)",
            lead + 360
        )));
        control.set_mix_preroll(start + 480);
        assert!(report().ends_with("0 in published MP4s, 480 outside"));
    }

    #[test]
    fn preview_history_and_retry_attempts_do_not_cross_recordings() {
        let control = Control::with_preview();
        loss(&control, 0, 0, 48);
        assert!(control.interrupted_mix().is_none());
        control.start();
        assert!(control.interrupted_mix().is_none());
        control.reset_audio();
        control.submitted(1);
        control.set_volume([0; 2]);
        assert!(control.interrupted_mix().is_none());
        loss(&control, 1, 0, 1);
        let message = control.interrupted_mix().unwrap();
        assert!(message.contains("Microphone missing 1 frame (1 ms)"));
        assert!(!message.contains("System") && !message.contains("Both inputs"));
        let retry = control.next_attempt();
        retry.submitted(1);
        assert!(retry.interrupted_mix().is_none());
        assert_eq!(control.interrupted_mix().unwrap(), message);
    }

    #[test]
    fn independent_totals_and_overlap_keep_their_own_mix_offsets() {
        let control = Control::default();
        control.submitted(120_000);
        loss(&control, 0, 178_709_279, 49);
        loss(&control, 1, 178_709_280, 96);
        control.add_both_missing(48, 9000, 178_718_280..178_718_328);
        assert_eq!(
            control.interrupted_mix().unwrap(),
            "Interrupted mix (48 kHz, before volume). May include unsaved audio.\n\
             System missing 49 frames (2 ms), longest 2 ms at 01:02:03.109\n\
             Microphone missing 96 frames (2 ms), longest 2 ms at 01:02:03.110\n\
             Both inputs missing 48 frames (1 ms), longest 1 ms at 01:02:03.110"
        );
    }

    #[test]
    fn unavailable_offset_keeps_measured_frames_without_an_invented_time() {
        let control = Control::default();
        control.submitted(1);
        loss(&control, 0, u64::from(u32::MAX) + 1, 480);
        let message = control.interrupted_mix().unwrap();
        assert!(message.ends_with("System missing 480 frames (10 ms)"));
    }
}
