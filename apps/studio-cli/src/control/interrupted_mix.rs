//! A failure can leave the last part of the mix outside any published MP4.
//! Keep measured mix loss separate from its overlap with confirmed files.
use super::{Control, Ordering};
use std::{
    fmt::Write,
    ops::{Range, RangeInclusive},
};
use studio_core::recording::PublishedAudioSpan;

/// Portion of the longest missing-input interval in confirmed MP4s.
/// Counts are 48 kHz stereo frames. File offsets require an indexed range.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct InputGapPublication {
    pub published_frames: u64,
    pub outside_frames: u64,
    pub span: Option<PublishedAudioSpan>,
}

/// Number of mixed stereo frames missing one or both inputs. Shared frames
/// contribute only once and must belong to both endpoint counts.
pub fn incomplete_frames([system, mic]: [u64; 2], both: u64) -> Option<u64> {
    if both > mic {
        return None;
    }
    system.checked_sub(both)?.checked_add(mic)
}

impl Control {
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

    // The bounded file index can run out before the recording ends. Keep
    // the exact overlap even if the local positions cannot be recovered.
    fn gap_publication(&self, gap: Range<u64>) -> Option<InputGapPublication> {
        let progress = self.0.publication.get()?;
        let preroll = self.0.mix_preroll.load(Ordering::Relaxed);
        let mode = self.mode();
        let lead =
            u64::from(crate::recording_lead_frames(mode, self.encoder()) * mode.ticks_per_frame());
        let start = gap.start.saturating_sub(preroll) + lead;
        let end = (gap.end.saturating_sub(preroll) + lead).min(progress.published_video_ticks());
        let published_frames = end.saturating_sub(start);
        Some(InputGapPublication {
            published_frames,
            outside_frames: gap.end - gap.start - published_frames,
            span: progress.published_audio_span(start..end),
        })
    }

    /// Bounds on stereo frames missing at least one input within the published
    /// video. Read after join. Only equal endpoints establish an exact count.
    pub fn published_incomplete_frames(&self) -> Option<RangeInclusive<u64>> {
        let total = incomplete_frames(self.missing_audio_frames(), self.both_missing_frames())?;
        publication_bounds(
            self.0.mixed_frames.load(Ordering::Relaxed),
            self.published_mix_range()?,
            total,
            self.longest_incomplete_gap(),
            self.current_incomplete_frames(),
        )
    }

    /// After join, report each affected input on the mix clock. Both
    /// totals include shared loss. Counts are independent of gain and mute.
    pub fn published_input_loss_report(&self) -> Option<String> {
        let totals = self.missing_audio_frames();
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        if totals == [0, 0] || incomplete_frames(totals, self.both_missing_frames())? > mixed {
            return None;
        }
        let saved = self.published_mix_range()?;
        let longest = self.longest_audio_gaps();
        let tails = self.current_audio_gaps();
        let mut inputs = std::array::from_fn(|i| {
            publication_bounds(
                mixed,
                saved.clone(),
                totals[i],
                longest[i].clone(),
                tails[i],
            )
        });
        if let [Some(system), Some(mic)] = &inputs
            && let Some(union) = self.published_incomplete_frames()
            && let Some(shared) = self.published_shared_frames()
        {
            inputs = refine_inputs([system, mic], union, shared)?.map(Some);
        }
        let mut report = String::new();
        for ((name, total), bounds) in ["System", "Microphone"].into_iter().zip(totals).zip(inputs)
        {
            // A compact longest-gap position may be unavailable on one input.
            let Some(bounds) = bounds.filter(|_| total > 0) else {
                continue;
            };
            if !report.is_empty() {
                report.push('\n');
            }
            write!(
                report,
                "{name} input loss (stereo frames): {}",
                publication_counts(total, bounds)
            )
            .unwrap();
        }
        (!report.is_empty()).then_some(report)
    }

    // The last shared run is the intersection of the two ending runs.
    fn published_shared_frames(&self) -> Option<RangeInclusive<u64>> {
        let total = self.both_missing_frames();
        let inputs = self.missing_audio_frames();
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        let tails = self.current_audio_gaps();
        if incomplete_frames(inputs, total)? > mixed
            || tails.into_iter().zip(inputs).any(|(n, limit)| n > limit)
        {
            return None;
        }
        publication_bounds(
            mixed,
            self.published_mix_range()?,
            total,
            self.longest_shared_gap(),
            tails[0].min(tails[1]),
        )
    }

