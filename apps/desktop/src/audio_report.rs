//! Copy audio measurements independently of paths and error messages.
use super::{Desktop, Ui};
use std::fmt::Write;
use studio_core::audio::Clipping;

pub(super) fn audio_time(first: u64) -> String {
    let ms = first / 48;
    format!(
        "{:02}:{:02}:{:02}.{:03}",
        ms / 3_600_000,
        ms / 60_000 % 60,
        ms / 1000 % 60,
        ms % 1000
    )
}

use studio_recorder::incomplete_frames;
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_latency(report: &mut String, latency: studio_platform::linux::audio::AudioLatency) {
    write!(
        report,
        "\nPipeWire latency request  ·  {} frames per input at 48 kHz",
        latency as u32
    )
    .unwrap();
}

fn append_incomplete(report: &mut String, missing: [u64; 2], both: u64) -> Option<u64> {
    let total = incomplete_frames(missing, both)?;
    let [system, mic] = missing.map(|n| n - both);
    write!(
        report,
        "\nIncomplete mix  ·  {total} stereo frames ({} ms)  ·  Missing from system only {system}, microphone only {mic}, both {both}",
        total.div_ceil(48),
    ).unwrap();
    Some(total)
}

fn append_preview_shared_gap(report: &mut String, snapshot: &studio_recorder::PreviewLoss) {
    let Some(gap) = snapshot.longest_shared else {
        return;
    };
    let Some(length) = gap.end.checked_sub(gap.start) else {
        return;
    };
    if length == 0
        || length > snapshot.both
        || gap.end > snapshot.through
        || incomplete_frames(snapshot.missing, snapshot.both).is_none_or(|n| n > snapshot.through)
        || gap.inputs.iter().any(|row| {
            row.expired
                .checked_add(row.holes)
                .and_then(|n| n.checked_add(row.underrun))
                != Some(length)
        })
    {
        return;
    }
    write!(
        report,
        "\nLongest gap in both inputs  ·  {} ms at {}  ·  Frames [{}..{})",
        length.div_ceil(48),
        audio_time(gap.start),
        gap.start,
        gap.end
    )
    .unwrap();
    for (name, row) in ["System audio", "Microphone"].into_iter().zip(gap.inputs) {
        write!(report,
            "\n{name} during this gap at read time  ·  Frames expired {}, {} missing inside the buffer, {} beyond the latest input",
            row.expired, row.holes, row.underrun
        ).unwrap();
    }
}

fn preview_input_gap(snapshot: &studio_recorder::PreviewLoss, input: usize) -> Option<String> {
    let (start, end) = snapshot.longest_input[input]?;
    let frames = snapshot.missing[input];
    if start >= end || end > snapshot.through || end - start > frames || frames > snapshot.through {
        return None;
    }
    let name = ["System audio", "Microphone"][input];
    Some(format!(
        "{name}  ·  Longest gap  ·  {} ms at {}",
        (end - start).div_ceil(48),
        audio_time(start)
    ))
}

