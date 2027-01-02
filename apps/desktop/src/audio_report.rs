//! Copy audio measurements independently of paths and error messages.
pub(super) mod comparison;
#[cfg(test)]
pub(crate) mod preview_clipboard;
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
pub(super) mod steady;

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
const SHORT_SLICE_REQUEST: &str = "\nRequested a 500 µs CPU time slice for the audio capture thread.";

mod waiting;
use super::{Desktop, Ui};
use std::fmt::Write;
use studio_core::audio::Clipping;

// A pause marker describes a raw input gap. It does not measure saved silence.
fn stream_pauses(timing: &studio_recorder::InputTiming) -> Option<u64> {
    let graph = timing.graph.as_ref()?;
    let marked = timing.gaps.checked_sub(graph.unmarked)?;
    (1..=marked)
        .contains(&graph.pause_marked)
        .then_some(graph.pause_marked)
}

// Packet statistics include preview. A shorter interval is a reason to
// compare two saves, not evidence of the cause or exact time of a gap.
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
pub(super) fn steady_period_tip(take: &crate::Recorder) -> Option<String> {
    if take.saved_period_request {
        return None;
    }
    let inputs = take.saved_inputs.as_ref()?;
    let published = take.published_input_holes?;
    let mut routes = [false; 2];
    for (i, input) in inputs.iter().enumerate() {
        if published[i] == 0
            || published[i] > input.gaps.holes
            || unmatched_waiting_frames(take.missing[i], input).is_none()
        {
            continue;
        }
        routes[i] = input.timing.is_some_and(|t| {
            t.gaps > 0
                && t.graph.is_some_and(|g| g.pause_marked == 0)
                && packet_return(t).is_some_and(|(initial, middle, _)| middle < initial)
        });
    }
    let subject = match routes {
        [true, false] => "System audio",
        [false, true] => "Microphone",
        [true, true] => "Both inputs",
        _ => return None,
    };
    Some(format!(
        "{subject} had gaps in the last save. Packet lengths fell and then returned to their original size. Try Keep audio period steady and compare the next save. Other apps may have more playback delay."
    ))
}

// A simultaneous mixer gap may contain several pairs of loss classes.
// Use the measured intersection, never the smaller individual hole count.
fn buffer_gap_summary(take: &crate::Recorder) -> Option<String> {
    let union = take.saved_incomplete_frames()?;
    let inputs = take.saved_inputs.as_ref()?;
    let frames = take.saved_shared_holes?;
    if frames > take.both_missing || take.published_shared_holes.is_some_and(|n| n > frames) {
        return None;
    }
    let mut compare = true;
    for (input, missing) in inputs.iter().zip(take.missing) {
        unmatched_waiting_frames(missing, input)?;
        if frames > input.gaps.holes {
            return None;
        }
        compare &= input.timing.is_some_and(|timing| {
            timing.gaps > 0
                && timing.graph.is_some_and(|graph| {
                    graph.unmarked == timing.gaps && graph.pause_marked == 0
                })
        });
    }
    // Only subtract the actual hole/hole intersection. A missing peer may
    // be waiting for new input or have already expired at this position.
    let system = inputs[0].gaps.holes - frames;
    let mic = inputs[1].gaps.holes - frames;
    let distinct = system.checked_add(inputs[1].gaps.holes)?;
    if distinct == 0 || distinct > union {
        return None;
    }
    let mut text = String::new();
    if system != 0 || mic != 0 {
        let unit = if distinct == 1 { "frame" } else { "frames" };
        write!(
            text,
            "Buffer gaps by input  ·  System only {system}, microphone only {mic}, both {frames}  ·  {distinct} stereo {unit} ({:.2} ms) before mixing.",
            distinct as f64 / 48.0
        )
        .unwrap();
        if let (Some([a, b]), Some(shared)) =
            (take.published_input_holes, take.published_shared_holes)
        {
            let left = a.checked_sub(shared)?;
            let right = b.checked_sub(shared)?;
            if left > system || right > mic {
                return None;
            }
            let saved = left.checked_add(b)?;
            write!(
                text,
                " Within saved video  ·  {saved} of {distinct} (system only {left}, microphone only {right}, both {shared})."
            )
            .unwrap();
            // One affected input can have gaps even when capture xruns
            // stay flat. Suggest a separate workload comparison only for
            // measured holes in the saved video, never infer their cause.
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            if frames == 0 && (left > 0) != (right > 0) {
                let index = usize::from(right > 0);
                if let Some(timing) = inputs[index].timing
                    && let Some(graph) = timing.graph
                    && timing.gaps > 0
                    && graph.unmarked == timing.gaps
                    && graph.pause_marked == 0
                    && graph.empty_marked == 0
                {
                    let name = PAUSE_ROUTES[index].0;
                    write!(
                        text,
                        "\n{name}  ·  If another app is encoding video, pause that job for a separate take. Keep playback unchanged and compare buffer gaps per minute."
                    )
                    .unwrap();
                }
            }
        }
        if frames == 0 {
            return Some(text);
        }
        text.push('\n');
    }
    let unit = if frames == 1 { "frame" } else { "frames" };
    write!(
        text,
        "Simultaneous buffer gaps  ·  {frames} stereo {unit} before mixing, included in both totals."
    )
    .unwrap();
    if let Some(saved) = take.published_shared_holes {
        write!(text, " Within saved video  ·  {saved} of {frames}.").unwrap();
        compare &= saved > 0;
    }
    if compare {
        text.push_str(" Try a separate take with other video encoders paused until saving finishes. Compare this count.");
    }
    Some(text)
}

const PAUSE_ROUTES: [(&str, &str); 2] = [
    ("System audio", "Check the playback routing."),
    ("Microphone", "Check the microphone connection and routing."),
];

// Count the intersection only. The same timestamp gap may carry both flags.
fn pause_empty_hint(timing: &studio_recorder::InputTiming) -> Option<String> {
    let pauses = stream_pauses(timing)?;
    let graph = timing.graph.as_ref()?;
    let shared = graph.pause_empty_marked;
    let frames = graph.pause_gap_frames;
    let known = graph.pause_empty_positioned;
    let overlap = graph.pause_empty_overlap;
    let widest = u128::from(timing.widest_frames);
    let min = u128::from(studio_core::audio::TIMESTAMP_TOLERANCE + 1);
    let marked = timing.gaps - graph.unmarked;
    if shared == 0
        || shared > pauses.min(graph.empty_marked)
        || graph.empty_marked > marked
        || pauses - shared > marked - graph.empty_marked
        || frames < u128::from(pauses) * min
        || frames > u128::from(pauses) * widest
        || (pauses == timing.gaps && frames < widest)
        || known > frames - u128::from(pauses - shared) * min
        || known > u128::from(shared) * widest
        || (known != 0 && (known < min || (known != frames && (pauses == 1 || frames - known < min))))
        || overlap > known
    {
        return None;
    }
    if known == 0 {
        let noun = if pauses == 1 { "gap" } else { "gaps" };
        return Some(format!(
            "PipeWire also flagged empty buffers in {shared} of {pauses} pause-marked {noun}. Their duration is unknown."
        ));
    }
    Some(format!(
        "Empty buffers overlap {overlap} of {known} input frames in the gaps with known positions. Play the recording to check for silence."
    ))
}