    /// Simultaneous pre-gain loss only, after the worker joins.
    pub fn published_shared_loss_report(&self) -> Option<String> {
        let total = self.both_missing_frames();
        if total == 0 {
            return None;
        }
        let counts = publication_counts(total, self.published_shared_frames()?);
        Some(format!("Simultaneous input loss (stereo frames): {counts}"))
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
            && let Some(affected) = incomplete_frames([system, mic], both)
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
        if let Some(shared) = self.published_shared_loss_report() {
            write!(message, "\n{shared}").unwrap();
        }
        if let Some(inputs) = self.published_input_loss_report() {
            write!(message, "\n{inputs}").unwrap();
        }
        Some(message)
    }
}

// On the same published interval, system + microphone = union + shared.
// Use both original input ranges so the result is independent of their order.
fn refine_inputs(
    [system, mic]: [&RangeInclusive<u64>; 2],
    union: RangeInclusive<u64>,
    shared: RangeInclusive<u64>,
) -> Option<[RangeInclusive<u64>; 2]> {
    let low = union.start().checked_add(*shared.start())?;
    let high = union.end().checked_add(*shared.end())?;
    let refine = |input: &RangeInclusive<u64>, other: &RangeInclusive<u64>| {
        let min = (*input.start())
            .max(low.saturating_sub(*other.end()))
            .max(*shared.start());
        let max = (*input.end())
            .min(high.checked_sub(*other.start())?)
            .min(*union.end());
        (min <= max).then_some(min..=max)
    };
    Some([refine(system, mic)?, refine(mic, system)?])
}

fn publication_counts(total: u64, bounds: RangeInclusive<u64>) -> String {
    let (low, high) = bounds.into_inner();
    if low == high {
        format!("{low} in published MP4s, {} outside", total - low)
    } else {
        format!(
            "{low} to {high} in published MP4s, {} to {} outside (bounds)",
            total - high,
            total - low
        )
    }
}

#[cfg(test)]
// Chronological mixing leaves no simultaneous loss after the last observed
// run. Clip both ends of the published range to that earlier cutoff, where
// the last run becomes the tail even if one source subsequently recovered.
fn shared_bounds(
    mixed: u64,
    saved: Range<u64>,
    total: u64,
    longest: Option<Range<u64>>,
    tail: u64,
    latest: Option<Range<u64>>,
) -> Option<RangeInclusive<u64>> {
    let Some(last) = latest else {
        return publication_bounds(mixed, saved, total, longest, tail);
    };
    if last.is_empty() || last.end > mixed || saved.start > saved.end || saved.end > mixed {
        return None;
    }
    let length = last.end - last.start;
    if tail != (if last.end == mixed { length } else { 0 }) {
        return None;
    }
    let clipped = saved.start.min(last.end)..saved.end.min(last.end);
    publication_bounds(last.end, clipped, total, longest, length)
}