fn joint_continuity(run: studio_recorder::PreviewRun) -> String {
    format!(
        "Both inputs complete (10 ms blocks)  ·  Current {}  ·  Longest {}",
        audio_time(run.current),
        audio_time(run.longest)
    )
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn preview_periods(
    lengths: [Option<u64>; 2],
    missing: [u64; 2],
    request: studio_platform::linux::audio::AudioLatency,
    steady: bool,
) -> String {
    let setting = if steady { "on" } else { "off" };
    let mut text = format!("Keep audio period steady  ·  {setting} (preview request)");
    let mut short = false;
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        if let Some(frames) = lengths[i].filter(|&n| n > 0) {
            write!(
                text,
                "\n{name}  ·  Latest packet duration {:.2} ms",
                frames as f64 / 48.0
            )
            .unwrap();
            short |= missing[i] != 0 && frames < request as u64;
        }
    }
    if short {
        text.push_str("\nAn input with gaps had a shorter latest packet than requested. Packet sizes can change.");
        if steady {
            text.push_str(" Try pausing other low-latency playback before reopening preview.");
        } else {
            text.push_str(" Compare gaps with other low-latency playback paused.");
        }
    }
    text
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn preview_hover_periods(
    lengths: [Option<u64>; 2],
    missing: [u64; 2],
    request: studio_platform::linux::audio::AudioLatency,
    steady: bool,
) -> String {
    // Latest lengths may have changed since the gap. Avoid displaying
    // a healthy peer's shorter packet beside the affected input's loss.
    let affected = std::array::from_fn(|i| lengths[i].filter(|_| missing[i] > 0));
    let periods = preview_periods(affected, missing, request, steady);
    format!(
        "Requested per input  ·  {} frames ({:.2} ms)\n{periods}",
        request as u32,
        f64::from(request as u32) / 48.0
    )
}

#[derive(Clone, Copy)]
enum PreviewState {
    Live,
    Cancelled,
    Failed,
}

impl Desktop {
    pub(super) fn offer_preview_gaps(&self, ui: &mut Ui) {
        let Some(signal) = self.recorder.control() else {
            if let Some(report) = &self.recorder.last_preview_report
                && ui.small_button("Copy last preview gaps")
                    .on_hover_text("Copy the last preview’s input measurements. They are cleared on the next selection.")
                    .clicked()
            {
                ui.ctx().copy_text(report.clone());
            }
            return;
        };
        if self.recorder.preview_loss.missing == [0, 0]
            || !signal.waiting()
            || signal.stop_requested()
        {
            return;
        }
        if ui.small_button("Copy preview gaps")
            .on_hover_ui(|ui| {
                let snapshot = &self.recorder.preview_loss;
                ui.label(joint_continuity(snapshot.joint));
                for input in 0..2 {
                    if let Some(text) = preview_input_gap(snapshot, input) {
                        ui.label(text);
                    }
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                ui.add(
                    eframe::egui::Label::new(preview_hover_periods(
                        signal.latest_input_packet_frames(),
                        snapshot.missing,
                        signal.audio_latency(),
                        signal.linux_quantum_lock(),
                    ))
                    .wrap(),
                );
                ui.label("Copy pre-volume gaps without paths or device names. Muted and silent samples count as available.");
            })
            .clicked()
        {
            ui.ctx().copy_text(Self::preview_gap_report(
                self.recorder.preview_loss,
                signal,
                PreviewState::Live,
            ));
        }
    }

    pub(super) fn last_preview_report(
        snapshot: studio_recorder::PreviewLoss,
        signal: &studio_recorder::Control,
        result: &std::io::Result<studio_recorder::Outcome>,
    ) -> Option<String> {
        use studio_recorder::Outcome;
        if !super::session::preview_only(signal) || snapshot.missing == [0, 0] {
            return None;
        }
        let state = match result {
            Ok(Outcome::Cancelled) => PreviewState::Cancelled,
            Err(_) => PreviewState::Failed,
            Ok(Outcome::Saved { .. }) => return None,
        };
        Some(Self::preview_gap_report(snapshot, signal, state))
    }

    fn preview_gap_report(
        snapshot: studio_recorder::PreviewLoss,
        _signal: &studio_recorder::Control,
        state: PreviewState,
    ) -> String {
        let mut report = String::from("Preview input gaps (48 kHz stereo, before volume)\n");
        report.push_str(match state {
            PreviewState::Live => "Live snapshot. Recording starts with fresh counters.",
            PreviewState::Cancelled => {
                "Cancelled preview. Last available snapshot. No recording saved."
            }
            PreviewState::Failed => "Failed preview. Last available snapshot. No recording saved.",
        });
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        {
            append_latency(&mut report, _signal.audio_latency());
            let latest = _signal.latest_input_packet_frames();
            writeln!(report, "\nLatest input  ·  {}", super::packet_label(latest)).unwrap();
            report.push_str(&preview_periods(
                latest,
                snapshot.missing,
                _signal.audio_latency(),
                _signal.linux_quantum_lock(),
            ));
        }
        write!(
            report,
            "\nPreview audio through {}",
            audio_time(snapshot.through)
        )
        .unwrap();
        append_incomplete(&mut report, snapshot.missing, snapshot.both);
        if let Some(periods) = snapshot.split_at_three_seconds() {
            for (label, period) in ["First 3 s", "After 3 s"].into_iter().zip(periods) {
                let both = period.both;
                let [system, mic] = period.missing.map(|frames| frames - both);
                write!(
                    report,
                    "\n{label}  ·  Missing frames  ·  System only {system}, microphone only {mic}, both {both}"
                )
                .unwrap();
            }
        }
        write!(report, "\n{}", joint_continuity(snapshot.joint)).unwrap();
        let recent = snapshot.recent;
        for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
            let frames = snapshot.missing[i];
            write!(
                report,
                "\n{name}  ·  Missing frames  ·  {frames} ({} ms)",
                frames.div_ceil(48)
            )
            .unwrap();
            let loss = recent[i];
            if loss.runs > 0 && u64::from(loss.frames) <= frames {
                write!(
                    report,
                    "  ·  Recent gaps (up to 1 s)  ·  {} missing frame{} in {} gap{}",
                    loss.frames,
                    if loss.frames == 1 { "" } else { "s" },
                    loss.runs,
                    if loss.runs == 1 { "" } else { "s" }
                )
                .unwrap();
            }
            if let Some((start, end)) = snapshot.longest_input[i]
                && let Some(text) = preview_input_gap(&snapshot, i)
            {
                write!(report, "\n{text}  ·  Frames [{start}..{end})").unwrap();
            }
            let run = snapshot.complete[i];
            write!(
                report,
                "\n{name}  ·  Complete input (10 ms blocks)  ·  Current {}  ·  Longest {}",
                audio_time(run.current),
                audio_time(run.longest)
            )
            .unwrap();
        }
        let shared = snapshot.both;
        write!(
            report,
            "\nFrames missing from both inputs  ·  {shared} ({} ms), included in both totals.",
            shared.div_ceil(48)
        )
        .unwrap();
        append_preview_shared_gap(&mut report, &snapshot);
        report
    }

}

impl Desktop {
    pub(super) fn offer_audio_report(&mut self, ui: &mut Ui) {
        let take = &self.recorder;
        let Some(files) = take.saved_files() else {
            return;
        };
        if ui
            .button("Copy audio report")
            .on_hover_text(
                "Copy input activity, clipping, gaps and clock estimates from the last saved take without paths or device names.",
            )
            .clicked()
        {
            ui.ctx().copy_text(self.audio_report());
        }
        if let Some(clip) = take.master_clipping() {
            let text = format!("Mix clipped  ·  First at {}", audio_time(clip.first));
            ui.add(eframe::egui::Label::new(super::RichText::new(text).size(12.0).color(super::CORAL)).wrap())
                .on_hover_text("From the first recorded audio sample across all segments. Lower one or both volumes before the next take.");
        }
        if let Some(total) = take.saved_incomplete_frames().filter(|&n| n > 0) {
            let text = format!("Input gaps  ·  {} ms total", total.div_ceil(48));
            ui.label(super::RichText::new(text).size(12.0).color(super::AMBER))
                .on_hover_text("Time missing one or both inputs before volume changes. Overlapping gaps count once.");
            if let Some(gap) = &take.saved_incomplete_gap
                && let Some(time) = self.saved_gap_time(gap, total)
            {
                ui.add(eframe::egui::Label::new(super::RichText::new(time).size(12.0).color(super::MUTED)).wrap())
                    .on_hover_text("Listen near this time in the full mix. The missing input can change during the gap. Individual MP4 files have their own timelines.");
                self.viewer.input_gap(ui, files, false);
            }
        }
    }

    fn audio_report(&self) -> String {
        let mut report = String::from(
            "Saved take input coverage (48 kHz stereo, before volume)\n\
             Time starts at the first mixed block across all segments. Frame ranges exclude the end.\n\
             Overlap is already included in each input total.",
        );
        let take = &self.recorder;
        if let Some(total) = take.saved_incomplete_frames() {
            if let Some(returns) = &take.saved_mix_returns {
                write!(report, "\n{returns}").unwrap();
            }
            let [system, mic] = take.missing.map(|n| n - take.both_missing);
            write!(
                report,
                "\nIncomplete mix  ·  {total} stereo frames ({} ms)  ·  Missing from system only {system}, microphone only {mic}, both {}",
                total.div_ceil(48), take.both_missing,
            ).unwrap();
            if let Some(gap) = &take.saved_incomplete_gap
                && let Some(time) = self.saved_gap_time(gap, total)
            {
                write!(
                    report,
                    "  ·  {time} (frame range {}..{})",
                    gap.start, gap.end
                )
                .unwrap();
                if let Some(span) = take.saved_files().and_then(|files| files.input_gap?.span) {
                    write!(report,
                        "\nPublished input gap  ·  {:05}.mp4 frame {} to {:05}.mp4 frame {} (end excluded)  ·  {} stereo frames",
                        span.first, span.start, span.last, span.end, span.frames
                    ).unwrap();
                }
            }
        }
        for (name, missing, longest) in [
            ("System audio", take.missing[0], take.saved_gaps[0].as_ref()),
            ("Microphone", take.missing[1], take.saved_gaps[1].as_ref()),
            (
                "Both inputs",
                take.both_missing,
                take.saved_shared_gap.as_ref(),
            ),
        ] {
            let unit = if missing == 1 { "frame" } else { "frames" };
            write!(
                report,
                "\n{name}  ·  {missing} missing stereo {unit} ({} ms)",
                missing.div_ceil(48)
            )
            .unwrap();
            if let Some(gap) = longest
                && let Some(time) = self.saved_gap_time(gap, missing)
            {
                write!(
                    report,
                    "  ·  {time} (frame range {}..{})",
                    gap.start, gap.end
                )
                .unwrap();
            }
        }
        for (i, name) in ["System audio", "Microphone"].iter().enumerate() {
            if let Some(inputs) = &take.saved_inputs {
                append_input(&mut report, name, take.missing[i], &inputs[i]);
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                append_playback_hint(&mut report, name, &inputs[i], take.take_latency);
            }
            let Some(window) = &take.saved_dropouts[i] else {
                continue;
            };
            let loss = window.loss;
            let range = &window.range;
            if loss.runs < 2
                || u64::from(loss.frames) > take.missing[i]
                || u64::from(loss.frames) > range.end.saturating_sub(range.start)
            {
                continue;
            }
            write!(
                report,
                "\nPeak repeated loss  ·  {name}  ·  {} gaps, {} missing frames ({} ms) in up to 1 s from {} (frame range {}..{})",
                loss.runs, loss.frames, loss.frames.div_ceil(48),
                audio_time(range.start),
                range.start, range.end,
            ).unwrap();
        }
        if let Some(inputs) = &take.saved_inputs {
            append_activity(&mut report, inputs);
        }
        if let Some(clip) = take.master_clipping() {
            let unit = if clip.frames == 1 { "frame" } else { "frames" };
            write!(
                report,
                "\n\nMaster mix (48 kHz stereo, after volume, before AAC)\nClipped  ·  {} stereo {unit}  ·  First at {} (frame {} from the first recorded sample, excluding encoder lead-in)",
                clip.frames, audio_time(clip.first), clip.first,
            ).unwrap();
        }
        report
    }
}

pub(super) fn valid_clip(clip: Clipping, length: u64) -> Option<Clipping> {
    (clip.frames > 0 && clip.frames <= length.checked_sub(clip.first)?).then_some(clip)
}

fn append_activity(report: &mut String, inputs: &[studio_recorder::InputDiagnostics; 2]) {
    report.push_str(
        "\n\nComplete 10 ms input blocks after volume, before mixing\nBlocks with missing samples are excluded. Counts may include audio beyond the saved files.",
    );
    for (name, input) in ["System audio", "Microphone"].into_iter().zip(inputs) {
        let activity = input.activity;
        write!(
            report,
            "\nInput activity  ·  {name}  ·  {} with signal, {} silent, {} muted or at zero volume",
            activity.signal_blocks, activity.silent_blocks, activity.muted_blocks
        )
        .unwrap();
    }
}

fn append_submitted_mix(
    report: &mut String,
    length: u64,
    published: Option<u64>,
    clip: Option<Clipping>,
) {
    // The worker can stop with queued PCM or unsubmitted mixer lookahead.
    // Only count accepted intervals, without claiming publication.
    if length == 0 {
        return;
    }
    write!(
        report,
        "\n\nSubmitted master mix (48 kHz stereo, after volume, before AAC)\n{length} stereo frames sent to the encoder."
    ).unwrap();
    if let Some(saved) = published.filter(|&frames| frames <= length) {
        let outside = length - saved;
        write!(report, "\nSubmitted stereo frames  ·  {saved} within published video, {outside} outside (excluding lead-in and padding).").unwrap();
    } else {
        report.push_str(" May include unsaved audio.");
    }
    match clip {
        None => report.push_str("\nNo clipping detected in submitted audio."),
        Some(clip) => {
            let Some(clip) = valid_clip(clip, length) else {
                report.push_str("\nClipping count unavailable.");
                return;
            };
            let unit = if clip.frames == 1 { "frame" } else { "frames" };
            write!(
                report,
                "\nClipped  ·  {} stereo {unit}  ·  First at {} (frame {} from the first submitted sample, excluding encoder lead-in)\nLower one or both volumes before retrying.",
                clip.frames, audio_time(clip.first), clip.first
            ).unwrap();
        }
    }
}

// Publication and deadline measurements can survive a missing final input
// snapshot. Only describe input loss when the snapshot is available.
fn interrupted_header(
    mode: &str,
    summary: Option<&str>,
    saved: Option<&str>,
    cutoff: Option<&str>,
    aac_tail: Option<&str>,
) -> Option<String> {
    if summary.is_none() && saved.is_none() && cutoff.is_none() && aac_tail.is_none() {
        return None;
    }
    let mut report = format!("Interrupted take audio  ·  {mode}");
    if let Some(summary) = summary {
        write!(report, "  ·  48 kHz stereo, before volume\n{summary}").unwrap();
    }
    for line in [saved, aac_tail, cutoff].into_iter().flatten() {
        write!(report, "\n{line}").unwrap();
    }
    Some(report)
}

/// Freeze the joined worker's measurements before a retry replaces it.
/// Use only the mix summary and typed recording measurements, never the error or destination.
pub(super) fn interrupted(control: &studio_recorder::Control, mix: Option<&str>) -> Option<String> {
    if control.frames() == 0 || control.waiting() {
        return None;
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    let aac_tail = control.linux_aac_tail_advice();
    #[cfg(not(all(target_os = "linux", feature = "linux-recording")))]
    let aac_tail: Option<String> = None;
    let inputs = control.input_diagnostics();
    let summary = inputs.as_ref().map(|_| {
        mix.unwrap_or("No missing input frames in the measured mix. May include unsaved audio.")
    });
    let mut report = interrupted_header(
        control.mode().name(),
        summary,
        None,
        None,
        aac_tail.as_deref(),
    )?;
    let Some(inputs) = inputs else {
        return Some(report);
    };
    if let Some(returns) = control.mix_interruption_report() {
        write!(report, "\n{returns}").unwrap();
    }
    let positions = control.pre_gap_zero_publications();
    for ((name, input), position) in ["System audio", "Microphone"]
        .into_iter()
        .zip(&inputs)
        .zip(positions)
    {
        append_before_gap(&mut report, name, input.before_gap_zeros, position);
        append_timing(&mut report, name, input);
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        append_playback_hint(&mut report, name, input, control.audio_latency());
    }
    append_activity(&mut report, &inputs);
    let length = u64::from(control.frames()) * u64::from(control.mode().ticks_per_frame());
    append_submitted_mix(
        &mut report,
        length,
        control.published_submission_frames(),
        control.submitted_clipping(),
    );
    Some(report)
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn check_interrupted_tail(control: &studio_recorder::Control, audio: &str) {
    for line in audio.lines() {
        if line.starts_with("Before final gap  ·") || line.starts_with("Pre-gap silence  ·") {
            println!("Lite copied {line}");
        }
    }
    let expected = control.linux_aac_tail_advice();
    let mut lines = audio
        .lines()
        .filter(|line| line.starts_with("Published AAC extends "));
    assert_eq!(lines.next(), expected.as_deref());
    assert_eq!(lines.next(), None);
    if let Some(tail) = expected {
        println!("Lite copied {tail}");
    }
}

pub(super) fn copy_interrupted(ui: &mut Ui, text: &str, previous: bool) {
    let label = if previous {
        "Copy previous audio report"
    } else {
        "Copy interrupted audio report"
    };
    if ui.button(label)
        .on_hover_text("Copy input activity, loss, timing, clock estimates and submitted mix clipping without paths or device names. May include unsaved audio.")
        .clicked()
    {
        ui.ctx().copy_text(text.to_owned());
    }
}

// Only waiting positions can be matched to later arrivals. Expired audio
// and holes inside a buffer belong to separate categories.
fn unmatched_waiting_frames(
    missing: u64,
    input: &studio_recorder::InputDiagnostics,
) -> Option<u64> {
    let gaps = input.gaps;
    let late = input.late;
    if gaps
        .expired
        .checked_add(gaps.holes)?
        .checked_add(gaps.underrun)?
        != missing
    {
        return None;
    }
    gaps.underrun
        .checked_sub(late.within_10ms)?
        .checked_sub(late.through_50ms)?
        .checked_sub(late.through_200ms)
}

fn append_input(
    report: &mut String,
    name: &str,
    missing: u64,
    input: &studio_recorder::InputDiagnostics,
) {
    let gaps = input.gaps;
    let late = input.late;
    let Some(unmatched) = unmatched_waiting_frames(missing, input) else {
        return;
    };
    if missing > 0 {
        write!(
            report,
            "\nMissing frames  ·  {name}  ·  {} expired, {} in buffer gaps, {} waiting for input",
            gaps.expired, gaps.holes, gaps.underrun
        )
        .unwrap();
    }
    if gaps.underrun > 0 {
        write!(report,
            "\nReceived after mixing  ·  {name}  ·  {} of {} waiting frames up to 200 ms behind the mix cursor",
            late.total(), gaps.underrun
        ).unwrap();
        write!(report,
            "\nWaiting frames by mix position  ·  {name}  ·  {} within 10 ms, {} over 10 to 50 ms, {} over 50 to 200 ms, {unmatched} unmatched",
            late.within_10ms, late.through_50ms, late.through_200ms
        ).unwrap();
    }
    append_timing(report, name, input);
}

// Use the request frozen for this take. Changing the next preview's latency
// must not change the interpretation of an earlier input gap.
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_playback_hint(
    report: &mut String,
    name: &str,
    input: &studio_recorder::InputDiagnostics,
    request: studio_platform::linux::audio::AudioLatency,
) {
    if input.gaps.holes > 0
        && let Some(timing) = input.timing
        && let Some(sizes) = timing.packet_sizes
        && timing.gaps > 0
        && timing.gaps < sizes.packets
        && sizes.minimum > 0
        && sizes.minimum <= sizes.maximum
        && sizes.maximum < request as u64
    {
        write!(
            report,
            "\nShort PipeWire packets  ·  {name}  ·  Longest {} frames, requested {}. Compare input gaps with other low-latency playback paused.",
            sizes.maximum, request as u32
        )
        .unwrap();
    }
}

fn append_file_interval(report: &mut String, point: studio_recorder::InputGapPublication) {
    write!(
        report,
        "  ·  {} frames in published MP4s, {} outside",
        point.published_frames, point.outside_frames,
    )
    .unwrap();
    if let Some(span) = point.span {
        write!(
            report,
            "  ·  {:05}.mp4 frame {} to {:05}.mp4 frame {} (end excluded)",
            span.first, span.start, span.last, span.end
        )
        .unwrap();
    }
}

fn append_before_gap(
    report: &mut String,
    name: &str,
    zeros: Option<[u16; 2]>,
    position: Option<studio_recorder::InputGapPublication>,
) {
    let Some([left, right]) = zeros else { return };
    let _ = write!(
        report,
        "\nBefore final gap  ·  {name}  ·  left {left}, right {right} consecutive zero frames (48 kHz, capped at 2400, before volume)"
    );
    if left.abs_diff(right) >= 480 {
        let side = if left > right { "Left" } else { "Right" };
        let _ = write!(
            report,
            "\n{side} channel was silent longer. Check {name} routing if unexpected."
        );
        if let Some(point) = position {
            write!(report, "\nPre-gap silence  ·  {name}  ·  {side}").unwrap();
            append_file_interval(report, point);
        }
    }
}

fn append_timing(report: &mut String, name: &str, input: &studio_recorder::InputDiagnostics) {
    if let Some(timing) = input.timing {
        write!(
            report,
            "\nInput timestamp gaps  ·  {name}  ·  {} before mixing, widest {} frames",
            timing.gaps, timing.widest_frames
        )
        .unwrap();
        if let Some(graph) = timing.graph {
            write!(
                report,
                "  ·  {} matched PipeWire driver jumps, {} unavailable for comparison",
                graph.driver_matches, graph.unmapped
            )
            .unwrap();
            if timing.gaps > 0 {
                write!(
                    report,
                    "  ·  {} without a discontinuity flag",
                    graph.unmarked
                )
                .unwrap();
            }
            let packets = graph.gap_packets;
            if packets.covers(timing.gaps) {
                write!(
                    report,
                    "\nRaw gap widths  ·  {name}  ·  Prior packet {} to {} frames  ·  One packet length {}, exact multiples of two or more {}, other {}",
                    packets.minimum_prior_frames,
                    packets.maximum_prior_frames,
                    packets.one,
                    packets.multiple,
                    packets.other
                )
                .unwrap();
            }
        }
        if let Some(t) = timing.dequeue {
            write!(
                report,
                "\nPipeWire dequeue  ·  {name}  ·  {} packets, {} intervals over 2 ms late ({} with timestamp gaps), max excess {} us, max handoff {} us, backlog {} packets, peak {} buffers",
                t.packets, t.late, t.late_with_gap, t.max_excess.as_micros(), t.max_handoff.as_micros(),
                t.backlog_packets, t.peak_buffers
            )
            .unwrap();
        }
    }
    let clock = input.clock;
    let rate = clock
        .mean_ppm()
        .map_or_else(|| "unavailable".to_owned(), |ppm| format!("{ppm:+.2} ppm"));
    write!(report,
        "\nClock estimate  ·  {name}  ·  {rate}  ·  {} of {} accepted input frames measured ({} interrupted, {} pending)",
        clock.input_frames, clock.accepted_frames(), clock.interrupted_frames, clock.pending_frames
    ).unwrap();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn playback_hint_uses_the_saved_request_and_only_the_affected_route() {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames2048};
        use studio_recorder::{InputDiagnostics, InputPacketSizes, InputTiming};
        let mut app = Desktop::new(false);
        let mut mic = InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 1,
                widest_frames: 128,
                packet_sizes: Some(InputPacketSizes {
                    packets: 3,
                    minimum: 128,
                    maximum: 1024,
                    changes: 1,
                    raw_frames: 1280,
                    rejected_frames: 0,
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        let system = mic;
        mic.gaps.holes = 128;
        app.recorder.missing = [0, 128];
        app.recorder.saved_inputs = Some([system, mic]);
        app.recorder.take_latency = Frames960;
        assert!(!app.audio_report().contains("Short PipeWire packets"));
        app.recorder.take_latency = Frames2048;
        let text = app.audio_report();
        assert_eq!(text.matches("Short PipeWire packets").count(), 1);
        assert!(text.contains("Microphone  ·  Longest 1024 frames, requested 2048."));
        assert!(text.contains("low-latency playback paused"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains("Short PipeWire packets"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn playback_hint_requires_a_buffered_hole_and_valid_packet_range() {
        use studio_platform::linux::audio::AudioLatency::Frames960;
        use studio_recorder::{InputDiagnostics, InputPacketSizes, InputTiming};
        for (holes, gaps, minimum, maximum, show) in [
            (128, 1, 128, 128, true),
            (0, 1, 128, 128, false),
            (128, 0, 128, 128, false),
            (128, 2, 128, 128, false),
            (128, 1, 0, 128, false),
            (128, 1, 512, 128, false),
            (128, 1, 128, 960, false),
        ] {
            let mut input = InputDiagnostics::default();
            input.gaps.holes = holes;
            input.timing = Some(InputTiming {
                gaps,
                packet_sizes: Some(InputPacketSizes {
                    packets: 2,
                    minimum,
                    maximum,
                    changes: u64::from(minimum != maximum),
                    raw_frames: minimum + maximum,
                    rejected_frames: 0,
                }),
                ..Default::default()
            });
            let mut out = String::new();
            append_playback_hint(&mut out, "System audio", &input, Frames960);
            assert_eq!(
                out.contains("Short PipeWire packets  ·  System audio"),
                show
            );
        }
    }

    #[test]
    fn gap_packet_comparisons_require_complete_per_input_counts() {
        use studio_recorder::{GapPackets, GraphGaps, InputDiagnostics, InputTiming};
        let report = |sizes| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 4,
                    widest_frames: 1024,
                    graph: Some(GraphGaps {
                        gap_packets: sizes,
                        ..Default::default()
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            };
            let mut text = String::new();
            append_timing(&mut text, "Microphone", &input);
            text
        };
        let mut packets = GapPackets {
            minimum_prior_frames: 128,
            maximum_prior_frames: 512,
            one: 2,
            multiple: 1,
            other: 1,
        };
        assert!(report(packets).contains(
            "Raw gap widths  ·  Microphone  ·  Prior packet 128 to 512 frames  ·  One packet length 2, exact multiples of two or more 1, other 1"
        ));
        for one in [0, 1, 3, u64::MAX] {
            assert!(!report(GapPackets { one, ..packets }).contains("Raw gap widths"));
        }
        for minimum in [0, 513] {
            packets.minimum_prior_frames = minimum;
            assert!(!report(packets).contains("Raw gap widths"));
        }
    }
    use crate::{draw, egui, retry::click_text};

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn preview_periods_follow_the_affected_input_and_its_own_request() {
        use studio_platform::linux::audio::AudioLatency::Frames960;
        let latest = [Some(128), Some(960)];
        let text = preview_periods(latest, [1, 0], Frames960, true);
        assert!(text.contains("System audio  ·  Latest packet duration 2.67 ms"));
        assert!(text.contains("Microphone  ·  Latest packet duration 20.00 ms"));
        assert_eq!(text.matches("before reopening preview").count(), 1);
        let ordinary = preview_periods(latest, [1, 0], Frames960, false);
        assert!(ordinary.contains("shorter latest packet"));
        assert!(!ordinary.contains("before reopening preview"));
        for lengths in [latest, [Some(128), None], [None, Some(1024)]] {
            let text = preview_periods(lengths, [0, 1], Frames960, true);
            assert!(!text.contains("shorter latest packet"));
            assert!(!text.contains("before reopening preview"));
        }
        let mic = preview_periods([None, Some(256)], [0, 1], Frames960, true);
        assert!(mic.contains("5.33 ms") && !mic.contains("System audio"));
        assert!(mic.contains("before reopening preview"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn preview_gap_hover_keeps_short_packets_on_the_affected_route() {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames1024};
        let lengths = [Some(128), Some(960)];
        let mic = preview_hover_periods(lengths, [0, 1], Frames960, true);
        assert!(mic.contains("Requested per input  ·  960 frames (20.00 ms)"));
        assert!(mic.contains("Microphone  ·  Latest packet duration 20.00 ms"));
        assert!(!mic.contains("System audio"));
        assert!(!mic.contains("playback"));
        let both = preview_hover_periods(lengths, [1, 1], Frames1024, false);
        assert!(both.contains("1024 frames (21.33 ms)"));
        assert!(both.contains("System audio  ·  Latest packet duration 2.67 ms"));
        assert!(both.contains("Microphone  ·  Latest packet duration 20.00 ms"));
        assert_eq!(both.matches("playback paused").count(), 1);
        assert!(!both.contains("reopening"));
        let system = preview_hover_periods(lengths, [1, 0], Frames960, true);
        assert!(system.contains("before reopening preview"));
        assert!(!system.contains("Microphone"));
        let unknown = preview_hover_periods([None, Some(0)], [1, 1], Frames960, true);
        assert!(!unknown.contains("Latest packet"));
        assert!(!unknown.contains("playback"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn preview_period_request_survives_cancellation_and_failure() {
        let snapshot = studio_recorder::PreviewLoss {
            through: 480,
            missing: [1, 0],
            ..Default::default()
        };
        for steady in [true, false] {
            let mut signal = studio_recorder::Control::with_preview();
            if steady {
                signal = signal.with_linux_quantum_lock().unwrap();
            }
            let state = if steady { "on" } else { "off" };
            let expected = format!("Keep audio period steady  ·  {state} (preview request)");
            let live = Desktop::preview_gap_report(snapshot, &signal, PreviewState::Live);
            assert!(live.contains(&expected));
            for result in [
                Ok(studio_recorder::Outcome::Cancelled),
                Err(std::io::Error::other("private failure")),
            ] {
                let copy = Desktop::last_preview_report(snapshot, &signal, &result).unwrap();
                assert_eq!(copy.matches(expected.as_str()).count(), 1);
                assert!(!copy.contains("private failure"));
                assert!(!copy.contains("Latest packet duration"));
                assert!(!copy.contains("before reopening preview"));
            }
        }
    }

    #[test]
    fn preview_gap_copy_requires_a_live_preview_and_stays_separate_from_saved_audio() {
        let mut app = Desktop::new(false);
        app.folder = "/private/location".into();
        let (release, wait) = std::sync::mpsc::channel();
        app.recorder
            .launch("private/preview".into(), [0, 100], move |_| {
                wait.recv_timeout(std::time::Duration::from_secs(5))
                    .unwrap();
                Ok(studio_recorder::Outcome::Cancelled)
            });
        let ctx = egui::Context::default();
        let visible = |app: &Desktop| {
            let mut frame = ctx.run_ui(Default::default(), |ui| app.offer_preview_gaps(ui));
            frame.textures_delta.clear();
            assert!(frame.platform_output.commands.is_empty());
            frame.shapes.iter().any(|s| {
                matches!(&s.shape,
                egui::Shape::Text(t) if t.galley.text() == "Copy preview gaps")
            })
        };
        assert!(!visible(&app));
        app.recorder.preview_loss = studio_recorder::PreviewLoss {
            through: 72_000,
            first_three_seconds: None,
            joint: studio_recorder::PreviewRun {
                current: 0,
                longest: 14_400,
            },
            complete: [
                studio_recorder::PreviewRun {
                    current: 0,
                    longest: 23_520,
                },
                studio_recorder::PreviewRun {
                    current: 52_800,
                    longest: 52_800,
                },
            ],
            missing: [2048, 49],
            both: 1,
            longest_input: [Some((480, 992)), Some((48, 97))],
            longest_shared: None,
            recent: [
                studio_core::audio::RecentLoss {
                    frames: 512,
                    runs: 2,
                },
                Default::default(),
            ],
        };
        assert!(visible(&app));
        let signal = app.recorder.control().unwrap();
        let text = Desktop::preview_gap_report(app.recorder.preview_loss, signal, PreviewState::Live);
        assert!(text.starts_with("Preview input gaps"));
        assert!(text.contains("System audio  ·  Missing frames  ·  2048 (43 ms)"));
        assert!(text.contains("Microphone  ·  Missing frames  ·  49 (2 ms)"));
        assert!(text.contains("System audio  ·  Longest gap  ·  11 ms at 00:00:00.010  ·  Frames [480..992)"));
        assert!(text.contains("Microphone  ·  Longest gap  ·  2 ms at 00:00:00.001  ·  Frames [48..97)"));
        assert!(text.contains("Preview audio through 00:00:01.500"));
        assert!(text.contains(
            "Both inputs complete (10 ms blocks)  ·  Current 00:00:00.000  ·  Longest 00:00:00.300"
        ));
        assert!(text.contains("System audio  ·  Complete input (10 ms blocks)  ·  Current 00:00:00.000  ·  Longest 00:00:00.490"));
        assert!(text.contains("Microphone  ·  Complete input (10 ms blocks)  ·  Current 00:00:01.100  ·  Longest 00:00:01.100"));
        assert!(text.contains("Incomplete mix  ·  2096 stereo frames (44 ms)"));
        assert!(text.contains("Missing from system only 2047, microphone only 48, both 1"));
        assert!(text.contains("512 missing frames in 2 gaps"));
        assert!(text.contains("Frames missing from both inputs  ·  1 (1 ms)"));
        assert!(!text.contains("private") && !text.contains("Saved take"));
        assert!(!text.contains("First 3 s") && !text.contains("After 3 s"));
        let signal = signal.clone();
        app.recorder.preview_loss.through = 192_000;
        app.recorder.preview_loss.first_three_seconds = Some(studio_recorder::PreviewGapCounts {
            missing: [1536, 48],
            both: 1,
        });
        let text =
            Desktop::preview_gap_report(app.recorder.preview_loss, &signal, PreviewState::Live);
        assert!(text.contains(
            "First 3 s  ·  Missing frames  ·  System only 1535, microphone only 47, both 1"
        ));
        assert!(text.contains(
            "After 3 s  ·  Missing frames  ·  System only 512, microphone only 1, both 0"
        ));
        app.recorder
            .preview_loss
            .first_three_seconds
            .as_mut()
            .unwrap()
            .both = 2;
        let text =
            Desktop::preview_gap_report(app.recorder.preview_loss, &signal, PreviewState::Live);
        assert!(!text.contains("First 3 s") && !text.contains("After 3 s"));
        signal.start();
        assert!(!visible(&app));
        release.send(()).unwrap();
        while app.recorder.control().is_some() {
            app.recorder.poll();
            std::thread::yield_now();
        }
        assert!(!visible(&app));
    }

    #[test]
    fn shared_gap_uses_only_the_frozen_preview_and_omits_inconsistent_breakdowns() {
        use studio_core::audio::GapBreakdown;
        let mut snapshot = studio_recorder::PreviewLoss {
            through: 432_000,
            missing: [8192, 9000],
            both: 8192,
            longest_shared: Some(studio_recorder::PreviewSharedGap {
                start: 422549,
                end: 430741,
                inputs: [
                    GapBreakdown {
                        expired: 0,
                        holes: 1621,
                        underrun: 6571,
                    },
                    GapBreakdown {
                        expired: 1,
                        holes: 1000,
                        underrun: 7191,
                    },
                ],
            }),
            ..Default::default()
        };
        let signal = studio_recorder::Control::with_preview();
        for state in [
            PreviewState::Live,
            PreviewState::Cancelled,
            PreviewState::Failed,
        ] {
            let text = Desktop::preview_gap_report(snapshot, &signal, state);
            assert!(text.contains(
                "Longest gap in both inputs  ·  171 ms at 00:00:08.803  ·  Frames [422549..430741)"
            ));
            assert!(text.contains("System audio during this gap at read time  ·  Frames expired 0, 1621 missing inside the buffer, 6571 beyond the latest input"));
            assert!(text.contains("Microphone during this gap at read time  ·  Frames expired 1, 1000 missing inside the buffer, 7191 beyond the latest input"));
        }
        let omitted = |s| {
            !Desktop::preview_gap_report(s, &signal, PreviewState::Cancelled)
                .contains("Longest gap in both inputs")
        };
        assert!(omitted(studio_recorder::PreviewLoss {
            through: 430_560,
            ..snapshot
        }));
        assert!(omitted(studio_recorder::PreviewLoss {
            both: 8191,
            ..snapshot
        }));
        snapshot.longest_shared.as_mut().unwrap().inputs[1].expired = u64::MAX;
        assert!(omitted(snapshot));
    }

    #[test]
    fn hover_preview_gaps_shows_only_affected_inputs_without_copying() {
        let mut app = Desktop::new(false);
        let (release, wait) = std::sync::mpsc::channel();
        app.recorder
            .launch("test".into(), [100; 2], move |_| {
                let _ = wait.recv_timeout(std::time::Duration::from_secs(5));
                Ok(studio_recorder::Outcome::Cancelled)
            });
        app.recorder.preview_loss = studio_recorder::PreviewLoss {
            through: 68_160,
            missing: [512, 0],
            longest_input: [Some((66_858, 67_370)), None],
            ..Default::default()
        };
        let ctx = egui::Context::default();
        let draw = |app: &Desktop, time: f64, events| {
            let input = egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(900.0, 600.0),
                )),
                events,
                time: Some(time),
                ..Default::default()
            };
            let mut output = ctx.run_ui(input, |ui| app.offer_preview_gaps(ui));
            output.textures_delta.clear();
            assert!(output.platform_output.commands.is_empty());
            output.shapes
        };
        let button = draw(&app, 0.0, vec![])
            .iter()
            .find_map(|item| match &item.shape {
                egui::Shape::Text(t) if t.galley.text() == "Copy preview gaps" => {
                    Some(t.visual_bounding_rect().center())
                }
                _ => None,
            })
            .unwrap();
        draw(&app, 0.1, vec![egui::Event::PointerMoved(button)]);
        draw(&app, 1.0, vec![]);
        let period_lines = |app: &Desktop, time| {
            draw(app, time, vec![])
                .into_iter()
                .filter(|item| matches!(&item.shape, egui::Shape::Text(t)
                    if t.galley.text().contains("Requested per input")
                        && t.galley.text().contains("Keep audio period steady")))
                .count()
        };
        assert_eq!(
            period_lines(&app, 1.05),
            usize::from(cfg!(all(target_os = "linux", feature = "linux-recording")))
        );
        let visible = |app: &Desktop, time| {
            draw(app, time, vec![])
                .into_iter()
                .filter_map(|item| match item.shape {
                    egui::Shape::Text(t) if t.galley.text().contains("Longest gap") => {
                        Some(t.galley.text().to_owned())
                    }
                    _ => None,
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(
            visible(&app, 1.1),
            ["System audio  ·  Longest gap  ·  11 ms at 00:00:01.392"]
        );
        app.recorder.preview_loss.missing = [0, 48];
        app.recorder.preview_loss.longest_input = [None, Some((48, 96))];
        assert_eq!(
            visible(&app, 1.2),
            ["Microphone  ·  Longest gap  ·  1 ms at 00:00:00.001"]
        );
        app.recorder.control().unwrap().start();
        assert!(visible(&app, 2.0).is_empty());
        assert_eq!(period_lines(&app, 2.1), 0);
        release.send(()).unwrap();
    }

    #[test]
    fn preview_longest_input_gap_uses_only_valid_frozen_ranges() {
        use studio_recorder::Outcome;
        let signal = studio_recorder::Control::with_preview();
        let mut snapshot = studio_recorder::PreviewLoss {
            through: 68_160,
            missing: [512, 0],
            longest_input: [Some((66_858, 67_370)), Some((1, 2))],
            ..Default::default()
        };
        for result in [Ok(Outcome::Cancelled), Err(std::io::Error::other("lost"))] {
            let text = Desktop::last_preview_report(snapshot, &signal, &result).unwrap();
            assert!(text.contains("System audio  ·  Longest gap  ·  11 ms at 00:00:01.392  ·  Frames [66858..67370)"));
            assert!(!text.contains("Microphone  ·  Longest gap"));
            assert!(!text.contains("Longest gap in both inputs"));
        }
        for gap in [(1, 1), (1, 0), (0, 513), (68_160, 68_161), (0, u64::MAX)] {
            snapshot.longest_input[0] = Some(gap);
            let text = Desktop::preview_gap_report(snapshot, &signal, PreviewState::Live);
            assert!(!text.contains("Longest gap"));
        }
    }

    #[test]
    fn failed_preview_gaps_are_explicit_and_do_not_follow_recording_start() {
        let signal = studio_recorder::Control::with_preview();
        let snapshot = studio_recorder::PreviewLoss {
            through: 144_480,
            missing: [512, 48],
            both: 16,
            ..Default::default()
        };
        let failure = Err(std::io::Error::other("private/device"));
        let saved = Ok(studio_recorder::Outcome::Saved { segments: 1 });
        assert!(Desktop::last_preview_report(snapshot, &signal, &saved).is_none());
        assert!(Desktop::last_preview_report(Default::default(), &signal, &failure).is_none());
        let text = Desktop::last_preview_report(snapshot, &signal, &failure).unwrap();
        assert!(text.contains("Failed preview. Last available snapshot. No recording saved."));
        assert!(text.contains("Preview audio through 00:00:03.010"));
        assert!(text.contains("Incomplete mix  ·  544 stereo frames"));
        assert!(!text.contains("private") && !text.contains("Cancelled preview"));
        signal.start();
        assert_eq!(signal.frames(), 0);
        assert!(Desktop::last_preview_report(snapshot, &signal, &failure).is_none());

        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.result = Some(Err("private/device".into()));
        app.recorder.last_preview_report = Some(text.clone());
        let (frame, _) = draw(&ctx, &mut app, None, false);
        assert!(frame.platform_output.commands.is_empty());
        let copy = click_text(&ctx, &mut app, "Copy last preview gaps");
        assert!(matches!(copy.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(value)] if *value == text));
        assert_eq!(app.recorder.result, Some(Err("private/device".into())));
        assert_eq!(app.recorder.missing, [0; 2]);
        assert!(app.recorder.control().is_none());
        app.recorder.launch("retry".into(), [100; 2], |_| {
            Err(std::io::Error::other("no snapshot"))
        });
        assert!(app.recorder.last_preview_report.is_none());
        while app.recorder.control().is_some() {
            app.recorder.poll();
            std::thread::yield_now();
        }
        assert!(app.recorder.last_preview_report.is_none());
    }

    #[test]
    fn cancelled_preview_copy_is_explicit_and_expires_on_next_selection() {
        let mut app = Desktop::new(false);
        let ctx = egui::Context::default();
        let snapshot = studio_recorder::PreviewLoss {
            through: 144_480,
            missing: [512, 0],
            ..Default::default()
        };
        let signal = studio_recorder::Control::preview_for(app.recorder.profile());
        let result = Ok(studio_recorder::Outcome::Cancelled);
        assert!(Desktop::last_preview_report(Default::default(), &signal, &result).is_none());
        let text = Desktop::last_preview_report(snapshot, &signal, &result).unwrap();
        assert!(text.contains("Cancelled preview. Last available snapshot."));
        assert!(text.contains("Preview audio through 00:00:03.010"));
        assert!(!text.contains("Live snapshot"));
        app.recorder.last_preview_report = Some(text.clone());
        let (frame, _) = draw(&ctx, &mut app, None, false);
        assert!(frame.platform_output.commands.is_empty());
        let copy = click_text(&ctx, &mut app, "Copy last preview gaps");
        assert!(matches!(copy.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(value)] if *value == text));
        assert_eq!(app.recorder.missing, [0; 2]);
        assert!(app.recorder.control().is_none());
        app.recorder.launch("next".into(), [100; 2], |_| {
            Ok(studio_recorder::Outcome::Cancelled)
        });
        assert!(app.recorder.last_preview_report.is_none());
        while app.recorder.control().is_some() {
            app.recorder.poll();
            std::thread::yield_now();
        }
        assert!(app.recorder.last_preview_report.is_none());
    }

    #[test]
    fn preview_worker_failure_keeps_the_joined_snapshot_only_before_record() {
        for started in [false, true] {
            let mut app = Desktop::new(false);
            app.recorder.launch("preview".into(), [100; 2], move |signal| {
                signal.inject_test_preview(studio_recorder::PreviewLoss {
                    through: 144480, missing: [512, 48], both: 16, ..Default::default()
                });
                if started { signal.start(); }
                Err(std::io::Error::other("private/device"))
            });
            while app.recorder.control().is_some() {
                app.recorder.poll();
                std::thread::yield_now();
            }
            assert!(app.recorder.result.as_ref().unwrap().is_err());
            assert_eq!(app.recorder.missing, [0; 2]);
            let report = app.recorder.last_preview_report;
            assert_eq!(report.is_some(), !started);
            if let Some(text) = report {
                assert!(text.contains("Failed preview."));
                assert!(text.contains("Incomplete mix  ·  544 stereo frames"));
                assert!(!text.contains("private"));
            }
        }
    }

    #[test]
    fn interrupted_report_keeps_each_saved_mix_on_its_own_clock() {
        let first = "Published mix (48000 Hz, end excluded): 120..48120 of 63360 stereo frames, 15240 after the published range";
        let second = "Published mix (48000 Hz, end excluded): 360..48360 of 67680 stereo frames, 19320 after the published range";
        let original = interrupted_header(
            "720p30",
            Some("Missing microphone"),
            Some(first),
            None,
            None,
        )
        .unwrap();
        let retry =
            interrupted_header("720p30", Some("Missing system"), Some(second), None, None).unwrap();
        for (text, expected, excluded) in [(&original, first, second), (&retry, second, first)] {
            assert_eq!(text.matches("Published mix").count(), 1);
            assert!(text.lines().any(|line| line == expected));
            assert!(!text.contains(excluded));
        }
    }

    #[test]
    fn interrupted_range_does_not_imply_a_clean_input_snapshot() {
        let saved = "Published mix (48000 Hz, end excluded): 0..46400 of 52800 stereo frames, 6400 after the published range";
        let cutoff = "Audio poll deadline  ·  slot 33";
        assert_eq!(interrupted_header("720p30", None, None, None, None), None);
        for (range, deadline) in [
            (Some(saved), None),
            (None, Some(cutoff)),
            (Some(saved), Some(cutoff)),
        ] {
            let report = interrupted_header("720p30", None, range, deadline, None).unwrap();
            assert!(!report.contains("No missing"));
            assert_eq!(report.contains(saved), range.is_some());
            assert_eq!(report.contains(cutoff), deadline.is_some());
        }
    }

    #[test]
    fn pre_gap_silence_uses_the_longer_side_and_only_indexed_positions() {
        use std::num::NonZeroU32;
        use studio_core::recording::PublishedAudioSpan;
        use studio_recorder::InputGapPublication;

        let mut point = InputGapPublication {
            published_frames: 720,
            outside_frames: 80,
            span: Some(PublishedAudioSpan {
                first: NonZeroU32::MIN,
                start: 47_920,
                last: NonZeroU32::new(2).unwrap(),
                end: 512,
                frames: 720,
            }),
        };
        let render = |right| {
            let mut report = String::new();
            append_before_gap(&mut report, "Microphone", Some([800, right]), Some(point));
            report
        };
        assert!(!render(321).contains("Pre-gap silence"));
        assert!(render(320).ends_with(
            "Pre-gap silence  ·  Microphone  ·  Left  ·  720 frames in published MP4s, 80 outside  ·  00001.mp4 frame 47920 to 00002.mp4 frame 512 (end excluded)"
        ));
        point.span = None;
        let mut report = String::new();
        append_before_gap(&mut report, "System audio", Some([0, 800]), Some(point));
        assert!(report.ends_with("Right  ·  720 frames in published MP4s, 80 outside"));
        assert!(!report.contains(".mp4"));
    }

    #[test]
    fn aac_tail_survives_without_a_final_input_snapshot() {
        let tail = "Published AAC extends 128 stereo frames beyond the combined video duration. Before sharing, review audio frames 48000..48128 of 00001.mp4 (48000 Hz, end excluded).";
        let report = interrupted_header("720p30", None, None, None, Some(tail)).unwrap();
        assert_eq!(report, format!("Interrupted take audio  ·  720p30\n{tail}"));
        assert!(!report.contains("No missing"));
    }

    #[test]
    fn aac_tail_belongs_only_to_the_interrupted_take() {
        let saved = "Published mix (48000 Hz, end excluded): 0..94400 of 96000 stereo frames";
        let tail = "Published AAC extends 256 stereo frames beyond the combined video duration. Before sharing, review audio frames 47872..48128 of 00002.mp4 (48000 Hz, end excluded).";
        let previous = interrupted_header(
            "720p30",
            Some("Missing microphone"),
            Some(saved),
            Some("Audio poll deadline"),
            Some(tail),
        )
        .unwrap();
        let retry = interrupted_header("720p30", None, Some(saved), None, None).unwrap();
        assert_eq!(previous.matches(tail).count(), 1);
        assert!(previous.contains(&format!("{saved}\n{tail}\nAudio poll deadline")));
        assert!(!retry.contains("Published AAC"));
        assert!(!retry.contains("00002.mp4"));
    }

    #[test]
    fn preview_and_unsampled_errors_have_no_interrupted_report() {
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.launch("private".into(), [100; 2], |control| {
            assert!(control.waiting());
            assert!(interrupted(&control, None).is_none());
            Err(std::io::Error::other("preview failed"))
        });
        while app.recorder.control().is_some() {
            app.recorder.poll();
            std::thread::yield_now();
        }
        assert_eq!(
            app.recorder.result.as_ref().unwrap().as_ref().unwrap_err(),
            "preview failed"
        );
        assert!(app.recorder.interrupted_audio.is_none());
        let (frame, _) = draw(&ctx, &mut app, None, false);
        assert!(frame.platform_output.commands.is_empty());
        assert!(
            !frame
                .shapes
                .iter()
                .any(|s| matches!(&s.shape, egui::Shape::Text(t)
            if t.galley.text() == "Copy interrupted audio report"))
        );
    }

    #[test]
    fn saved_activity_keeps_silence_mute_and_partial_coverage_distinct() {
        let mut app = Desktop::new(false);
        assert!(!app.audio_report().contains("Input activity"));
        let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
        inputs[0].activity = studio_recorder::InputActivity {
            signal_blocks: 27,
            silent_blocks: 5,
            muted_blocks: 3,
        };
        app.recorder.missing = [1, 480];
        app.recorder.saved_inputs = Some(inputs);
        let text = app.audio_report();
        assert!(text.contains("Complete 10 ms input blocks after volume, before mixing"));
        assert!(text.contains("Counts may include audio beyond the saved files."));
        assert!(text.contains("System audio  ·  1 missing stereo frame"));
        assert!(text.contains("Input activity  ·  System audio  ·  27 with signal, 5 silent, 3 muted or at zero volume"));
        assert!(text.contains(
            "Input activity  ·  Microphone  ·  0 with signal, 0 silent, 0 muted or at zero volume"
        ));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains("Input activity"));
    }

    #[test]
    fn input_timestamp_gaps_are_independent_of_mix_loss_and_device_names() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let mut app = Desktop::new(false);
        let system = InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 4,
                widest_frames: 1024,
                packet_sizes: None,
                dequeue: Some(studio_recorder::DequeueTiming {
                    packets: 9,
                    late: 3,
                    late_with_gap: 1,
                    max_excess: std::time::Duration::from_micros(8123),
                    max_handoff: std::time::Duration::from_micros(456),
                    backlog_packets: 2,
                    peak_buffers: 1,
                }),
                graph: Some(GraphGaps {
                    driver_matches: 2,
                    unmarked: 3,
                    unmapped: 1,
                    ..Default::default()
                }),
            }),
            ..Default::default()
        };
        let mic = InputDiagnostics {
            timing: Some(InputTiming::default()),
            ..Default::default()
        };
        app.recorder.saved_inputs = Some([system, mic]);
        let text = app.audio_report();
        assert!(text.contains("Input timestamp gaps  ·  System audio  ·  4 before mixing, widest 1024 frames  ·  2 matched PipeWire driver jumps, 1 unavailable for comparison  ·  3 without a discontinuity flag"));
        assert!(text.lines().any(|line| line
            == "Input timestamp gaps  ·  Microphone  ·  0 before mixing, widest 0 frames"));
        assert_eq!(text.matches("PipeWire dequeue").count(), 1);
        assert!(text.contains("PipeWire dequeue  ·  System audio  ·  9 packets, 3 intervals over 2 ms late (1 with timestamp gaps), max excess 8123 us, max handoff 456 us, backlog 2 packets, peak 1 buffers"));
        assert!(!text.contains("Missing frames  ·"));
        app.recorder.saved_inputs = Some([Default::default(); 2]);
        assert!(!app.audio_report().contains("Input timestamp gaps"));
    }

    #[test]
    fn show_only_consistent_counts_for_each_saved_track_and_skip_preview_history() {
        let mut app = Desktop::new(false);
        let mut mic = studio_recorder::InputDiagnostics::default();
        mic.gaps.expired = 2;
        mic.gaps.holes = 3;
        mic.gaps.underrun = 42;
        mic.late.within_10ms = 30;
        mic.late.through_200ms = 1;
        mic.clock.input_frames = 48000;
        mic.clock.elapsed_ticks = 48010;
        mic.clock.interrupted_frames = 512;
        mic.clock.pending_frames = 480;
        app.recorder.saved_inputs = Some([Default::default(), mic]);
        app.recorder.missing = [0, 47];
        let text = app.audio_report();
        assert!(text.contains("Clock estimate  ·  System audio  ·  unavailable"));
        assert!(text.contains(
            "Missing frames  ·  Microphone  ·  2 expired, 3 in buffer gaps, 42 waiting for input"
        ));
        assert!(text.contains("Received after mixing  ·  Microphone  ·  31 of 42 waiting frames"));
        assert!(text.contains("Waiting frames by mix position  ·  Microphone  ·  30 within 10 ms, 0 over 10 to 50 ms, 1 over 50 to 200 ms, 11 unmatched"));
        assert_eq!(text.matches("Waiting frames by mix position").count(), 1);
        assert!(text.contains("Clock estimate  ·  Microphone  ·  -208.29 ppm  ·  48000 of 48992 accepted input frames measured (512 interrupted, 480 pending)"));
        app.recorder.missing[1] = 46;
        assert!(!app.audio_report().contains("Clock estimate  ·  Microphone"));
        app.recorder.missing[1] = 47;
        mic.late.within_10ms = 42;
        app.recorder.saved_inputs = Some([Default::default(), mic]);
        assert!(!app.audio_report().contains("Received after mixing"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(app.recorder.saved_inputs.is_none());
    }

    #[test]
    fn waiting_positions_are_counted_once_and_invalid_totals_are_omitted() {
        let mut track = studio_recorder::InputDiagnostics::default();
        track.gaps.holes = 3;
        track.gaps.underrun = 21;
        assert_eq!(unmatched_waiting_frames(24, &track), Some(21));
        track.late.within_10ms = 5;
        track.late.through_50ms = 7;
        track.late.through_200ms = 9;
        assert_eq!(unmatched_waiting_frames(24, &track), Some(0));
        track.late.through_200ms = u64::MAX;
        assert_eq!(unmatched_waiting_frames(24, &track), None);
        track.gaps.holes = u64::MAX;
        assert_eq!(unmatched_waiting_frames(20, &track), None);
    }

    fn finish_take(take: &mut crate::Recorder, segments: u32) {
        take.launch("/private/take".into(), [100; 2], move |_| {
            Ok(studio_recorder::Outcome::Saved { segments })
        });
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
        while take.control().is_some() {
            assert!(std::time::Instant::now() < deadline);
            take.poll();
            std::thread::yield_now();
        }
        assert!(take.has_saved_take());
    }

    #[test]
    fn interrupted_audio_separates_published_time_from_queued_or_partial_output() {
        for (total, published, outside) in [(50400, 50400, 0), (52800, 46400, 6400), (800, 0, 800)]
        {
            let mut report = String::new();
            append_submitted_mix(&mut report, total, Some(published), None);
            assert!(report.contains(&format!(
                "{published} within published video, {outside} outside"
            )));
            assert!(!report.contains("May include unsaved audio."));
        }
        let mut invalid = String::new();
        append_submitted_mix(&mut invalid, 800, Some(1600), None);
        assert!(invalid.contains("May include unsaved audio."));
        assert!(!invalid.contains("within published video"));
    }

    #[test]
    fn interrupted_clipping_excludes_lookahead_and_preserves_the_submitted_clock() {
        let render = |length, clip| {
            let mut text = String::new();
            append_submitted_mix(&mut text, length, None, clip);
            text
        };
        assert!(render(0, None).is_empty());
        assert!(render(800, None).contains("No clipping detected in submitted audio."));
        for mode in studio_recorder::RecordingMode::ALL {
            let length = u64::from(mode.ticks_per_frame()) * u64::from(mode.fps());
            let one = render(
                length,
                Some(Clipping {
                    first: length - 1,
                    frames: 1,
                }),
            );
            assert!(
                one.contains("48000 stereo frames sent to the encoder. May include unsaved audio.")
            );
            assert!(one.contains("1 stereo frame  ·  First at 00:00:00.999 (frame 47999"));
            assert!(one.contains("Lower one or both volumes"));
            let two = render(
                length,
                Some(Clipping {
                    first: 48,
                    frames: 2,
                }),
            );
            assert!(two.contains("2 stereo frames  ·  First at 00:00:00.001 (frame 48"));
            for (first, frames) in [(0, 0), (length, 1), (length - 1, 2), (u64::MAX, 1)] {
                let invalid = render(length, Some(Clipping { first, frames }));
                assert!(invalid.ends_with("Clipping count unavailable."));
                assert!(!invalid.contains("First at"));
            }
        }
    }

    #[test]
    fn saved_clipping_uses_the_recorded_clock_and_only_valid_stereo_counts() {
        let mut app = Desktop::new(false);
        let take = &mut app.recorder;
        take.saved_clipping = Some(Clipping {
            first: 0,
            frames: 1,
        });
        assert_eq!(take.master_clipping(), None);
        finish_take(take, 3);
        take.frames = 108001;
        take.saved_clipping = Some(Clipping {
            first: 172800479,
            frames: 1,
        });
        let report = app.audio_report();
        assert!(
            report
                .contains("Clipped  ·  1 stereo frame  ·  First at 01:00:00.009 (frame 172800479")
        );
        assert!(!report.contains("private"));
        let (frame, _) = draw(&egui::Context::default(), &mut app, None, false);
        assert!(
            frame
                .shapes
                .iter()
                .any(|s| matches!(&s.shape, egui::Shape::Text(t)
            if t.galley.text() == "Mix clipped  ·  First at 01:00:00.009"))
        );
        let take = &mut app.recorder;
        for (first, frames) in [(0, 0), (172801600, 1), (172801599, 2), (u64::MAX, 1)] {
            take.saved_clipping = Some(Clipping { first, frames });
            assert_eq!(take.master_clipping(), None);
        }
        take.saved_clipping = Some(Clipping {
            first: 172801599,
            frames: 1,
        });
        assert!(take.master_clipping().is_some());
        take.select("", true, 1, 1, [100; 2]);
        assert_eq!(take.saved_clipping, None);
    }

    #[test]
    fn saved_mix_returns_are_local_to_the_completed_take() {
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        app.recorder.frames = 30;
        app.recorder.missing = [480, 0];
        let line = "Full mix interruptions (may include unsaved audio)  ·  1 started, 0 recovered for at least 10 ms, 1 unconfirmed  ·  Missing frames at 48 kHz: 0 in recovered interruptions, 480 in unconfirmed interruptions";
        app.recorder.saved_mix_returns = Some(line.to_owned());
        assert_eq!(app.audio_report().matches(line).count(), 1);
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(app.recorder.saved_mix_returns.is_none());
        assert!(!app.audio_report().contains(line));
    }

    #[test]
    fn saved_mix_shows_the_continuous_gap_across_a_change_of_input() {
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        let visible = |app: &mut Desktop| {
            let (frame, _) = draw(&ctx, app, None, false);
            frame.shapes.iter().any(|shape| {
                matches!(&shape.shape,
                egui::Shape::Text(t) if t.galley.text() == "Longest gap  ·  2 ms at 00:00:00.999"
                    && shape.clip_rect.contains(t.visual_bounding_rect().center()))
            })
        };
        finish_take(&mut app.recorder, 2);
        app.recorder.frames = 75;
        app.recorder.missing = [24, 25];
        app.recorder.saved_gaps = [Some(47976..48000), Some(48000..48025)];
        assert!(!visible(&mut app));
        app.recorder.saved_incomplete_gap = Some(47976..48025);
        assert!(visible(&mut app));
        assert!(
            app.audio_report()
                .contains("Longest gap  ·  2 ms at 00:00:00.999 (frame range 47976..48025)")
        );
        app.recorder.missing[1] = 24;
        assert!(!visible(&mut app));
        app.recorder.missing[1] = 25;
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!visible(&mut app));
    }

    #[test]
    fn copy_only_after_a_save_and_exclude_private_fields_and_stale_ranges() {
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        let visible = |app: &mut Desktop| {
            let (frame, _) = draw(&ctx, app, None, false);
            assert!(
                !frame
                    .platform_output
                    .commands
                    .iter()
                    .any(|c| matches!(c, egui::OutputCommand::CopyText(_)))
            );
            frame.shapes.iter().any(|s| matches!(&s.shape, egui::Shape::Text(t) if t.galley.text()=="Copy audio report"))
        };
        app.recorder.result = Some(Ok("Cancelled".into()));
        assert!(!visible(&mut app));
        app.recorder.frames = 75;
        app.recorder.result = Some(Err("failed recording".into()));
        assert!(!visible(&mut app));
        app.folder = "/private/new destination".into();
        finish_take(&mut app.recorder, 2);
        assert!(visible(&mut app));
        assert_eq!(
            app.audio_report()
                .matches("0 missing stereo frames")
                .count(),
            3
        );
        assert_eq!(app.recorder.saved_incomplete_frames(), Some(0));
        assert!(
            app.audio_report()
                .contains("Incomplete mix  ·  0 stereo frames (0 ms)")
        );
        app.recorder.missing = [48, 100];
        app.recorder.both_missing = 24;
        app.recorder.saved_gaps = [Some(0..49), Some(48001..48098)];
        app.recorder.saved_shared_gap = Some(48001..48025);
        app.recorder.saved_incomplete_gap = Some(47977..48098);
        assert_eq!(app.recorder.saved_incomplete_frames(), Some(124));
        app.recorder.frames = 75;
        app.recorder.saved_clipping = Some(studio_core::audio::Clipping {
            first: 48_001,
            frames: 2,
        });
        assert!(visible(&mut app));
        let result = click_text(&ctx, &mut app, "Copy audio report");
        let mut copied = result
            .platform_output
            .commands
            .iter()
            .filter_map(|cmd| match cmd {
                egui::OutputCommand::CopyText(value) => Some(value),
                _ => None,
            });
        let report = copied.next().unwrap();
        assert!(copied.next().is_none());
        assert!(!report.contains("private"));
        assert!(report.contains("Incomplete mix  ·  124 stereo frames (3 ms)  ·  Missing from system only 24, microphone only 76, both 24  ·  Longest gap  ·  3 ms at 00:00:00.999 (frame range 47977..48098)"));
        assert!(report.contains("System audio  ·  48 missing stereo frames (1 ms)\n"));
        assert!(report.contains("Microphone  ·  100 missing stereo frames (3 ms)  ·  Longest gap  ·  3 ms at 00:00:01.000 (frame range 48001..48098)"));
        assert!(report.contains("Both inputs  ·  24 missing stereo frames (1 ms)"));
        assert!(report.contains("(frame range 48001..48025)"));
        assert!(report.contains("Master mix (48 kHz stereo, after volume, before AAC)"));
        assert!(
            report.contains("Clipped  ·  2 stereo frames  ·  First at 00:00:01.000 (frame 48001")
        );
        app.recorder.saved_clipping = None;
        let peak = studio_recorder::DropoutWindow {
            range: 172_800_480..172_848_480,
            loss: studio_core::audio::RecentLoss {
                frames: 99,
                runs: 2,
            },
        };
        app.recorder.saved_dropouts = [Some(peak.clone()), Some(peak)];
        let report = app.audio_report();
        assert_eq!(report.matches("Peak repeated loss").count(), 1);
        assert!(report.ends_with("Peak repeated loss  ·  Microphone  ·  2 gaps, 99 missing frames (3 ms) in up to 1 s from 01:00:00.010 (frame range 172800480..172848480)"));
        app.recorder.both_missing = 49;
        assert!(!app.audio_report().contains("Incomplete mix"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert_eq!(app.recorder.saved_incomplete_gap, None);
        assert_eq!(app.recorder.saved_incomplete_frames(), None);
        assert_eq!(app.recorder.saved_dropouts, [None, None]);
        assert!(!visible(&mut app));
    }
}