fn pause_guidance(ui: &mut Ui, missing: [u64; 2], inputs: &[studio_recorder::InputDiagnostics; 2]) {
    for (i, (name, action)) in PAUSE_ROUTES.into_iter().enumerate() {
        if missing[i] > 0
            && let Some(timing) = inputs[i].timing.as_ref()
            && let Some(count) = stream_pauses(timing)
        {
            let noun = if count == 1 { "gap" } else { "gaps" };
            ui.label(format!(
                "{name}  ·  {count} timestamp {noun} with a PipeWire stream pause before mixing. {action}"
            ));
            if let Some(hint) = pause_empty_hint(timing) {
                ui.label(hint);
            }
        }
    }
}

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
const PLAYER_BUFFER_HINT: &str = "Keep your recording source playing. Try a larger buffer in the player if available. This may increase playback latency.";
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
        text.push('\n');
        text.push_str(PLAYER_BUFFER_HINT);
    }
    text
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
pub(super) fn preview_hover_periods(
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
                {
                    let lengths = signal.input_packet_lengths();
                    let periods = preview_hover_periods(
                        lengths.map(|item| item.map(|v| v.latest)),
                        snapshot.missing,
                        signal.audio_latency(),
                        signal.linux_quantum_lock(),
                    );
                    ui.add(eframe::egui::Label::new(periods).wrap());
                    let history =
                        steady::preview_history(lengths, snapshot.missing, snapshot.through);
                    if !history.is_empty() {
                        ui.add(eframe::egui::Label::new(history).wrap());
                    }
                }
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
            let lengths = _signal.input_packet_lengths();
            let latest = lengths.map(|item| item.map(|v| v.latest));
            writeln!(report, "\nLatest input  ·  {}", super::packet_label(latest)).unwrap();
            report.push_str(&preview_periods(
                latest,
                snapshot.missing,
                _signal.audio_latency(),
                _signal.linux_quantum_lock(),
            ));
            let history = steady::preview_history(lengths, snapshot.missing, snapshot.through);
            if !history.is_empty() {
                report.push('\n');
                report.push_str(&history);
            }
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
        #[cfg(windows)]
        if let Some(notice) = take.saved_playback_notice {
            ui.add(eframe::egui::Label::new(super::RichText::new(notice).size(12.0)).wrap());
        }
        take.gap_comparison.show(ui);
        if let Some(clip) = take.master_clipping() {
            let text = format!("Mix clipped  ·  First at {}", audio_time(clip.first));
            ui.add(eframe::egui::Label::new(super::RichText::new(text).size(12.0).color(super::CORAL)).wrap())
                .on_hover_text("From the first recorded audio sample across all segments. Lower one or both volumes before the next take.");
        }
        if let Some(total) = take.saved_incomplete_frames().filter(|&n| n > 0) {
            let text = format!("Input gaps  ·  {} ms total", total.div_ceil(48));
            ui.label(super::RichText::new(text).size(12.0).color(super::AMBER))
                .on_hover_ui(|ui| {
                    ui.label("Time missing one or both inputs before volume changes. Overlapping gaps count once.");
                    if let Some(inputs) = &take.saved_inputs {
                        if let Some(text) = waiting::summary(take.missing, inputs) {
                            ui.label(text);
                        }
                        pause_guidance(ui, take.missing, inputs);
                        if let Some(rates) = take.gap_comparison.saved_rates(take) {
                            ui.label(rates);
                        }
                        if let Some(text) = &take.saved_shared_reads {
                            ui.label(text);
                        }
                        if let Some(text) = buffer_gap_summary(take) {
                            ui.label(text);
                        }
                        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                        playback_guidance(
                            ui,
                            take.missing,
                            inputs,
                            take.take_latency,
                            take.published_input_holes,
                            take.saved_period_request,
                        );
                    }
                });
            if let Some(gap) = &take.saved_incomplete_gap
                && let Some(time) = self.saved_gap_time(gap, total)
            {
                ui.add(eframe::egui::Label::new(super::RichText::new(time).size(12.0).color(super::MUTED)).wrap())
                    .on_hover_text("Listen near this time in the full mix. The missing input can change during the gap. Individual MP4 files have their own timelines.");
                self.viewer.input_gap(ui, files, false);
            }
        }
    }

    pub(super) fn audio_report(&self) -> String {
        let mut report = String::from(
            "Saved take input coverage (48 kHz stereo, before volume)\n\
             Time starts at the first mixed block across all segments. Frame ranges exclude the end.\n\
             Overlap is already included in each input total.",
        );
        let take = &self.recorder;
        #[cfg(windows)]
        if let Some(notice) = take.saved_playback_notice {
            write!(report, "\n{notice}").unwrap();
        }
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        if take.saved_short_audio_slice {
            report.push_str(SHORT_SLICE_REQUEST);
        }
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        if take.saved_period_request {
            report.push_str("\nRequested a steady PipeWire period during preview and recording.");
            if let Some(tip) = steady::short_period(take) {
                write!(report, "\n{tip}").unwrap();
            }
        } else if let Some(tip) = steady_period_tip(take) {
            write!(report, "\n{tip}").unwrap();
        }
        if let Some(total) = take.saved_incomplete_frames() {
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            append_audio_cpus(&mut report, take.saved_audio_cpus_at_open, take.saved_audio_cpus);
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            append_worker_timing(
                &mut report,
                take.saved_worker_timing,
                take.recording_worker_timing,
            );
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            if let Some(playout) = &take.saved_playout {
                write!(report, "\n{playout}").unwrap();
            }
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            if let Some(files) = take.saved_files() {
                super::aac_preroll::append_notice(
                    &mut report,
                    take.saved_aac_preroll,
                    files.count.get(),
                );
            }
            if let Some(rates) = take.gap_comparison.saved_rates(take) {
                write!(report, "\n{rates}").unwrap();
            }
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
        if let Some(inputs) = &take.saved_inputs
            && let Some(text) = waiting::summary(take.missing, inputs)
        {
            write!(report, "\n{text}").unwrap();
        }
        for (i, name) in ["System audio", "Microphone"].iter().enumerate() {
            if let Some(inputs) = &take.saved_inputs {
                append_input(&mut report, name, take.missing[i], &inputs[i]);
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                append_playback_hint(&mut report, name, &inputs[i], take.take_latency, take.published_input_holes.map(|pair| pair[i]), take.saved_period_request);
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
        if let Some(text) = &take.saved_shared_reads {
            write!(report, "\n{text}").unwrap();
        }
        if let Some(text) = buffer_gap_summary(take) {
            write!(report, "\n{text}").unwrap();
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

fn append_missing_blocks(report: &mut String, inputs: &[studio_recorder::InputDiagnostics; 2]) {
    for (name, input) in ["System audio", "Microphone"].into_iter().zip(inputs) {
        let [a, b, c, full] = input.activity.missing_blocks;
        let gaps = input.gaps;
        let total = u128::from(gaps.expired) + u128::from(gaps.holes) + u128::from(gaps.underrun);
        let [low, mid, high, all] = [a, b, c, full].map(u128::from);
        let min = low + 240 * mid + 360 * high + 480 * all;
        let max = 239 * low + 359 * mid + 479 * high + 480 * all;
        if total != 0 && (min..=max).contains(&total) {
            write!(
                report,
                "\nIncomplete 10 ms blocks  ·  {name}  ·  {a} missing 1–239 frames, {b} missing 240–359, {c} missing 360–479, {full} entirely missing (before volume, may include unsaved audio)"
            )
            .unwrap();
        }
    }
}

#[test]
fn incomplete_mix_blocks_require_consistent_missing_frame_totals() {
    let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
    inputs[1].activity.missing_blocks = [1, 1, 1, 1];
    for (total, expected) in [(0, false), (1080, false), (1081, true), (1557, true), (1558, false)] {
        inputs[1].gaps.holes = total;
        let mut text = String::new();
        append_missing_blocks(&mut text, &inputs);
        assert_eq!(text.contains("Microphone"), expected);
        assert!(!text.contains("System audio"));
    }
    inputs[1].activity.missing_blocks = [u64::MAX; 4];
    let mut text = String::new();
    append_missing_blocks(&mut text, &inputs);
    assert!(text.is_empty());
}

fn append_activity(report: &mut String, inputs: &[studio_recorder::InputDiagnostics; 2]) {
    append_missing_blocks(report, inputs);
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

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
pub(super) fn preview_cpu_hint(ui: &mut Ui, action: Option<super::RecordingAction>, opened: Option<u32>) {
    if action == Some(super::RecordingAction::Start) && opened == Some(1) {
        let text = super::RichText::new("Audio opened with one logical CPU available.").color(super::AMBER);
        ui.add(eframe::egui::Label::new(text).wrap())
            .on_hover_text("If audio cuts out, check whether your launcher limits CPUs and try again with normal desktop settings. This count was measured when preview opened.");
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn preview_cpu_hint_only_appears_before_start_for_one_cpu() {
    use super::RecordingAction::{Start, Stop};
    use eframe::egui;
    let ctx = egui::Context::default();
    for action in [None, Some(Start), Some(Stop)] {
        for cpus in [None, Some(1), Some(4)] {
            let mut frame = ctx.run_ui(egui::RawInput::default(), |ui| preview_cpu_hint(ui, action, cpus));
            frame.textures_delta.clear();
            let visible = frame.shapes.iter().any(|s| matches!(&s.shape,
                egui::Shape::Text(t) if t.galley.text().contains("one logical CPU")));
            assert_eq!(visible, action == Some(Start) && cpus == Some(1));
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_last_packets(report: &mut String, offsets: Option<[i128; 2]>) {
    let Some(offsets) = offsets else { return };
    for (name, ns) in ["System audio", "Microphone"].into_iter().zip(offsets) {
        write!(report, "\nLast packet  ·  {name}  ·  Received ").unwrap();
        if ns == 0 {
            report.push_str("as audio capture stopped.");
            continue;
        }
        let direction = if ns > 0 { "before" } else { "after" };
        let distance = ns.unsigned_abs();
        if distance < 1000 {
            report.push_str("less than 0.001");
        } else {
            write!(report, "{:.3}", distance as f64 / 1_000_000.0).unwrap();
        }
        write!(report, " ms {direction} audio capture stopped.").unwrap();
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn interrupted_packets_keep_delivery_order_and_missing_values() {
    let mut report = String::new();
    append_last_packets(&mut report, None);
    assert!(report.is_empty());
    append_last_packets(&mut report, Some([1_000_500_000, -1_250_000]));
    assert!(report.contains("System audio  ·  Received 1000.500 ms before"));
    assert!(report.contains("Microphone  ·  Received 1.250 ms after"));
    report.clear();
    append_last_packets(&mut report, Some([0, -10]));
    assert!(report.contains("Received as audio capture stopped."));
    assert!(report.contains("less than 0.001 ms after"));
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn worker_rate(count: u64, elapsed_ns: u128, scale: u32) -> String {
    let scaled = u128::from(count) * u128::from(scale) * 100;
    if count > 0 && scaled < elapsed_ns {
        return String::from("<0.01");
    }
    let rounded = (scaled + elapsed_ns / 2) / elapsed_ns;
    format!("{}.{:02}", rounded / 100, rounded % 100)
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_worker_timing(
    report: &mut String,
    lifetime: Option<studio_platform::linux::audio::DispatchTiming>,
    recording: Option<studio_platform::linux::audio::DispatchTiming>,
) {
    let ms = |ns| std::time::Duration::from_nanos(ns).as_secs_f64() * 1000.0;
    for (scope, timing) in [
        ("including preview", lifetime),
        ("after preview", recording),
    ] {
        let Some(t) = timing else { continue };
        write!(
            report,
            "\nAudio worker {scope}  ·  {:.3} ms elapsed, {:.3} ms CPU, {:.3} ms runnable wait",
            t.elapsed.as_secs_f64() * 1000.0,
            ms(t.runtime_ns),
            ms(t.runnable_wait_ns)
        )
        .unwrap();
        if t.runnable_wait_ns == 0 {
            report.push_str(" (kernel wait accounting may be off)");
        }
        // Each schedstat snapshot has its own denominator. The lifetime
        // includes preview and must never stand in for the recording window.
        if !t.elapsed.is_zero() {
            let elapsed = t.elapsed.as_nanos();
            let wait = if t.runnable_wait_ns == 0 {
                "unavailable".to_owned()
            } else {
                format!("{} ms/s", worker_rate(t.runnable_wait_ns, elapsed, 1_000))
            };
            write!(
                report,
                "\n  CPU {} ms/s  ·  Runnable wait {wait}  ·  {} scheduling slices/s",
                worker_rate(t.runtime_ns, elapsed, 1_000),
                worker_rate(t.timeslices, elapsed, 1_000_000_000),
            )
            .unwrap();
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn audio_worker_timing_keeps_unknown_separate_from_zero() {
    let mut report = String::new();
    append_worker_timing(&mut report, None, None);
    assert!(report.is_empty());
    let mut timing = studio_platform::linux::audio::DispatchTiming {
        elapsed: std::time::Duration::from_millis(1050),
        runtime_ns: 2_314_000,
        runnable_wait_ns: 0,
        timeslices: 30,
    };
    append_worker_timing(&mut report, Some(timing), None);
    assert!(!report.contains("after preview"));
    assert!(report.contains("1050.000 ms elapsed, 2.314 ms CPU, 0.000 ms runnable wait"));
    assert!(report.contains("accounting may be off"));
    report.clear();
    timing.runnable_wait_ns = 1_123_000;
    append_worker_timing(&mut report, None, Some(timing));
    assert!(!report.contains("including preview"));
    assert!(report.contains("Audio worker after preview"));
    assert!(report.contains("1.123 ms runnable wait"));
    assert!(
        report.ends_with("CPU 2.20 ms/s  ·  Runnable wait 1.07 ms/s  ·  28.57 scheduling slices/s")
    );
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn audio_worker_rates_use_each_snapshot_and_skip_empty_intervals() {
    use std::time::Duration;
    use studio_platform::linux::audio::DispatchTiming;

    let lifetime = DispatchTiming {
        elapsed: Duration::from_secs(10),
        runtime_ns: 1_000_000,
        runnable_wait_ns: 0,
        timeslices: 65,
    };
    let recording = DispatchTiming {
        elapsed: Duration::from_secs(2),
        runtime_ns: 1,
        runnable_wait_ns: 0,
        timeslices: 10,
    };
    let mut report = String::new();
    append_worker_timing(&mut report, Some(lifetime), Some(recording));
    let (before, after) = report.split_once("Audio worker after preview").unwrap();
    assert!(
        before.contains("CPU 0.10 ms/s  ·  Runnable wait unavailable  ·  6.50 scheduling slices/s")
    );
    assert!(
        after.contains("CPU <0.01 ms/s  ·  Runnable wait unavailable  ·  5.00 scheduling slices/s")
    );
    report.clear();
    append_worker_timing(
        &mut report,
        None,
        Some(DispatchTiming {
            elapsed: Duration::ZERO,
            ..recording
        }),
    );
    assert!(report.contains("0.000 ms elapsed"));
    assert!(!report.contains("ms/s"));
    assert!(!report.contains("slices/s"));
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn print_retry_returns(inputs: &[studio_recorder::InputDiagnostics; 2]) {
    // Snapshot the worker before opening the archived report. Only counters
    // cross the test boundary, never PCM, folder names or host timestamps.
    for (name, input) in ["system", "microphone"].into_iter().zip(inputs) {
        let timing = input.timing.unwrap();
        let graph = timing.graph.unwrap();
        let mut line = format!(
            "Lite return counts {name} {} {} {} {}",
            timing.gaps, graph.empty_marked, graph.empty_zero_returns, graph.empty_zero_return_frames
        );
        if let Some(read) = graph.first_empty_zero_read {
            write!(
                line,
                " {} {} {} {}",
                read.zero, read.signal, read.missing, read.unchecked
            )
            .unwrap();
        }
        if let Some(accepted) = graph.first_empty_zero_accepted {
            let outcome = if accepted { "accepted" } else { "rejected" };
            write!(line, " {outcome}").unwrap();
        }
        println!("{line}");
        let mut line = format!("Lite retry repeats {name}");
        if let Some(t) = timing.dequeue {
            write!(line, " {}", t.rejected_repeat_after_gap).unwrap();
            if let Some(first) = t.first_repeat {
                write!(
                    line,
                    " {} {} {}",
                    first.equal, first.different, first.unavailable
                )
                .unwrap();
            }
            if let Some(first) = t.first_repeat_timing {
                let graph = first.graph_step.map_or("none".into(), |v| v.to_string());
                let stream = first.stream_step.map_or("none".into(), |v| v.to_string());
                println!(
                    "Lite stopped interval {name} {} {} {graph} {stream}",
                    first.dequeue.as_nanos(),
                    first.delivery.as_nanos()
                );
                if let Some(sample) = first.dispatch {
                    println!(
                        "Lite stopped dispatch {name} {} {}",
                        sample.same_dispatch, sample.queue_change
                    );
                }
            }
        } else {
            line.push_str(" unavailable");
        }
        println!("{line}");
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn check_worker_timing(report: &str, signal: &studio_recorder::Control) {
    let timing = signal.audio_worker_timing();
    let recording = signal.recording_worker_timing();
    if std::env::var_os("RUSTSTUDIO_PRIVATE_CHECK_WORKER_TIMING").is_some() {
        if signal.frames() > 0 {
            let playout = signal.playout_report().expect("recording wake summary");
            assert_eq!(report.matches(playout).count(), 1);
            for line in playout.lines() {
                println!("Lite {line}");
            }
        }
        let summary = signal.mix_interruption_report().unwrap_or_default();
        for prefix in [
            "Longest recovered wait in full mix at 48 kHz:",
            "Recovered wait loss at 48 kHz:",
            "Continuous coverage after last miss in this wait",
            "Stable return leading zeros before gain",
            "System audio received silence before gain",
            "Microphone received silence before gain",
            "Stable 10 ms after longest recovered wait",
            "Saved return at 48 kHz:",
        ] {
            let lines: Vec<_> = report.lines().filter(|s| s.starts_with(prefix)).collect();
            let expected: Vec<_> = summary.lines().filter(|s| s.starts_with(prefix)).collect();
            assert_eq!(lines, expected);
            if let [line] = lines.as_slice() {
                println!("Lite {line}");
            }
        }
        if summary.contains("Longest recovered wait in full mix") {
            let saved = signal.published_mix_range().expect("confirmed recording");
            println!("Lite return mix bounds {} {}", saved.start, saved.end);
        }
        let t = timing.expect("Linux worker scheduling counters");
        assert!(!t.elapsed.is_zero() && t.runtime_ns > 0 && t.timeslices > 0);
        let r = recording.expect("audio worker reset after preview");
        assert!(r.elapsed < t.elapsed && !r.elapsed.is_zero());
        assert!(r.runtime_ns > 0 && r.runtime_ns <= t.runtime_ns);
        assert!(r.runnable_wait_ns <= t.runnable_wait_ns);
        assert!(r.timeslices > 0 && r.timeslices <= t.timeslices);
        println!(
            "Lite worker timing ns {} {} {} {} {} {}",
            t.elapsed.as_nanos(),
            t.runtime_ns,
            t.runnable_wait_ns,
            r.elapsed.as_nanos(),
            r.runtime_ns,
            r.runnable_wait_ns
        );
    }
    let mut packets = String::new();
    if report.starts_with("Interrupted take audio  ·") {
        let offsets = signal.last_delivery_to_stop_ns();
        if std::env::var_os("RUSTSTUDIO_PRIVATE_CHECK_WORKER_TIMING").is_some() {
            let [left, right] = offsets.expect("both final audio packet times");
            println!("Lite last packets ns {left} {right}");
        }
        append_last_packets(&mut packets, offsets);
    }
    assert_eq!(
        report.matches("Last packet  ·").count(),
        if packets.is_empty() { 0 } else { 2 }
    );
    assert!(report.contains(&packets));
    let mut expected = String::new();
    append_worker_timing(&mut expected, timing, recording);
    assert_eq!(
        report.matches("Audio worker after preview").count(),
        usize::from(recording.is_some())
    );
    assert_eq!(
        report.matches("Audio worker including preview").count(),
        usize::from(timing.is_some())
    );
    assert!(report.contains(&expected));
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_audio_cpus(report: &mut String, opened: Option<u32>, cpus: Option<u32>) {
    if let Some(n) = opened {
        write!(report, "\nAudio worker at open  ·  Allowed logical CPUs {n}").unwrap();
    }
    if let Some(n) = cpus {
        write!(report, "\nAudio worker at stop  ·  Allowed logical CPUs {n}").unwrap();
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn audio_worker_snapshots_are_independent() {
    for opened in [None, Some(4)] {
        for stopped in [None, Some(1)] {
            let mut text = String::new();
            append_audio_cpus(&mut text, opened, stopped);
            assert_eq!(text.contains("at open  ·  Allowed logical CPUs 4"), opened.is_some());
            assert_eq!(text.contains("at stop  ·  Allowed logical CPUs 1"), stopped.is_some());
            assert_eq!(text.matches("Allowed logical CPUs").count(),
                       usize::from(opened.is_some()) + usize::from(stopped.is_some()));
        }
    }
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
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if control.short_audio_slice() {
        report.push_str(SHORT_SLICE_REQUEST);
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if control.linux_quantum_lock() {
        report.push_str("\nRequested a steady PipeWire period during preview and recording.");
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    super::aac_preroll::append_notice(
        &mut report,
        control.linux_aac_edits(),
        control.completed_segments(),
    );
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    append_audio_cpus(&mut report, control.audio_cpus_at_open(), control.audio_cpus_at_stop());
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    append_worker_timing(
        &mut report,
        control.audio_worker_timing(),
        control.recording_worker_timing(),
    );
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if let Some(playout) = control.playout_report() {
        write!(report, "\n{playout}").unwrap();
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    append_last_packets(&mut report, control.last_delivery_to_stop_ns());
    let Some(inputs) = inputs else {
        return Some(report);
    };
    if let Some(returns) = control.mix_interruption_report() {
        write!(report, "\n{returns}").unwrap();
    }
    if let Some(text) = waiting::summary(control.missing_audio_frames(), &inputs) {
        write!(report, "\n{text}").unwrap();
    }
    let positions = control.pre_gap_zero_publications();
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    let published = control.published_input_buffer_holes();
    for ((i, input), position) in inputs.iter().enumerate().zip(positions) {
        let name = ["System audio", "Microphone"][i];
        append_before_gap(&mut report, name, input.before_gap_zeros, position);
        append_timing(&mut report, name, input);
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        append_playback_hint(&mut report, name, input, control.audio_latency(), published.map(|pair| pair[i]), control.linux_quantum_lock());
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
    if std::env::var_os("RUSTSTUDIO_PRIVATE_RETRY_VISIBILITY").is_some() {
        let inputs = control.input_diagnostics().unwrap();
        print_retry_returns(&inputs);
        for line in audio.lines() {
            if line.starts_with("Input timestamp gaps  ·")
                || line.starts_with("Rejected repeated starts  ·")
                || line.starts_with("First rejected repeat  ·")
                || line.starts_with("Return to first rejected repeat  ·")
                || line.starts_with("First repeat dispatch  ·")
            {
                println!("Lite failed {line}");
            }
        }
    }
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

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
struct ShortPackets {
    minimum: u64,
    maximum: u64,
    compare_playback: bool,
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
impl ShortPackets {
    fn duration(&self) -> String {
        let lo = self.minimum as f64 / 48.0;
        let hi = self.maximum as f64 / 48.0;
        if self.minimum == self.maximum {
            format!("{} frames ({hi:.2} ms)", self.maximum)
        } else {
            format!("{}–{} frames ({lo:.2}–{hi:.2} ms)", self.minimum, self.maximum)
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn short_packets(
    input: &studio_recorder::InputDiagnostics,
    request: studio_platform::linux::audio::AudioLatency,
) -> Option<ShortPackets> {
    let timing = input.timing.as_ref()?;
    let (minimum, maximum) = comparison::packet_range(*timing)?;
    if input.gaps.holes == 0 || timing.gaps == 0 || maximum >= request as u64 {
        return None;
    }
    Some(ShortPackets {
        minimum,
        maximum,
        compare_playback: stream_pauses(timing) != Some(timing.gaps),
    })
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
const STEADY_PLAYBACK_HINT: &str = "Pause other low-latency playback before starting the next preview. Compare packet sizes and input gaps.";

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn playback_guidance(
    ui: &mut Ui,
    missing: [u64; 2],
    inputs: &[studio_recorder::InputDiagnostics; 2],
    request: studio_platform::linux::audio::AudioLatency,
    published_holes: Option<[u64; 2]>,
    steady_requested: bool,
) {
    let mut compare = false;
    for (i, (name, _)) in PAUSE_ROUTES.into_iter().enumerate() {
        if missing[i] > 0
            && published_holes.is_none_or(|pair| pair[i] > 0)
            && let Some(packets) = short_packets(&inputs[i], request)
            && packets.compare_playback
        {
            if !compare {
                ui.label(format!(
                    "Requested per input  ·  {} frames ({:.2} ms)",
                    request as u32,
                    f64::from(request as u32) / 48.0
                ));
            }
            let mut line = format!("{name}  ·  {} per packet.", packets.duration());
            if let Some(saved) = published_holes.map(|pair| pair[i])
                && saved <= inputs[i].gaps.holes
                && inputs[i].gaps.holes <= missing[i]
            {
                write!(
                    line,
                    " Buffer gaps within saved video total {:.2} ms.",
                    saved as f64 / 48.0
                )
                .unwrap();
            }
            ui.label(line);
            compare = true;
        }
    }
    if compare {
        ui.label(if steady_requested {
            STEADY_PLAYBACK_HINT
        } else {
            "Try another recording with other low-latency playback paused. Compare the input gaps."
        });
    }
}

// Use the request frozen for this take. Changing the next preview's latency
// must not change the interpretation of an earlier input gap.
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_playback_hint(
    report: &mut String,
    name: &str,
    input: &studio_recorder::InputDiagnostics,
    request: studio_platform::linux::audio::AudioLatency,
    published_holes: Option<u64>,
    steady_requested: bool,
) {
    let Some(timing) = input.timing else { return };
    let gaps = input.gaps;
    if gaps.holes == 0 && gaps.expired == 0 && gaps.underrun == 0 {
        return;
    }
    // A short packet does not explain a route interruption. Retain the
    // measurements even when every timestamp gap had a pause marker.
    let pauses = stream_pauses(&timing);
    if pauses.is_some()
        && let Some((_, action)) = PAUSE_ROUTES.iter().find(|(label, _)| *label == name)
    {
        write!(report, "\nPipeWire stream pause  ·  {name}  ·  {action}").unwrap();
    }
    if let Some(packets) = short_packets(input, request) {
        write!(
            report,
            "\nPacket duration  ·  {name}  ·  {}  ·  Requested {:.2} ms",
            packets.duration(),
            f64::from(request as u32) / 48.0
        )
        .unwrap();
        write!(
            report,
            "\nShort PipeWire packets  ·  {name}  ·  Longest {} frames, requested {}.",
            packets.maximum, request as u32
        )
        .unwrap();
        if published_holes == Some(0) {
            report.push_str(" All buffer gaps for this input were outside saved video.");
        } else if packets.compare_playback {
            if steady_requested {
                report.push(' ');
                report.push_str(STEADY_PLAYBACK_HINT);
            } else {
                report.push_str(" Compare input gaps with other low-latency playback paused.");
            }
        }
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

// Use the same raw packet population for both rates. The complement of
// a forward jump includes overlaps and repeated timestamps.
fn append_late_comparisons(report: &mut String, name: &str, timing: &studio_recorder::InputTiming) {
    let Some(t) = timing.dequeue else { return };
    let gaps = timing.gaps;
    let Some(others) = t.packets.checked_sub(1).and_then(|n| n.checked_sub(gaps)) else {
        return;
    };
    if gaps == 0 || others == 0 || timing.packet_sizes.is_some_and(|s| s.packets != t.packets) {
        return;
    }
    for (label, total, during) in [
        ("Late packet retrieval", t.late, t.late_with_gap),
        (
            "Late mixer delivery",
            t.delivery_late,
            t.delivery_late_with_gap,
        ),
    ] {
        let Some(other) = total.checked_sub(during) else {
            continue;
        };
        if during <= gaps && other <= others {
            write!(
                report,
                "\n{label}  ·  {name}  ·  {during} of {gaps} intervals with a timestamp gap, {other} of {others} without (over 2 ms late)"
            )
            .unwrap();
        }
    }
}

// Exactly two changes with equal endpoints imply three constant-length runs.
// Count raw packets only. The middle run can include rejected input or preview.
fn packet_return(timing: studio_recorder::InputTiming) -> Option<(u64, u64, u64)> {
    let sizes = timing.packet_sizes?;
    let [first, last] = timing.graph?.packet_endpoints?;
    if sizes.changes != 2 || first != last {
        return None;
    }
    let (low, high) = comparison::packet_range(timing)?;
    let middle = if first == high {
        low
    } else if first == low {
        high
    } else {
        return None;
    };
    let base = u128::from(first) * u128::from(sizes.packets);
    let delta = base.abs_diff(u128::from(sizes.raw_frames));
    let step = u128::from(high - low);
    if !delta.is_multiple_of(step) {
        return None;
    }
    let count = u64::try_from(delta / step).ok()?;
    (1..=sizes.packets - 2)
        .contains(&count)
        .then_some((first, middle, count))
}

fn append_packet_return(report: &mut String, name: &str, (first, middle, count): (u64, u64, u64)) {
    let unit = if count == 1 { "packet" } else { "packets" };
    write!(
        report,
        "\nRaw packet lengths  ·  {name}  ·  {first} → {middle} → {first} frames  ·  {count} {unit} at {middle} frames before mixing"
    )
    .unwrap();
}

fn append_timing(report: &mut String, name: &str, input: &studio_recorder::InputDiagnostics) {
    if let Some(timing) = input.timing {
        if let Some(sequence) = packet_return(timing) {
            append_packet_return(report, name, sequence);
        }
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
                if let Some(count) = stream_pauses(&timing) {
                    write!(report, "  ·  {count} with a PipeWire stream pause").unwrap();
                }
            }
            let zeros = graph.empty_zero_returns;
            let frames = graph.empty_zero_return_frames;
            let valid_zeros = (1..=graph.empty_marked).contains(&zeros)
                && graph.empty_marked <= timing.gaps.saturating_sub(graph.unmarked)
                && frames >= u128::from(zeros);
            if valid_zeros {
                write!(
                    report,
                    "  ·  First packet entirely zero after {zeros} of {} EMPTY-marked gaps ({frames} raw frames before clock acceptance, separate from missing frames)",
                    graph.empty_marked
                )
                .unwrap();
            }
            let runs = graph.gap_runs;
            let longest = graph.longest_gap_run;
            // Each other run accounts for at least one gap. Validate the
            // upper bound too, including when the snapshot is incomplete.
            if timing.gaps > 1
                && (1..=timing.gaps).contains(&runs)
                && longest <= timing.gaps - runs + 1
                && u128::from(runs) * u128::from(longest) >= u128::from(timing.gaps)
            {
                write!(report, "  ·  Gap runs {runs}, longest {longest} in a row").unwrap();
            }
            if valid_zeros && let Some(read) = graph.first_empty_zero_read {
                let total = [read.zero, read.signal, read.missing, read.unchecked]
                    .into_iter()
                    .map(u128::from)
                    .sum::<u128>();
                if total > 0
                    && total + u128::from(zeros - 1) <= frames
                    && (zeros > 1 || total == frames)
                {
                    write!(
                        report,
                        "\nFirst all-zero return positions  ·  {name}  ·  Before gain {} zero, {} with signal, {} missing, {} unchecked",
                        read.zero, read.signal, read.missing, read.unchecked
                    )
                    .unwrap();
                    if let Some(accepted) = graph.first_empty_zero_accepted {
                        let verdict = if accepted { "accepted" } else { "rejected" };
                        write!(
                            report,
                            "\nFirst all-zero return clock  ·  {name}  ·  {verdict}"
                        )
                        .unwrap();
                    }
                }
            }
            let count = graph.unmarked;
            let total = graph.unmarked_gap_frames;
            let widest = graph.widest_unmarked_frames;
            let min = studio_core::audio::TIMESTAMP_TOLERANCE + 1;
            if (1..=timing.gaps).contains(&count)
                && graph.pause_marked <= timing.gaps - count
                && (min..=timing.widest_frames).contains(&widest)
                && (count < timing.gaps || widest == timing.widest_frames)
                && total >= u128::from(widest) + u128::from(count - 1) * u128::from(min)
                && total <= u128::from(count) * u128::from(widest)
            {
                write!(
                    report,
                    "\nGaps without a discontinuity flag  ·  {name}  ·  {total} raw frames before mixing, widest {widest} frames"
                )
                .unwrap();
            }
            let frames = graph.pause_gap_frames;
            if let Some(count) = stream_pauses(&timing)
                && frames >= u128::from(count)
                && frames <= u128::from(count) * u128::from(timing.widest_frames)
                && (count < timing.gaps || frames >= u128::from(timing.widest_frames))
            {
                write!(
                    report,
                    "\nPause-marked gaps  ·  {name}  ·  {frames} raw frames before mixing (full gap widths, may overlap EMPTY)"
                )
                .unwrap();
                let shared = graph.pause_empty_marked;
                let known = graph.pause_empty_positioned;
                let overlap = graph.pause_empty_overlap;
                if (1..=count).contains(&shared)
                    && known <= frames
                    && known <= u128::from(shared) * u128::from(timing.widest_frames)
                    && overlap <= known
                {
                    write!(report, "\nPause and EMPTY  ·  {name}  ·  {shared} of {count} pause-marked gaps also flagged EMPTY").unwrap();
                    if known == 0 {
                        report.push_str("  ·  EMPTY extent unknown");
                    } else {
                        write!(report, "  ·  EMPTY overlaps {overlap} of {known} raw gap frames with known positions").unwrap();
                    }
                }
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
            if t.rejected_repeat_after_gap > 0 {
                write!(
                    report,
                    "\nRejected repeated starts  ·  {name}  ·  {} immediately after a one-packet gap. Each repeated the previous start and length. Counted separately from missing audio.",
                    t.rejected_repeat_after_gap
                )
                .unwrap();
                if let Some(first) = t.first_repeat {
                    write!(
                        report,
                        "\nFirst rejected repeat  ·  {name}  ·  Compared with buffered audio at rejection  ·  {first}"
                    )
                    .unwrap();
                }
                if let Some(interval) = t.first_repeat_timing {
                    write!(
                        report,
                        "\nReturn to first rejected repeat  ·  {name}  ·  {interval}"
                    )
                    .unwrap();
                    if let Some(sample) = interval.dispatch {
                        write!(report, "\nFirst repeat dispatch  ·  {name}  ·  {sample}").unwrap();
                    }
                }
            }
            write!(
                report,
                "\nPipeWire dequeue  ·  {name}  ·  {} packets, {} intervals over 2 ms late ({} with timestamp gaps), max excess {} us, max handoff {} us, backlog {} packets, peak {} buffers",
                t.packets, t.late, t.late_with_gap, t.max_excess.as_micros(), t.max_handoff.as_micros(),
                t.backlog_packets, t.peak_buffers
            )
            .unwrap();
            append_late_comparisons(report, name, &timing);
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
    fn suggest_steady_period_only_for_a_matching_saved_gap() {
        use crate::{draw, egui};
        use studio_recorder::{GraphGaps, InputDiagnostics, InputPacketSizes, InputTiming};

        let mut app = Desktop::new(false);
        let mut input = InputDiagnostics::default();
        input.gaps.holes = 384;
        input.timing = Some(InputTiming {
            gaps: 1,
            widest_frames: 384,
            graph: Some(GraphGaps {
                packet_endpoints: Some([512, 512]),
                ..Default::default()
            }),
            packet_sizes: Some(InputPacketSizes {
                packets: 4,
                raw_frames: 1280,
                rejected_frames: 0,
                minimum: 128,
                maximum: 512,
                changes: 2,
            }),
            ..Default::default()
        });
        let take = &mut app.recorder;
        take.saved_inputs = Some([InputDiagnostics::default(), input]);
        take.missing = [0, 384];
        for holes in [None, Some([0, 0]), Some([384, 0]), Some([0, 385])] {
            take.published_input_holes = holes;
            assert!(steady_period_tip(take).is_none());
        }
        take.published_input_holes = Some([0, 384]);
        let hint = steady_period_tip(take).unwrap();
        assert!(hint.starts_with("Microphone had gaps"));
        let saved = app.audio_report();
        assert_eq!(saved.matches(&hint).count(), 1);
        let ctx = egui::Context::default();
        let visible = |app: &mut Desktop| {
            let (frame, _) = draw(&ctx, app, None, false);
            frame.shapes.iter().any(|item| {
                matches!(&item.shape, egui::Shape::Text(label) if label.galley.text() == hint)
            })
        };
        assert!(visible(&mut app));
        crate::retry::click_text(&ctx, &mut app, "Keep audio period steady");
        assert!(app.recorder.hold_period);
        assert!(!visible(&mut app));
        assert_eq!(app.audio_report(), saved);

        let take = &mut app.recorder;
        take.saved_period_request = true;
        assert!(steady_period_tip(take).is_none());
        take.saved_period_request = false;
        take.saved_inputs = Some([input; 2]);
        take.missing = [384; 2];
        take.published_input_holes = Some([384; 2]);
        assert!(steady_period_tip(take).unwrap().starts_with("Both inputs"));
        input
            .timing
            .as_mut()
            .unwrap()
            .graph
            .as_mut()
            .unwrap()
            .pause_marked = 1;
        take.saved_inputs = Some([input; 2]);
        assert!(steady_period_tip(take).is_none());
        let graph = input.timing.as_mut().unwrap().graph.as_mut().unwrap();
        graph.pause_marked = 0;
        graph.packet_endpoints = Some([128, 128]);
        take.saved_inputs = Some([input; 2]);
        assert!(steady_period_tip(take).is_none());
    }

    #[test]
    fn packet_returns_require_three_runs_and_consistent_raw_totals() {
        use studio_recorder::{GraphGaps, InputPacketSizes, InputTiming};
        let timing = |ends, changes, raw_frames| InputTiming {
            graph: Some(GraphGaps {
                packet_endpoints: ends,
                ..Default::default()
            }),
            packet_sizes: Some(InputPacketSizes {
                packets: 5,
                raw_frames,
                rejected_frames: 128,
                minimum: 128,
                maximum: 512,
                changes,
            }),
            ..Default::default()
        };
        let short = Some([512, 512]);
        let long = Some([128, 128]);
        assert_eq!(packet_return(timing(short, 2, 1408)), Some((512, 128, 3)));
        assert_eq!(packet_return(timing(long, 2, 1024)), Some((128, 512, 1)));
        for invalid in [
            timing(None, 2, 1408),
            timing(Some([512, 128]), 2, 1408),
            timing(Some([256, 256]), 2, 1408),
            timing(short, 1, 1408),
            timing(short, 4, 1408),
            timing(short, 2, 1409),
            timing(short, 2, 1024),
        ] {
            assert_eq!(packet_return(invalid), None);
        }
    }

    #[test]
    fn packet_return_stays_with_the_measured_input_until_the_next_take() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputPacketSizes, InputTiming};
        let mut app = Desktop::new(false);
        let mic = InputDiagnostics {
            timing: Some(InputTiming {
                graph: Some(GraphGaps {
                    packet_endpoints: Some([512, 512]),
                    ..Default::default()
                }),
                packet_sizes: Some(InputPacketSizes {
                    packets: 4,
                    raw_frames: 1280,
                    rejected_frames: 128,
                    minimum: 128,
                    maximum: 512,
                    changes: 2,
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        app.recorder.saved_inputs = Some([InputDiagnostics::default(), mic]);
        let text = app.audio_report();
        assert_eq!(text.matches("Raw packet lengths").count(), 1);
        assert!(text.contains("Microphone  ·  512 → 128 → 512 frames  ·  2 packets at 128 frames"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains("Raw packet lengths"));
    }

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
        app.recorder.hold_period = true;
        assert_eq!(app.audio_report(), text);
        app.recorder.saved_period_request = true;
        app.recorder.hold_period = false;
        let held = app.audio_report();
        assert_eq!(held.matches("before starting the next preview").count(), 1);
        assert!(!held.contains("low-latency playback paused"));
        app.recorder.published_input_holes = Some([0, 0]);
        let excluded = app.audio_report();
        assert!(excluded.contains("Microphone  ·  Longest 1024 frames, requested 2048."));
        assert!(excluded.contains("All buffer gaps for this input were outside saved video."));
        assert!(!excluded.contains("low-latency playback"));
        app.recorder.saved_period_request = false;
        app.recorder.published_input_holes = Some([0, 1]);
        assert_eq!(app.audio_report(), text);
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains("Short PipeWire packets"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn stream_pauses_prioritize_route_checks_without_hiding_packet_sizes() {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames1024};
        use studio_recorder::{GraphGaps, InputDiagnostics, InputPacketSizes, InputTiming};
        let render = |name, holes, paused, request| {
            let mut input = InputDiagnostics::default();
            input.gaps.holes = holes;
            input.timing = Some(InputTiming {
                gaps: 2,
                widest_frames: 960,
                graph: Some(GraphGaps {
                    pause_marked: paused,
                    ..Default::default()
                }),
                packet_sizes: Some(InputPacketSizes {
                    packets: 3,
                    minimum: 960,
                    maximum: 960,
                    changes: 0,
                    raw_frames: 2880,
                    rejected_frames: 0,
                }),
                ..Default::default()
            });
            let mut text = String::new();
            append_playback_hint(&mut text, name, &input, request, None, false);
            text
        };
        let all = render("Microphone", 960, 2, Frames1024);
        assert!(all.contains("Check the microphone connection and routing."));
        assert!(all.contains("Longest 960 frames, requested 1024."));
        assert!(!all.contains("low-latency playback"));
        let mixed = render("System audio", 960, 1, Frames1024);
        assert!(mixed.contains("Check the playback routing."));
        assert!(!mixed.contains("microphone"));
        assert!(mixed.contains("low-latency playback"));
        let same = render("System audio", 960, 2, Frames960);
        assert!(same.contains("Check the playback routing."));
        assert!(!same.contains("Short PipeWire packets"));
        assert!(render("Microphone", 0, 2, Frames1024).is_empty());
        let mut waiting = InputDiagnostics::default();
        waiting.gaps.underrun = 480;
        waiting.timing = Some(InputTiming {
            gaps: 1,
            graph: Some(GraphGaps {
                pause_marked: 1,
                ..Default::default()
            }),
            ..Default::default()
        });
        let mut text = String::new();
        append_playback_hint(&mut text, "Microphone", &waiting, Frames960, None, false);
        assert!(text.contains("Check the microphone connection and routing."));
        assert!(!text.contains("Short PipeWire packets"));
        for paused in [0, 3] {
            let text = render("Microphone", 960, paused, Frames1024);
            assert!(!text.contains("Check the"));
            assert!(text.contains("low-latency playback"));
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_packet_durations_require_consistent_raw_totals() {
        use studio_platform::linux::audio::AudioLatency::Frames960;
        use studio_recorder::{DequeueTiming, InputDiagnostics, InputPacketSizes, InputTiming};
        let render = |frames, changes, dequeued| {
            let mut input = InputDiagnostics::default();
            input.gaps.holes = 128;
            input.timing = Some(InputTiming {
                gaps: 1,
                packet_sizes: Some(InputPacketSizes {
                    packets: 3,
                    minimum: 128,
                    maximum: 256,
                    changes,
                    raw_frames: frames,
                    rejected_frames: 0,
                }),
                dequeue: Some(DequeueTiming { packets: dequeued, ..Default::default() }),
                ..Default::default()
            });
            let mut text = String::new();
            append_playback_hint(&mut text, "System audio", &input, Frames960, Some(0), false);
            text
        };
        let valid = render(512, 1, 3);
        assert!(valid.contains("Packet duration  ·  System audio  ·  128–256 frames (2.67–5.33 ms)"));
        assert!(valid.contains("outside saved video"));
        assert!(!valid.contains("low-latency playback"));
        for bad in [render(511, 1, 3), render(512, 0, 3), render(512, 1, 2)] {
            assert!(bad.is_empty());
        }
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
            append_playback_hint(&mut out, "System audio", &input, Frames960, None, false);
            assert_eq!(
                out.contains("Short PipeWire packets  ·  System audio"),
                show
            );
        }
    }

    #[test]
    fn empty_zero_returns_describe_raw_deliveries_on_the_named_input() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let render = |marked, zeros, frames, accepted| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 3,
                    graph: Some(GraphGaps {
                        unmarked: 1,
                        empty_marked: marked,
                        empty_zero_returns: zeros,
                        empty_zero_return_frames: frames,
                        first_empty_zero_accepted: accepted,
                        first_empty_zero_read: Some(studio_recorder::ZeroReturnRead {
                            zero: 80,
                            signal: 16,
                            missing: 8,
                            unchecked: 24,
                        }),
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
        let report = |marked, zeros, frames| render(marked, zeros, frames, Some(true));
        let clock = "First all-zero return clock  ·  Microphone  ·  ";
        assert!(report(2, 1, 128).contains(&format!("{clock}accepted")));
        assert!(render(2, 1, 128, Some(false)).contains(&format!("{clock}rejected")));
        assert!(!render(2, 1, 128, None).contains(clock));
        assert!(!report(2, 1, 127).contains(clock));
        let text = report(2, 1, 128);
        assert!(text.contains("Microphone"));
        assert!(text.contains("First packet entirely zero after 1 of 2 EMPTY-marked gaps"));
        assert!(text.contains("128 raw frames before clock acceptance, separate from missing frames"));
        assert!(text.contains(
            "First all-zero return positions  ·  Microphone  ·  Before gain 80 zero, 16 with signal, 8 missing, 24 unchecked"
        ));
        assert!(!report(2, 1, 127).contains("return positions"));
        assert!(!report(2, 2, 128).contains("return positions"));
        for (marked, zeros, frames) in [(2, 0, 0), (3, 1, 128), (1, 2, 256), (2, 2, 1)] {
            assert!(!report(marked, zeros, frames).contains("entirely zero"));
        }
    }

    #[test]
    fn gap_runs_only_describe_consistent_raw_input_totals() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let report = |gaps, gap_runs, longest_gap_run| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps,
                    graph: Some(GraphGaps {
                        gap_runs,
                        longest_gap_run,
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
        assert!(report(6, 3, 4).contains("Gap runs 3, longest 4 in a row"));
        assert!(report(6, 6, 1).contains("Gap runs 6, longest 1 in a row"));
        for (runs, longest) in [(0, 0), (2, 2), (3, 5), (7, 1), (1, u64::MAX)] {
            assert!(!report(6, runs, longest).contains("Gap runs"));
        }
        assert!(!report(1, 1, 1).contains("Gap runs"));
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

    #[cfg(windows)]
    #[test]
    fn saved_playback_notice_resets_on_selection_without_hiding_microphone_gaps() {
        let mut app = Desktop::new(false);
        app.recorder.saved_playback_notice = Some("No system audio reached the mix.");
        app.recorder.missing = [48_000, 480];
        let report = app.audio_report();
        assert_eq!(report.matches("No system audio reached the mix.").count(), 1);
        assert!(report.contains("Microphone  ·  480 missing stereo frames"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains("No system audio reached the mix."));
    }

    #[test]
    fn saved_activity_keeps_silence_mute_and_partial_coverage_distinct() {
        let mut app = Desktop::new(false);
        assert!(!app.audio_report().contains("Input activity"));
        let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
        inputs[0].activity = studio_recorder::InputActivity {
            signal_blocks: 27,
            silent_blocks: 5,
            missing_blocks: [1, 0, 0, 0],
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

    fn hover_input_gaps(
        app: &mut Desktop,
        size: egui::Vec2,
    ) -> impl Fn(&mut Desktop, f64) -> Vec<String> + use<> {
        let ctx = egui::Context::default();
        let render = move |app: &mut Desktop, time, events| {
            let raw = egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, size)),
                time: Some(time),
                events,
                ..Default::default()
            };
            let mut output = ctx.run_ui(raw, |ui| app.offer_audio_report(ui));
            output.textures_delta.clear();
            assert!(output.platform_output.commands.is_empty());
            output.shapes
        };
        let pos = render(app, 0.0, vec![])
            .iter()
            .find_map(|item| match &item.shape {
                egui::Shape::Text(t) if t.galley.text().starts_with("Input gaps") => {
                    Some(t.visual_bounding_rect().center())
                }
                _ => None,
            })
            .unwrap();
        render(app, 0.1, vec![egui::Event::PointerMoved(pos)]);
        render(app, 1.0, vec![]);
        move |app: &mut Desktop, time| {
            render(app, time, vec![])
                .into_iter()
                .filter_map(|item| match item.shape {
                    egui::Shape::Text(t) => Some(t.galley.text().to_owned()),
                    _ => None,
                })
                .collect::<Vec<_>>()
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn saved_gap_hover_uses_the_recorded_period_and_suggests_one_comparison() {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames1024};
        use studio_recorder::{GraphGaps, InputDiagnostics, InputPacketSizes, InputTiming};
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let input = |size, pauses| {
            let mut data = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 2,
                    packet_sizes: Some(InputPacketSizes {
                        packets: 10,
                        minimum: size,
                        maximum: size,
                        raw_frames: size * 10,
                        rejected_frames: 0,
                        changes: 0,
                    }),
                    graph: Some(GraphGaps {
                        pause_marked: pauses,
                        ..Default::default()
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            };
            data.gaps.holes = 480;
            data
        };
        app.recorder.take_latency = Frames1024;
        app.recorder.missing = [480, 480];
        app.recorder.saved_inputs = Some([input(960, 1), input(512, 0)]);
        let labels = hover_input_gaps(&mut app, egui::vec2(730.0, 500.0));
        let hints = |app: &mut Desktop, time| labels(app, time).join("\n");
        let both = hints(&mut app, 1.1);
        assert_eq!(
            both.matches("Requested per input  ·  1024 frames (21.33 ms)")
                .count(),
            1
        );
        assert!(both.contains("System audio  ·  960 frames (20.00 ms) per packet."));
        assert!(both.contains("Microphone  ·  512 frames (10.67 ms) per packet."));
        assert!(!both.contains("Buffer gaps within saved video total"));
        assert_eq!(both.matches("low-latency playback").count(), 1);
        assert!(both.contains("Check the playback routing."));
        assert!(!both.contains("before starting the next preview"));
        app.recorder.saved_period_request = true;
        let held = hints(&mut app, 1.11);
        assert_eq!(held.matches("before starting the next preview").count(), 1);
        assert!(!held.contains("low-latency playback paused"));
        app.recorder.published_input_holes = Some([0, 1]);
        let one = hints(&mut app, 1.12);
        assert!(one.contains("Check the playback routing."));
        assert!(!one.contains("System audio  ·  960 frames"));
        assert!(one.contains("Microphone  ·  512 frames (10.67 ms) per packet. Buffer gaps within saved video total 0.02 ms."));
        app.recorder.published_input_holes = Some([0, 481]);
        assert!(!hints(&mut app, 1.13).contains("Buffer gaps within saved video total"));
        app.recorder.saved_inputs = Some([input(960, 1), input(128, 0)]);
        app.recorder.published_input_holes = Some([0, 480]);
        assert!(hints(&mut app, 1.14).contains("Microphone  ·  128 frames (2.67 ms) per packet. Buffer gaps within saved video total 10.00 ms."));
        assert_eq!(one.matches("low-latency playback").count(), 1);
        let mut variable = input(128, 0);
        let sizes = variable.timing.as_mut().unwrap().packet_sizes.as_mut().unwrap();
        sizes.maximum = 512;
        sizes.changes = 1;
        sizes.raw_frames = 9 * 128 + 512;
        app.recorder.saved_inputs = Some([input(960, 1), variable]);
        let range = "Microphone  ·  128–512 frames (2.67–10.67 ms)";
        assert!(hints(&mut app, 1.141).contains(range));
        assert!(app.audio_report().contains(range));
        variable.timing.as_mut().unwrap().packet_sizes.as_mut().unwrap().changes = 0;
        app.recorder.saved_inputs = Some([input(960, 1), variable]);
        assert!(!hints(&mut app, 1.142).contains("Requested per input"));
        assert!(!app.audio_report().contains(range));
        app.recorder.saved_inputs = Some([input(960, 1), input(128, 0)]);
        app.recorder.published_input_holes = Some([0, 0]);
        let excluded = hints(&mut app, 1.15);
        assert!(!excluded.contains("Requested per input"));
        assert!(!excluded.contains("low-latency playback"));
        assert!(excluded.contains("Check the playback routing."));
        app.recorder.published_input_holes = None;
        app.recorder.take_latency = Frames960;
        app.recorder.saved_inputs = Some([input(960, 0), input(512, 2)]);
        let paused = hints(&mut app, 1.2);
        assert!(paused.contains("Check the microphone connection and routing."));
        assert!(!paused.contains("low-latency playback"));
        app.recorder.missing = [480, 0];
        app.recorder.saved_inputs = Some([input(960, 0), input(512, 0)]);
        assert!(!hints(&mut app, 1.3).contains("low-latency playback"));
    }

    #[test]
    fn saved_buffer_gap_summary_counts_distinct_positions_across_inputs() {
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let input = |n| {
            let mut data = studio_recorder::InputDiagnostics::default();
            data.gaps.holes = n;
            data
        };
        let take = &mut app.recorder;
        take.missing = [480, 240];
        take.saved_inputs = Some([input(480), input(240)]);
        assert!(buffer_gap_summary(take).is_none());
        take.saved_shared_holes = Some(0);
        let text = buffer_gap_summary(take).unwrap();
        assert_eq!(
            text,
            "Buffer gaps by input  ·  System only 480, microphone only 240, both 0  ·  720 stereo frames (15.00 ms) before mixing."
        );
        assert_eq!(app.audio_report().matches(&text).count(), 1);
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        assert!(labels(&mut app, 1.1).contains(&text));

        let take = &mut app.recorder;
        take.missing = [0, 1];
        take.saved_inputs = Some([input(0), input(1)]);
        let one = buffer_gap_summary(take).unwrap();
        assert!(one.contains("1 stereo frame (0.02 ms)"));
        assert!(!one.contains("video encoders"));
        take.published_shared_holes = Some(1);
        assert!(buffer_gap_summary(take).is_none());
        take.published_shared_holes = None;
        take.missing = [1, 1];
        take.both_missing = 1;
        take.saved_inputs = Some([input(1), input(1)]);
        assert!(buffer_gap_summary(take).is_none());
        take.saved_shared_holes = Some(1);
        let both = buffer_gap_summary(take).unwrap();
        assert!(both.starts_with("Simultaneous buffer gaps"));
        assert!(!both.contains("Buffer gaps by input"));
    }

    #[test]
    fn saved_buffer_gap_cut_preserves_individual_and_shared_holes_once() {
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let take = &mut app.recorder;
        let mut input = studio_recorder::InputDiagnostics::default();
        input.gaps.holes = 480;
        take.saved_inputs = Some([input; 2]);
        take.missing = [480, 480];
        take.both_missing = 240;
        take.saved_shared_holes = Some(240);
        take.published_shared_holes = Some(120);
        take.published_input_holes = Some([200, 300]);
        let text = buffer_gap_summary(take).unwrap();
        assert!(text.contains(
            "Within saved video  ·  380 of 720 (system only 80, microphone only 180, both 120)."
        ));
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        assert!(labels(&mut app, 1.1).contains(&text));
        assert_eq!(app.audio_report().matches(&text).count(), 1);
        let take = &mut app.recorder;
        for invalid in [[119, 120], [120, 119], [361, 120], [120, 361]] {
            take.published_input_holes = Some(invalid);
            assert!(buffer_gap_summary(take).is_none());
        }
        take.published_input_holes = Some([0; 2]);
        take.published_shared_holes = Some(0);
        assert!(buffer_gap_summary(take).unwrap().contains("0 of 720 (system only 0"));
        take.select("", true, 1, 1, [100; 2]);
        assert_eq!(take.published_input_holes, None);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn saved_gap_hover_suggests_an_encoder_comparison_for_one_published_input() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};

        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let mut input = InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 2,
                graph: Some(GraphGaps {
                    unmarked: 2,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        input.gaps.holes = 480;
        app.recorder.saved_inputs = Some([input; 2]);
        app.recorder.missing = [480; 2];
        app.recorder.saved_shared_holes = Some(0);
        app.recorder.published_shared_holes = Some(0);
        app.recorder.published_input_holes = Some([0, 128]);
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        let summary = buffer_gap_summary(&app.recorder).unwrap();
        let hint = "If another app is encoding video";
        assert!(summary.contains(&format!("Microphone  ·  {hint}")));
        assert!(labels(&mut app, 1.1).contains(&summary));
        assert_eq!(app.audio_report().matches(hint).count(), 1);
        app.recorder.published_input_holes = Some([480, 0]);
        assert!(app.audio_report().contains(&format!("System audio  ·  {hint}")));
        for pair in [None, Some([0, 0]), Some([1, 1]), Some([481, 0])] {
            app.recorder.published_input_holes = pair;
            assert!(!app.audio_report().contains(hint));
        }
        app.recorder.published_input_holes = Some([0, 128]);
        app.recorder.published_shared_holes = None;
        assert!(!app.audio_report().contains(hint));
        app.recorder.published_shared_holes = Some(0);
        for (unmarked, pause_marked, empty_marked) in [(1, 0, 0), (2, 1, 0), (2, 0, 1)] {
            input.timing.as_mut().unwrap().graph = Some(GraphGaps {
                unmarked,
                pause_marked,
                empty_marked,
                ..Default::default()
            });
            app.recorder.saved_inputs = Some([input; 2]);
            assert!(!app.audio_report().contains(hint));
        }
        input.timing = None;
        app.recorder.saved_inputs = Some([input; 2]);
        assert!(!app.audio_report().contains(hint));
    }

    #[test]
    fn shared_read_summary_appears_in_hover_and_copy_and_clears_on_selection() {
        use studio_recorder::InputDiagnostics;
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let mut input = InputDiagnostics::default();
        input.gaps.underrun = 480;
        app.recorder.missing = [480, 480];
        app.recorder.both_missing = 480;
        app.recorder.saved_inputs = Some([input; 2]);
        let label = "Both waiting for input  ·  480 frames";
        app.recorder.saved_shared_reads = Some(label.to_owned());
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        assert!(labels(&mut app, 1.1).iter().any(|s| s == label));
        assert_eq!(app.audio_report().matches(label).count(), 1);
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(app.recorder.saved_shared_reads.is_none());
        assert!(!app.audio_report().contains(label));
    }

    #[test]
    fn saved_gap_hover_compares_measured_shared_holes_only_for_unmarked_inputs() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let input = |count| {
            let mut data = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 2,
                    graph: Some(GraphGaps {
                        unmarked: count,
                        ..Default::default()
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            };
            data.gaps.holes = 400;
            data.gaps.underrun = 80;
            data
        };
        app.recorder.missing = [480, 480];
        app.recorder.both_missing = 320;
        app.recorder.saved_inputs = Some([input(2), input(2)]);
        app.recorder.saved_shared_holes = Some(240);
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        let text = buffer_gap_summary(&app.recorder).unwrap();
        assert!(text.contains("240 stereo frames"));
        assert!(text.contains("System only 160, microphone only 160, both 240"));
        assert!(text.contains("560 stereo frames (11.67 ms) before mixing."));
        assert!(text.contains("other video encoders paused"));
        assert!(labels(&mut app, 1.1).contains(&text));
        assert_eq!(app.audio_report().matches(&text).count(), 1);
        assert!(!text.contains("Within saved video"));
        app.recorder.published_shared_holes = Some(160);
        let partial = buffer_gap_summary(&app.recorder).unwrap();
        assert!(partial.contains("Within saved video  ·  160 of 240."));
        assert!(labels(&mut app, 1.2).contains(&partial));
        assert!(app.audio_report().contains(&partial));
        app.recorder.published_shared_holes = Some(0);
        let excluded = buffer_gap_summary(&app.recorder).unwrap();
        assert!(excluded.contains("Within saved video  ·  0 of 240."));
        assert!(!excluded.contains("video encoders"));
        app.recorder.published_shared_holes = Some(241);
        assert!(buffer_gap_summary(&app.recorder).is_none());
        app.recorder.published_shared_holes = Some(240);
        app.recorder.saved_inputs = Some([input(1), input(2)]);
        let text = buffer_gap_summary(&app.recorder).unwrap();
        assert!(text.contains("240 stereo frames"));
        assert!(!text.contains("video encoders"));
        assert!(!app.audio_report().contains("video encoders"));
        for invalid in [None, Some(0), Some(159), Some(321)] {
            app.recorder.saved_shared_holes = invalid;
            assert!(!app.audio_report().contains("Simultaneous buffer gaps"));
        }
        app.recorder.saved_shared_holes = Some(240);
        app.recorder.missing[1] = 479;
        assert!(buffer_gap_summary(&app.recorder).is_none());
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert_eq!(app.recorder.saved_shared_holes, None);
        assert_eq!(app.recorder.published_shared_holes, None);
    }

    #[test]
    fn saved_gap_hover_guides_only_inputs_with_loss_and_valid_stream_pauses() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        let input = |count| InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 3,
                graph: Some(GraphGaps {
                    unmarked: 1,
                    pause_marked: count,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        app.recorder.missing = [0, 4800];
        app.recorder.saved_inputs = Some([input(1), input(2)]);
        let labels = hover_input_gaps(&mut app, egui::vec2(900.0, 600.0));
        let hints = |app: &mut Desktop, time| {
            labels(app, time)
                .into_iter()
                .filter(|text| text.contains("stream pause"))
                .collect::<Vec<_>>()
        };
        assert_eq!(
            hints(&mut app, 1.1),
            ["Microphone  ·  2 timestamp gaps with a PipeWire stream pause before mixing. Check the microphone connection and routing."]
        );
        app.recorder.missing = [2400, 2400];
        app.recorder.saved_inputs = Some([input(1), input(3)]);
        assert_eq!(
            hints(&mut app, 1.2),
            ["System audio  ·  1 timestamp gap with a PipeWire stream pause before mixing. Check the playback routing."]
        );
        app.recorder.saved_inputs = None;
        assert!(hints(&mut app, 1.3).is_empty());
        assert_eq!(app.recorder.missing, [2400, 2400]);
    }

    #[test]
    fn unmarked_gap_widths_are_input_specific_and_require_consistent_bounds() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let render = |count, frames, widest, paused| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 3,
                    widest_frames: 2048,
                    graph: Some(GraphGaps {
                        unmarked: count,
                        unmarked_gap_frames: frames,
                        widest_unmarked_frames: widest,
                        pause_marked: paused,
                        ..Default::default()
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            };
            let mut report = String::new();
            append_timing(&mut report, "System audio", &input);
            report
        };
        let label = "Gaps without a discontinuity flag  ·  System audio";
        assert!(render(2, 1440, 960, 1).contains(&format!(
            "{label}  ·  1440 raw frames before mixing, widest 960 frames"
        )));
        assert!(render(3, 2242, 2048, 0).contains(label));
        for invalid in [
            render(0, 0, 0, 0),
            render(1, 96, 96, 0),
            render(2, 1056, 960, 0),
            render(2, 1921, 960, 0),
            render(2, 1440, 960, 2),
            render(3, 2880, 960, 0),
            render(4, 3840, 960, 0),
        ] {
            assert!(!invalid.contains(label));
        }
    }

    #[test]
    fn pause_hint_separates_empty_input_from_saved_silence() {
        use studio_recorder::{GraphGaps, InputTiming};
        let timing = |known, overlap| InputTiming {
            gaps: 1,
            widest_frames: 3584,
            graph: Some(GraphGaps {
                pause_marked: 1,
                empty_marked: 1,
                pause_gap_frames: 3584,
                pause_empty_marked: 1,
                pause_empty_positioned: known,
                pause_empty_overlap: overlap,
                ..Default::default()
            }),
            ..Default::default()
        };
        let text = pause_empty_hint(&timing(3584, 256)).unwrap();
        assert!(text.contains("256 of 3584 input frames"));
        assert!(pause_empty_hint(&timing(0, 0)).unwrap().contains("unknown"));
        for (known, overlap) in [(0, 1), (3584, 3585), (3585, 0), (96, 96), (512, 256)] {
            assert_eq!(pause_empty_hint(&timing(known, overlap)), None);
        }
        let mut unrelated = timing(3584, 256);
        unrelated.graph.as_mut().unwrap().pause_empty_marked = 0;
        assert_eq!(pause_empty_hint(&unrelated), None);
        unrelated.graph.as_mut().unwrap().unmarked = u64::MAX;
        assert_eq!(pause_empty_hint(&unrelated), None);
    }

    #[test]
    fn empty_buffer_tooltip_follows_the_input_with_loss() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let input = InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 1,
                widest_frames: 3584,
                graph: Some(GraphGaps {
                    pause_marked: 1,
                    empty_marked: 1,
                    pause_gap_frames: 3584,
                    pause_empty_marked: 1,
                    pause_empty_positioned: 3584,
                    pause_empty_overlap: 256,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        let ctx = eframe::egui::Context::default();
        for (missing, expected) in [([0, 0], 0), ([0, 48], 1), ([48, 48], 2)] {
            let mut output = ctx.run_ui(Default::default(), |ui| {
                pause_guidance(ui, missing, &[input, input]);
            });
            output.textures_delta.clear();
            let hints = output.shapes.iter().filter(|s| {
                matches!(&s.shape, eframe::egui::Shape::Text(t) if t.galley.text().contains("256 of 3584"))
            });
            assert_eq!(hints.count(), expected);
        }
    }

    #[test]
    fn pause_and_empty_overlap_needs_a_shared_marker_and_valid_position() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let report = |shared, positioned, overlap| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps: 2,
                    widest_frames: 9728,
                    graph: Some(GraphGaps {
                        pause_marked: 2,
                        pause_gap_frames: 10240,
                        pause_empty_marked: shared,
                        pause_empty_positioned: positioned,
                        pause_empty_overlap: overlap,
                        ..Default::default()
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            };
            let mut out = String::new();
            append_timing(&mut out, "Microphone", &input);
            out
        };
        let mixed = report(1, 9728, 512);
        assert!(mixed.contains("Microphone  ·  1 of 2 pause-marked gaps also flagged EMPTY"));
        assert!(mixed.contains("EMPTY overlaps 512 of 9728 raw gap frames"));
        assert!(report(1, 0, 0).contains("EMPTY extent unknown"));
        assert!(report(1, 512, 0).contains("EMPTY overlaps 0 of 512 raw gap frames"));
        for invalid in [
            report(0, 0, 0),
            report(3, 512, 512),
            report(1, 10240, 512),
            report(2, 10241, 512),
            report(1, 512, 513),
        ] {
            assert!(!invalid.contains("Pause and EMPTY"));
        }
    }

    #[test]
    fn raw_pause_widths_are_independent_of_missing_mix_frames() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let input = |count, frames| InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 2,
                widest_frames: 720,
                graph: Some(GraphGaps {
                    pause_marked: count,
                    pause_gap_frames: frames,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        let mic = input(2, 1200);
        let mut app = Desktop::new(false);
        app.recorder.saved_inputs = Some([input(0, 0), mic]);
        let text = app.audio_report();
        let label = "Pause-marked gaps  ·  Microphone  ·  1200 raw frames before mixing";
        assert_eq!(text.matches("Pause-marked gaps").count(), 1);
        assert!(text.contains(label));
        let mut interrupted = String::new();
        append_timing(&mut interrupted, "Microphone", &mic);
        assert!(interrupted.contains(label));
        for invalid in [
            input(0, 720),
            input(1, 0),
            input(2, 719),
            input(2, 1441),
            input(3, 1200),
            input(1, u128::MAX),
        ] {
            let mut out = String::new();
            append_timing(&mut out, "System audio", &invalid);
            assert!(!out.contains("Pause-marked gaps"));
        }
    }

    #[test]
    fn pause_marked_gaps_belong_only_to_the_affected_input() {
        use studio_recorder::{GraphGaps, InputDiagnostics, InputTiming};
        let mut app = Desktop::new(false);
        let input = |gaps, unmarked, pause_marked| InputDiagnostics {
            timing: Some(InputTiming {
                gaps,
                graph: Some(GraphGaps {
                    unmarked,
                    pause_marked,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        let mic = input(70, 1, 68);
        app.recorder.saved_inputs = Some([input(1, 1, 0), mic]);
        let text = app.audio_report();
        let label = "68 with a PipeWire stream pause";
        assert_eq!(text.matches("PipeWire stream pause").count(), 1);
        assert!(
            text.lines()
                .any(|line| line.contains("Microphone") && line.contains(label))
        );
        let mut interrupted = String::new();
        append_timing(&mut interrupted, "Microphone", &mic);
        assert!(interrupted.contains(label));
        for invalid in [input(0, 0, 1), input(2, 1, 2), input(1, u64::MAX, 1)] {
            let mut text = String::new();
            append_timing(&mut text, "System audio", &invalid);
            assert!(!text.contains("PipeWire stream pause"));
        }
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(!app.audio_report().contains(label));
    }

    #[test]
    fn late_delivery_uses_separate_counts_for_the_same_packet_intervals() {
        use studio_recorder::{DequeueTiming, InputDiagnostics, InputTiming};

        let render = |gaps, total, during| {
            let input = InputDiagnostics {
                timing: Some(InputTiming {
                    gaps,
                    dequeue: Some(DequeueTiming {
                        packets: 11,
                        late: 4,
                        late_with_gap: 1,
                        delivery_late: total,
                        delivery_late_with_gap: during,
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
        let valid = render(3, 3, 2);
        assert!(valid.contains("Late packet retrieval  ·  Microphone  ·  1 of 3 intervals with a timestamp gap, 3 of 7 without"));
        assert!(valid.contains("Late mixer delivery  ·  Microphone  ·  2 of 3 intervals with a timestamp gap, 1 of 7 without (over 2 ms late)"));
        for (total, during) in [(4, 4), (1, 2), (9, 1), (u64::MAX, 0)] {
            let bad = render(3, total, during);
            assert!(!bad.contains("Late mixer delivery"));
            assert!(bad.contains("Late packet retrieval"));
        }
        for gaps in [0, 10, 11, u64::MAX] {
            assert!(!render(gaps, 0, 0).contains("Late mixer delivery"));
        }
    }

    #[test]
    fn late_dequeue_comparison_requires_two_valid_groups_on_one_input() {
        use studio_recorder::{DequeueTiming, InputDiagnostics, InputPacketSizes, InputTiming};

        let input = |packets, gaps, late, late_with_gap| InputDiagnostics {
            timing: Some(InputTiming {
                gaps,
                dequeue: Some(DequeueTiming {
                    packets,
                    late,
                    late_with_gap,
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        let render = |source| {
            let mut text = String::new();
            append_timing(&mut text, "Microphone", &source);
            text
        };
        assert!(render(input(100, 70, 67, 65)).contains(
            "Late packet retrieval  ·  Microphone  ·  65 of 70 intervals with a timestamp gap, 2 of 29 without (over 2 ms late)"
        ));
        assert!(
            render(input(3, 1, 0, 0))
                .contains("0 of 1 intervals with a timestamp gap, 0 of 1 without")
        );
        let mut changed = input(100, 70, 67, 65);
        changed.timing.as_mut().unwrap().packet_sizes = Some(InputPacketSizes {
            packets: 99,
            raw_frames: 99 * 128,
            rejected_frames: 0,
            minimum: 128,
            maximum: 128,
            changes: 0,
        });
        for bad in [
            changed,
            input(0, 1, 0, 0),
            input(3, 0, 1, 0),
            input(3, 2, 1, 1),
            input(3, 1, 2, 2),
            input(3, 1, 0, 1),
            input(3, 1, 2, 0),
            input(u64::MAX, u64::MAX, 0, 0),
        ] {
            assert!(!render(bad).contains("Late packet retrieval"));
        }
    }

    #[test]
    fn rejected_repeat_after_gap_is_per_input_and_separate_from_mix_loss() {
        use studio_recorder::{DequeueTiming, InputDiagnostics, InputTiming};
        let input = |count| InputDiagnostics {
            timing: Some(InputTiming {
                gaps: 1,
                widest_frames: 128,
                packet_sizes: None,
                graph: None,
                dequeue: Some(DequeueTiming {
                    packets: 3,
                    rejected_repeat_after_gap: count,
                    first_repeat_timing: Some(studio_recorder::RepeatTiming {
                        dequeue: std::time::Duration::from_nanos(20200),
                        delivery: std::time::Duration::from_nanos(8482),
                        graph_step: Some(0),
                        stream_step: None,
                        dispatch: Some(studio_recorder::RepeatDispatch {
                            same_dispatch: true,
                            queue_change: -128,
                        }),
                    }),
                    first_repeat: Some(studio_recorder::RepeatComparison {
                        equal: 32,
                        different: 80,
                        unavailable: 16,
                    }),
                    ..Default::default()
                }),
            }),
            ..Default::default()
        };
        let mut report = String::new();
        append_timing(&mut report, "System audio", &input(0));
        append_timing(&mut report, "Microphone", &input(1));
        assert_eq!(report.matches("Rejected repeated starts").count(), 1);
        assert!(report.contains("Rejected repeated starts  ·  Microphone  ·  1 immediately"));
        assert!(report.contains("Counted separately from missing audio."));
        assert_eq!(report.matches("First rejected repeat").count(), 1);
        assert!(report.contains("First rejected repeat  ·  Microphone"));
        assert_eq!(report.matches("First repeat dispatch").count(), 1);
        assert!(report.contains(
            "First repeat dispatch  ·  Microphone  ·  same dispatch true, queue change -128 frames"
        ));
        assert_eq!(report.matches("Return to first rejected repeat").count(), 1);
        assert!(report.contains(concat!(
            "Return to first rejected repeat  ·  Microphone  ·  dequeue 20200 ns, ",
            "mixer delivery 8482 ns, graph clock 0 frames, stream ticks unavailable"
        )));
        assert!(report.contains("32 identical, 80 different, 16 unavailable stereo frames"));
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
                    delivery_late: 3,
                    delivery_late_with_gap: 2,
                    max_excess: std::time::Duration::from_micros(8123),
                    max_handoff: std::time::Duration::from_micros(456),
                    backlog_packets: 2,
                    peak_buffers: 1,
                    rejected_repeat_after_gap: 0,
                    first_repeat: None,
                    first_repeat_timing: None,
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
        assert_eq!(text.matches("Late mixer delivery").count(), 1);
        assert!(text.contains(
            "Late mixer delivery  ·  System audio  ·  2 of 4 intervals with a timestamp gap, 1 of 4 without (over 2 ms late)"
        ));
        assert_eq!(text.matches("Late packet retrieval").count(), 1);
        assert!(text.contains(
            "Late packet retrieval  ·  System audio  ·  1 of 4 intervals with a timestamp gap, 2 of 4 without (over 2 ms late)"
        ));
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
        assert!(text.contains("Microphone  ·  0.88 ms total  ·  0.65 ms arrived too late to use  ·  0.23 ms unmatched"));
        assert!(text.contains("Clock estimate  ·  Microphone  ·  -208.29 ppm  ·  48000 of 48992 accepted input frames measured (512 interrupted, 480 pending)"));
        app.recorder.missing[1] = 46;
        assert!(!app.audio_report().contains("Clock estimate  ·  Microphone"));
        app.recorder.missing[1] = 47;
        mic.late.within_10ms = 42;
        app.recorder.saved_inputs = Some([Default::default(), mic]);
        assert!(!app.audio_report().contains("Received after mixing"));
        assert!(!app.audio_report().contains("Waiting for input across"));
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

    pub(super) fn finish_take(take: &mut crate::Recorder, segments: u32) {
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

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn saved_playout_is_cleared_before_a_new_preview() {
        let mut app = Desktop::new(false);
        finish_take(&mut app.recorder, 1);
        app.recorder.frames = 30;
        let line = "Playout after preview  ·  30 slots checked, 0 more than 1/30 s late, 30 submitted";
        app.recorder.saved_playout = Some(line.to_owned());
        assert_eq!(app.audio_report().matches(line).count(), 1);
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(app.recorder.saved_playout.is_none());
        assert!(!app.audio_report().contains(line));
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