// After join the longest and trailing runs are either identical or disjoint.
// Other gaps have no retained position. Bound their contribution using the
// remaining room inside and outside saved video, without a per-block trace.
fn publication_bounds(
    mixed: u64,
    saved: Range<u64>,
    total: u64,
    longest: Option<Range<u64>>,
    tail: u64,
) -> Option<RangeInclusive<u64>> {
    let length = saved.end.checked_sub(saved.start)?;
    if saved.end > mixed || total > mixed {
        return None;
    }
    let Some(gap) = longest else {
        return (total == 0 && tail == 0).then_some(0..=0);
    };
    let size = gap.end.checked_sub(gap.start)?;
    if size == 0 || gap.end > mixed || tail > size {
        return None;
    }
    let last = mixed - tail..mixed;
    let overlap = |span: &Range<u64>| {
        span.end
            .min(saved.end)
            .saturating_sub(span.start.max(saved.start))
    };
    let mut known = size;
    let mut inside = overlap(&gap);
    if gap != last {
        if gap.end >= last.start {
            return None;
        }
        known += tail;
        inside += overlap(&last);
    }
    let outside = known - inside;
    let min = inside.max(total.saturating_sub(mixed - length));
    let max = length.min(total.checked_sub(outside)?);
    (min <= max).then_some(min..=max)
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
    fn published_bounds_include_every_short_loss_pattern_and_video_cut() {
        for mask in 0..=u8::MAX {
            let mut tail = 0;
            let mut longest = None;
            let mut peak = 0;
            let mut latest = None;
            let mut prefix = vec![0_u64];
            for frame in 0..8 {
                let missing = mask & (1 << frame) != 0;
                prefix.push(prefix.last().unwrap() + u64::from(missing));
                tail = if missing { tail + 1 } else { 0 };
                if missing {
                    latest = Some(frame + 1 - tail..frame + 1);
                }
                if tail > peak {
                    peak = tail;
                    longest = Some(frame + 1 - tail..frame + 1);
                }
            }
            for start in 0..=8 {
                for end in start..=8 {
                    let bounds =
                        publication_bounds(8, start..end, prefix[8], longest.clone(), tail)
                            .unwrap();
                    let exact = prefix[end as usize] - prefix[start as usize];
                    assert!(bounds.contains(&exact));
                    let refined = shared_bounds(
                        8,
                        start..end,
                        prefix[8],
                        longest.clone(),
                        tail,
                        latest.clone(),
                    )
                    .unwrap();
                    assert!(refined.contains(&exact));
                    assert!(bounds.contains(refined.start()) && bounds.contains(refined.end()));
                    if start == 0 && latest.as_ref().is_some_and(|gap| gap.end <= end) {
                        assert_eq!(refined, exact..=exact);
                    }
                }
            }
        }
    }

    #[test]
    fn recently_recovered_overlap_can_close_or_split_at_the_cut() {
        let bounds = |saved, latest| shared_bounds(100, saved, 25, Some(20..40), 0, latest);
        assert_eq!(bounds(0..60, None), Some(20..=25));
        assert_eq!(bounds(0..60, Some(50..55)), Some(25..=25));
        assert_eq!(bounds(0..60, Some(58..63)), Some(22..=22));
        assert_eq!(bounds(0..60, Some(70..75)), Some(20..=20));
        assert_eq!(bounds(60..90, Some(50..55)), Some(0..=0));
        assert_eq!(bounds(0..60, Some(95..100)), None);
        assert_eq!(bounds(0..60, Some(98..103)), None);
        assert_eq!(bounds(0..60, Some(30..35)), None);
        assert_eq!(bounds(0..101, Some(50..55)), None);
    }

    #[test]
    fn published_overlap_resolves_a_system_gap_hidden_by_the_microphone_tail() {
        // retry-overlap, 75,360 frames mixed and 46,400 presented.
        let union =
            publication_bounds(75_360, 0..46_400, 44_841, Some(31_031..75_360), 44_329).unwrap();
        let system = 6656..=7168;
        let mic = 15369..=15369;
        assert_eq!(
            refine_inputs([&system, &mic], union, 6656..=6656),
            Some([7168..=7168, mic.clone()])
        );
        assert_eq!(refine_inputs([&system, &mic], 15881..=15881, 0..=0), None);
    }

    #[test]
    fn refined_loss_contains_every_pair_of_six_frame_patterns_and_cut() {
        fn bounds(mask: u8, saved: Range<u64>) -> (RangeInclusive<u64>, RangeInclusive<u64>) {
            let mut tail = 0;
            let mut latest = None;
            let mut longest = None;
            let mut peak = 0;
            for frame in 0..6 {
                tail = if mask & (1 << frame) == 0 {
                    0
                } else {
                    tail + 1
                };
                if tail > 0 {
                    latest = Some(frame + 1 - tail..frame + 1);
                }
                if tail > peak {
                    peak = tail;
                    longest = Some(frame + 1 - tail..frame + 1);
                }
            }
            let total = u64::from(mask.count_ones());
            (
                publication_bounds(6, saved.clone(), total, longest.clone(), tail).unwrap(),
                shared_bounds(6, saved, total, longest, tail, latest).unwrap(),
            )
        }
        for start in 0..=6 {
            for end in start..=6 {
                let saved = ((1u8 << end) - 1) ^ ((1u8 << start) - 1);
                let (ranges, overlaps): (Vec<_>, Vec<_>) =
                    (0..64).map(|m| bounds(m, start..end)).unzip();
                for a in 0..64 {
                    for b in 0..64 {
                        let pair = refine_inputs(
                            [&ranges[a], &ranges[b]],
                            ranges[a | b].clone(),
                            overlaps[a & b].clone(),
                        )
                        .unwrap();
                        for (mask, range) in [a, b].into_iter().zip(pair) {
                            let actual = (mask as u8 & saved).count_ones();
                            assert!(range.contains(&u64::from(actual)));
                            assert!(
                                ranges[mask].contains(range.start())
                                    && ranges[mask].contains(range.end())
                            );
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn saved_loss_excludes_unpublished_tail_and_counts_distinct_runs_once() {
        assert_eq!(
            publication_bounds(78720, 0..46400, 48867, Some(33949..78720), 44771),
            Some(16547..=16547)
        );
        assert_eq!(
            publication_bounds(100, 20..90, 40, Some(10..40), 10),
            Some(20..=20)
        );
        assert_eq!(
            publication_bounds(100, 20..90, 47, Some(10..40), 10),
            Some(20..=27)
        );
        assert_eq!(publication_bounds(100, 0..101, 47, Some(10..40), 10), None);
        assert_eq!(publication_bounds(100, 0..90, 38, Some(10..40), 10), None);
        assert_eq!(publication_bounds(100, 0..90, 47, Some(70..95), 10), None);
        assert_eq!(publication_bounds(100, 0..90, 1, None, 0), None);
    }

    #[test]
    fn published_shared_loss_counts_only_the_intersection_at_the_cut() {
        // Private 720p30 take: the last 7,456 frames were absent from both
        // sources, but only 5,696 of them survived publication.
        assert_eq!(
            publication_bounds(65_760, 0..64_000, 13_600, Some(58_304..65_760), 7_456),
            Some(11_840..=11_840)
        );
        let control = Control::default();
        assert_eq!(control.published_shared_loss_report(), None);
        control.submitted(1);
        control.add_both_missing(30, 0, 20..50);
        assert_eq!(control.published_shared_loss_report(), None);
        loss(&control, 0, 20, 50);
        loss(&control, 1, 20, 40);
        control.0.mixed_frames.store(480, Ordering::Relaxed);
        // A submitted picture alone cannot establish publication.
        assert_eq!(control.published_shared_loss_report(), None);
    }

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

    #[test]
    fn input_loss_keeps_independent_evidence_and_stays_with_the_original_attempt() {
        let root = tempfile::tempdir().unwrap();
        let session = studio_core::recording::RecordingSession::segmented(
            &root.path().join("take"),
            std::num::NonZeroU32::MIN,
        )
        .unwrap();
        let control = Control::default();
        control.track_publication(session.progress()).unwrap();
        control.submitted(1);
        control.0.mixed_frames.store(480, Ordering::Relaxed);
        assert!(control.published_input_loss_report().is_none());
        loss(&control, 0, 10, 7);
        loss(&control, 1, 50, 12);
        control.set_volume([0; 2]);
        control.0.longest_gap[0].store(0, Ordering::Relaxed);
        let expected = "Microphone input loss (stereo frames): 0 in published MP4s, 12 outside";
        assert_eq!(
            control.published_input_loss_report().as_deref(),
            Some(expected)
        );
        assert!(
            control
                .next_attempt()
                .published_input_loss_report()
                .is_none()
        );
        assert_eq!(
            control.published_input_loss_report().as_deref(),
            Some(expected)
        );
        control.add_both_missing(8, 0, 50..58);
        assert!(control.published_input_loss_report().is_none());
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
        assert_eq!(control.published_incomplete_frames(), None);
        assert_eq!(control.published_input_loss_report(), None);
        control.track_publication(session.progress()).unwrap();
        assert_eq!(control.published_incomplete_frames(), Some(0..=0));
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
            Published gap range: 00001.mp4 frame 47900 to 00001.mp4 frame 48000 (end excluded)\n\
            Microphone input loss (stereo frames): 100 in published MP4s, 380 outside"
        ));
        assert_eq!(control.published_incomplete_frames(), Some(100..=100));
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
        let bounds = Control::default();
        bounds.submitted(33);
        bounds.track_publication(session.progress()).unwrap();
        // The lead picture contains no measured input.
        bounds
            .0
            .mixed_frames
            .store(52_800 - lead, Ordering::Relaxed);
        for i in 0..2 {
            loss(&bounds, i, 0, 7);
            loss(&bounds, i, start + 80, 40);
        }
        bounds.add_both_missing(47, 0, start + 80..start + 120);
        assert_eq!(
            bounds.published_shared_loss_report().as_deref(),
            Some(
                "Simultaneous input loss (stereo frames): 20 to 27 in published MP4s, 20 to 27 outside (bounds)"
            )
        );
        assert!(tails().ends_with(
            "System ending gap (stereo frames): 0 in published MP4s, 40 outside\n\
             Microphone ending gap (stereo frames): 100 in published MP4s, 380 outside\n\
             Microphone ending range: 00001.mp4 frame 47900 to 00001.mp4 frame 48000 (end excluded)\n\
             Simultaneous input loss (stereo frames): 0 in published MP4s, 40 outside\n\
             System input loss (stereo frames): 0 in published MP4s, 40 outside\n\
             Microphone input loss (stereo frames): 100 in published MP4s, 380 outside"
        ));
        assert_eq!(
            bounds.published_input_loss_report().as_deref(),
            Some(
                "System input loss (stereo frames): 20 to 27 in published MP4s, 20 to 27 outside (bounds)\n\
             Microphone input loss (stereo frames): 20 to 27 in published MP4s, 20 to 27 outside (bounds)"
            )
        );
        assert_eq!(session.finish(33).unwrap(), 2);
        assert_eq!(
            bounds.published_shared_loss_report().as_deref(),
            Some("Simultaneous input loss (stereo frames): 47 in published MP4s, 0 outside")
        );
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
            Published gap range: 00001.mp4 frame 47900 to 00002.mp4 frame 252 (end excluded)\n\
            Microphone input loss (stereo frames): 480 in published MP4s, 0 outside"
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
