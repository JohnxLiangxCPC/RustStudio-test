//! Follow-up checks for completed standalone PipeWire probes only.
use super::EndpointStats;
use std::io::{self, Write};
use studio_core::audio::{GapStats, LateFrames};
use studio_platform::linux::audio::AudioLatency;

/// Count complete 10 ms blocks. One-sided signal can be intentional, and
/// neither a zero-filled gap nor a fully silent block confirms stereo return.
#[derive(Default)]
pub(super) struct StereoTail(u64);

impl StereoTail {
    pub(super) fn observe(&mut self, both: bool) {
        self.0 = if both { self.0 + 1 } else { 0 };
    }

    pub(super) fn report(
        &self,
        out: &mut impl Write,
        name: &str,
        [left, right]: [u64; 2],
    ) -> io::Result<()> {
        if left == 0 && right == 0 {
            return Ok(());
        }
        writeln!(
            out,
            "{name}: signal in complete 10 ms blocks: left only {left}, right only {right}, both channels in the final {} consecutive blocks. If unexpected, check channel routing and balance.",
            self.0
        )
    }
}

/// A completed standalone probe reads one continuous timeline. Coverage
/// includes silence, so describe received frames without claiming audible sound.
pub(super) fn last_gap(
    out: &mut impl Write,
    name: &str,
    gap: &GapStats,
    origin: Option<u64>,
    frames: u64,
) -> io::Result<()> {
    let Some(((start, length), origin)) = gap.latest_run.zip(origin) else {
        return Ok(());
    };
    let Some(tail) = start
        .checked_sub(origin)
        .and_then(|offset| frames.checked_sub(offset))
        .and_then(|remaining| remaining.checked_sub(length))
    else {
        return Ok(());
    };
    let terminal = if tail == 0 { length } else { 0 };
    if length == 0 || gap.current_frames != terminal {
        return Ok(());
    }
    if tail == 0 {
        writeln!(
            out,
            "{name} last gap lasted {length} frames and continued through the end of the probe."
        )
    } else {
        writeln!(
            out,
            "{name} last gap lasted {length} frames, followed by {tail} consecutive input frames."
        )
    }
}

// Count the two observations of each raw timestamp jump once. The mixer
// can conceal a jump or lose frames at a different point in the probe.
fn gap_timing(out: &mut impl Write, name: &str, input: &EndpointStats) -> io::Result<()> {
    let native = &input.dispatch.native;
    let delivered = &input.stamps;
    let gaps = delivered.gaps;
    if gaps == 0 || native.gaps != gaps || native.packets != delivered.packets {
        return Ok(());
    }
    let both = input.dispatch.late_gap_at_both;
    let (Some(dequeue), Some(delivery)) = (
        native.late_gaps.checked_sub(both),
        delivered.late_gaps.checked_sub(both),
    ) else {
        return Ok(());
    };
    let Some(neither) = gaps
        .checked_sub(native.late_gaps)
        .and_then(|n| n.checked_sub(delivery))
    else {
        return Ok(());
    };
    let check = match (native.late_gaps > 0, delivery > 0) {
        (true, true) => "Compare capture scheduling and handoff to the mixer.",
        (true, false) => "Check source continuity and PipeWire callback scheduling.",
        (false, true) => "Check handoff to the mixer and consumer scheduling.",
        (false, false) => "Check source timestamps and routing.",
    };
    writeln!(
        out,
        "{name} timestamp gaps ({gaps}) with late intervals at dequeue only ({dequeue}), delivery only ({delivery}), both ({both}) or neither ({neither}). {check}"
    )?;
    // Count actual adjacent pairs, including those outside the optional trace.
    let aligned = delivered.gaps_at_size_change;
    if aligned > 0
        && aligned == native.gaps_at_size_change
        && aligned <= gaps
        && aligned <= input.size_changes
    {
        writeln!(
            out,
            "{name} packet length changed at {aligned} of {gaps} timestamp gaps. Compare with a fixed PipeWire period."
        )?;
    }
    if let Some(intervals) = input.dispatch.graph.gap_waits() {
        write_gap_waits(out, name, gaps, intervals)?;
    }
    Ok(())
}

// Only time spent runnable but off CPU is counted. A stopped process can
// miss several packets while accumulating little or no runnable wait.
fn write_gap_waits(
    out: &mut impl Write,
    name: &str,
    gaps: u64,
    intervals: impl Iterator<Item = (u64, Option<u64>)>,
) -> io::Result<()> {
    let mut traced = 0;
    let mut measured = 0;
    let mut long = 0;
    let mut relative_peak: Option<(usize, u64, u64)> = None;
    let mut zero = 0;
    let mut peak = None;
    for (index, (frames, wait)) in intervals.enumerate() {
        traced += 1;
        let Some(ns) = wait.filter(|_| frames > 0) else {
            continue;
        };
        measured += 1;
        if ns == 0 {
            zero += 1;
        }
        if u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
            >= u128::from(frames) * 1_000_000_000
        {
            long += 1;
            // A short wait after a smaller packet may span more packet periods.
            // Cross-multiply without rounding. The first equal ratio wins.
            if relative_peak.is_none_or(|(_, best_ns, best_frames)| {
                u128::from(ns) * u128::from(best_frames) > u128::from(best_ns) * u128::from(frames)
            }) {
                relative_peak = Some((index, ns, frames));
            }
        }
        if peak.is_none_or(|(_, highest)| ns > highest) {
            peak = Some((index, ns));
        }
    }
    if traced > gaps || gaps == 0 {
        return Ok(());
    }
    write!(
        out,
        "{name} capture worker runnable wait measured at {measured} of {traced} traced gaps ({gaps} total). "
    )?;
    match peak {
        Some((index, ns)) => writeln!(
            out,
            "Peak {ns} ns at gap {index}. Wait reached one packet period in {long} measured intervals."
        ),
        None => writeln!(out, "Wait unavailable."),
    }?;
    if zero > 0 {
        writeln!(
            out,
            "{name} recorded zero runnable wait at {zero} of {measured} measured gaps. Capture can still stall. Check PipeWire xrun counters across those gaps."
        )?;
    }
    if let Some((index, ns, frames)) = relative_peak {
        writeln!(
            out,
            "{name} largest wait relative to packet duration at traced gap {index} ({ns} ns runnable wait, prior packet {frames} frames). Check CPU contention and compare with encoding paused."
        )?;
    }
    Ok(())
}

// Packet timestamps precede clock correction. Compare sample positions,
// without assuming that the widest raw gap caused the longest mix loss.
fn gap_overlap(
    out: &mut impl Write,
    name: &str,
    input: &EndpointStats,
    gap: &GapStats,
) -> io::Result<()> {
    let stamps = &input.stamps;
    let (Some(raw), Some(mix)) = (stamps.widest_start, gap.longest_start) else {
        return Ok(());
    };
    let (width, length) = (stamps.widest, gap.longest_frames);
    if width == 0 || length == 0 {
        return Ok(());
    }
    let (Some(raw_end), Some(mix_end)) = (raw.checked_add(width), mix.checked_add(length)) else {
        return Ok(());
    };
    let overlap = raw_end.min(mix_end).saturating_sub(raw.max(mix));
    writeln!(
        out,
        "{name} lost {length} frames in its longest mix gap. The widest input timestamp gap spans {width} frames and overlaps {overlap} of them."
    )?;
    if let Some((declared, shared)) =
        input
            .dispatch
            .graph
            .widest_empty_overlap(stamps.gaps, raw..raw_end, mix..mix_end)
    {
        writeln!(
            out,
            "{name} PipeWire empty buffers covered {declared} of {width} frames in the widest input gap. Of those, {shared} also fell in the longest mix gap."
        )?;
    }
    Ok(())
}

/// Count each affected position once, even when both inputs dropped there.
/// The totals cover the entire completed probe, including terminal loss.
pub(super) fn combined_loss(
    out: &mut impl Write,
    frames: u64,
    [system, microphone]: [u64; 2],
    both: u64,
) -> io::Result<()> {
    if system >= frames || microphone >= frames {
        return Ok(());
    }
    let Some(separate) = frames.checked_sub(both) else {
        return Ok(());
    };
    let (Some(system_only), Some(mic_only)) = (
        separate.checked_sub(system),
        separate.checked_sub(microphone),
    ) else {
        return Ok(());
    };
    let Some(complete) = system.checked_sub(mic_only) else {
        return Ok(());
    };
    let affected = frames - complete;
    writeln!(
        out,
        "Audio was incomplete in {affected} of {frames} stereo frames. Only system audio was missing in {system_only}, only the microphone in {mic_only}, and both in {both}."
    )
}

// Only report positive matches. A long trace can omit both zero-channel
// packets and timestamp gaps. This describes raw deliveries before mixing.
fn silent_returns(
    out: &mut impl Write,
    name: &str,
    matches: impl Iterator<Item = (usize, u8, Option<bool>)>,
) -> io::Result<()> {
    let mut counts = [0; 3];
    let (mut accepted, mut rejected, mut unknown) = (0, 0, 0);
    let mut first = None;
    for (index, channels, clock) in matches {
        match clock {
            Some(true) => accepted += 1,
            Some(false) => rejected += 1,
            None => unknown += 1,
        }
        counts[usize::from(channels) - 1] += 1;
        first.get_or_insert(index);
    }
    if let Some(index) = first {
        let [left, right, both] = counts;
        writeln!(
            out,
            "{name} had all-zero channels in the first packet after a timestamp gap. Retained traces show left only {left}, right only {right}, both channels {both}. First match at gap {index}. Input clock decisions for these packets were {accepted} accepted, {rejected} rejected and {unknown} unknown. If unexpected, check the input links for each channel."
        )?;
    }
    Ok(())
}

fn buffered_jump(input: &EndpointStats, gap: &GapStats) -> bool {
    gap.holes > 0
        && input.stamps.gaps > 0
        && input.stamps.packets >= 2
        && input.shortest > 0
        && input.shortest <= input.longest
}

// The most recent trace entries may be incomplete. Use the packet range
// and mixer counters from the entire take, including earlier gaps.
pub(super) fn playback_hints(
    out: &mut impl Write,
    request: AudioLatency,
    lock_requested: bool,
    stats: &[EndpointStats; 2],
    gaps: &[GapStats; 2],
) -> io::Result<()> {
    let mut shown = false;
    for (index, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let input = &stats[index];
        let gap = &gaps[index];
        // A larger request cannot force other clients to use a longer period.
        // Keep the measured maximum visible even at the highest setting.
        if buffered_jump(input, gap) && input.longest < request as u64 {
            shown = true;
            writeln!(
                out,
                "{name}: longest packet was {} frames with a {}-frame request ({:.2} ms vs {:.2} ms requested). Keep your source playing. Pause other low-latency playback or increase the player's buffer if available. A larger buffer may add delay.",
                input.longest,
                request as u32,
                input.longest as f64 * 1000.0 / f64::from(studio_media::SAMPLE_RATE),
                f64::from(request as u32) * 1000.0 / f64::from(studio_media::SAMPLE_RATE)
            )?;
        }
    }
    if shown && lock_requested {
        writeln!(
            out,
            "--lock-quantum asks PipeWire to keep the current period, which may already be short. Adjust playback before starting the next recording, then compare packet sizes and gaps."
        )?;
    }
    Ok(())
}

pub(super) fn write(
    out: &mut impl Write,
    request: AudioLatency,
    stats: &[EndpointStats; 2],
    gaps: &[GapStats; 2],
    late: &[LateFrames; 2],
) -> io::Result<()> {
    // A request affects both inputs. Larger packets may leave less time
    // before the read deadline and cannot restore expired samples.
    let next = match request {
        AudioLatency::Frames960 => Some(AudioLatency::Frames1024),
        AudioLatency::Frames1024 => Some(AudioLatency::Frames2048),
        AudioLatency::Frames2048 => None,
    }
    .filter(|_| gaps.iter().all(|g| g.expired == 0 && g.underrun == 0));
    let mut suggested = false;
    for (index, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let gap = &gaps[index];
        let input = &stats[index];
        silent_returns(out, name, input.dispatch.graph.silent_returns())?;
        if let Some(run) = input.dispatch.graph.longest_silent_return() {
            writeln!(
                out,
                "{name} longest confirmed one-sided return after a traced gap measured {} all-zero frames on the {} channel (gap {}, packet count {}). The next raw packet had nonzero samples on both channels.",
                run.frames, run.side, run.gap, run.packets
            )?;
            if let Some([neither, left, right, both, missing, unchecked]) =
                input.dispatch.graph.silent_return_read(&run)
            {
                writeln!(
                    out,
                    "{name} pre-gain readings at the raw return positions after gap {} had {left} left-only zeros, {right} right-only zeros, {both} both zero, {neither} neither zero, {missing} missing and {unchecked} unchecked frames.",
                    run.gap
                )?;
            }
        }
        if gap.expired > 0 {
            writeln!(
                out,
                "{name}: {} frames were older than the retained audio. Check for stalls before mixing.",
                gap.expired
            )?;
        }
        if gap.underrun > 0 {
            write!(
                out,
                "{name}: {} frames were beyond the available audio at read time. ",
                gap.underrun
            )?;
            // These are distances on the corrected timeline. Catch-up reads
            // can consume several blocks in much less than 10 ms each.
            let arrivals = late[index];
            let matched = arrivals.total();
            if matched == 0 {
                writeln!(
                    out,
                    "No late matches observed within 9600 frames of the read cursor. Check source gaps and delivery timing."
                )?;
            } else {
                writeln!(
                    out,
                    "Late input matched {matched} positions within 9600 frames of the read cursor, including {} within 480. Check packet delivery and mixer wakeups.",
                    arrivals.within_10ms
                )?;
            }
        }
        if gap.holes > 0 {
            writeln!(
                out,
                "{name}: {} frames were missing inside the buffered interval. Check the input connection and capture timing.",
                gap.holes
            )?;
        }
        if gap.holes > 0 || gap.expired > 0 || gap.underrun > 0 {
            gap_overlap(out, name, input, gap)?;
            gap_timing(out, name, input)?;
            if input.dispatch.short_marked_changes > 0 {
                writeln!(
                    out,
                    "{name} marked packet length changes with short clock skips: events {}, corrected frames {}. Check PipeWire graph changes.",
                    input.dispatch.short_marked_changes, input.dispatch.short_marked_frames
                )?;
            }
        }
        if buffered_jump(input, gap)
            && !suggested
            && let Some(larger) = next
            && input.longest < larger as u64
        {
            writeln!(
                out,
                "{name}: observed packets up to {} frames. Try a {}-frame PipeWire request and compare missing frames on both inputs.",
                input.longest, larger as u32
            )?;
            suggested = true;
        }
    }
    playback_hints(out, request, false, stats, gaps)
}

#[cfg(test)]
mod tests {
    use super::*;
    use AudioLatency::{Frames960, Frames1024, Frames2048};

    #[test]
    fn silent_return_advice_counts_only_matched_first_packets() {
        let mut out = Vec::new();
        silent_returns(&mut out, "Microphone", std::iter::empty()).unwrap();
        assert!(out.is_empty());
        let matches = [
            (2, 2, Some(true)),
            (4, 1, Some(false)),
            (5, 2, None),
            (6, 3, Some(true)),
        ];
        silent_returns(&mut out, "Microphone", matches.into_iter()).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("left only 1, right only 2, both channels 1"));
        assert!(text.contains("First match at gap 2."));
        assert!(text.contains("2 accepted, 1 rejected and 1 unknown"));
    }

    #[test]
    fn unavailable_clock_does_not_confirm_a_silent_return() {
        let mut out = Vec::new();
        silent_returns(&mut out, "System audio", std::iter::once((0, 3, None))).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("0 accepted, 0 rejected and 1 unknown"));
    }

    fn input(length: usize, jump: u64) -> EndpointStats {
        let mut stats = EndpointStats::default();
        let mut track = studio_core::audio::ClockedInput::default();
        let samples = vec![[0.0; 2]; length];
        for first in [0, length as u64 + jump] {
            stats.observe(&mut track, first, &samples, false);
        }
        stats
    }

    fn report(request: AudioLatency, stats: &[EndpointStats; 2], gaps: [GapStats; 2]) -> String {
        let mut out = Vec::new();
        write(&mut out, request, stats, &gaps, &[LateFrames::default(); 2]).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn combined_loss_counts_each_position_once() {
        for (received, both, expected) in [
            ([800, 700], 0, (500, 200, 300)),
            ([800, 700], 120, (380, 80, 180)),
            ([800, 700], 200, (300, 0, 100)),
            ([0, 0], 1000, (1000, 0, 0)),
        ] {
            let mut out = Vec::new();
            combined_loss(&mut out, 1000, received, both).unwrap();
            let (total, system, mic) = expected;
            assert_eq!(
                String::from_utf8(out).unwrap(),
                format!(
                    "Audio was incomplete in {total} of 1000 stereo frames. Only system audio was missing in {system}, only the microphone in {mic}, and both in {both}.\n"
                )
            );
        }
    }

    #[test]
    fn combined_loss_omits_single_input_and_impossible_counts() {
        let mut out = Vec::new();
        for (received, both) in [
            ([1000, 1000], 0),
            ([500, 1000], 0),
            ([1000, 500], 0),
            ([1001, 500], 0),
            ([500, 500], 501),
            ([0, 0], 999),
            ([0, 0], u64::MAX),
        ] {
            combined_loss(&mut out, 1000, received, both).unwrap();
        }
        assert!(out.is_empty());
    }

    #[test]
    fn longest_mix_loss_compares_positions_on_the_same_input() {
        let inputs = [input(512, 0), input(512, 512)];
        for (start, length, overlap) in [
            (512, 512, 512),
            (480, 256, 224),
            (960, 480, 64),
            (512, 1024, 512),
            (560, 256, 256),
            (1024, 512, 0),
            (0, 512, 0),
            (1200, 512, 0),
        ] {
            let gap = GapStats {
                longest_start: Some(start),
                longest_frames: length,
                underrun: length,
                ..Default::default()
            };
            let text = report(Frames960, &inputs, [gap; 2]);
            let message = format!(
                "Microphone lost {length} frames in its longest mix gap. The widest input timestamp gap spans 512 frames and overlaps {overlap} of them."
            );
            assert_eq!(text.matches("longest mix gap").count(), 1);
            assert!(text.lines().any(|line| line == message));
        }
    }

    #[test]
    fn gap_overlap_requires_both_complete_ranges() {
        let mut track = input(512, 512);
        let mut gap = GapStats {
            longest_frames: 512,
            ..Default::default()
        };
        let mut out = Vec::new();
        gap_overlap(&mut out, "Microphone", &track, &gap).unwrap();
        gap.longest_start = Some(u64::MAX);
        gap_overlap(&mut out, "Microphone", &track, &gap).unwrap();
        gap.longest_start = Some(512);
        track.stamps.widest_start = Some(u64::MAX);
        gap_overlap(&mut out, "Microphone", &track, &gap).unwrap();
        assert!(out.is_empty());
    }

    #[test]
    fn stereo_tail_counts_only_consecutive_blocks_and_skips_clean_inputs() {
        let mut tail = StereoTail::default();
        let mut text = Vec::new();
        tail.observe(true);
        tail.report(&mut text, "System audio", [0, 0]).unwrap();
        assert!(text.is_empty());
        for both in [true, false, true, true, false, true, true, true] {
            tail.observe(both);
        }
        tail.report(&mut text, "Microphone", [2, 1]).unwrap();
        let line = String::from_utf8(text).unwrap();
        assert!(line.starts_with("Microphone: signal"));
        assert!(line.contains(
            "left only 2, right only 1, both channels in the final 3 consecutive blocks"
        ));
        tail.observe(false);
        let mut text = Vec::new();
        tail.report(&mut text, "System audio", [0, 1]).unwrap();
        assert!(
            String::from_utf8(text)
                .unwrap()
                .contains("final 0 consecutive blocks")
        );
    }

    #[test]
    fn last_gap_tracks_the_final_interruption_even_after_a_longer_one() {
        let origin = 1_u64 << 55;
        let mut buffer = studio_core::audio::TimelineBuffer::default();
        let mut silent = [[0.0; 2]; studio_core::audio::FRAMES];
        let render = |gap: GapStats, frames| {
            let mut out = Vec::new();
            last_gap(&mut out, "Microphone", &gap, Some(origin), frames).unwrap();
            String::from_utf8(out).unwrap()
        };
        assert!(render(buffer.gaps(), 0).is_empty());
        buffer.push(origin + 960, &silent);
        buffer.push(origin + 1920, &silent);
        for block in 0..4 {
            buffer.read_coverage(origin + 480 * block, &mut silent);
        }
        assert_eq!(buffer.gaps().longest_frames, 960);
        assert!(render(buffer.gaps(), 1920).contains("480 frames and continued through the end"));
        buffer.read_coverage(origin + 1920, &mut silent);
        assert_eq!(
            render(buffer.gaps(), 2400),
            "Microphone last gap lasted 480 frames, followed by 480 consecutive input frames.\n"
        );
        assert!(render(buffer.gaps(), 1919).is_empty());
        assert!(render(buffer.gaps(), 1920).is_empty());
    }

    #[test]
    fn recording_hints_use_whole_take_counters_and_never_offer_new_settings() {
        let clean = GapStats::default();
        let hole = GapStats {
            holes: 128,
            ..clean
        };
        let tracks = [input(128, 128), input(128, 128)];
        for (gaps, expected) in [
            ([hole, clean], vec!["System audio"]),
            ([clean, hole], vec!["Microphone"]),
            ([hole, hole], vec!["System audio", "Microphone"]),
            ([clean, clean], vec![]),
        ] {
            let mut out = Vec::new();
            playback_hints(&mut out, Frames960, false, &tracks, &gaps).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert_eq!(text.lines().count(), expected.len());
            for (line, name) in text.lines().zip(expected) {
                assert!(line.starts_with(&format!("{name}: longest packet was 128 frames")));
                assert!(line.contains("960-frame request"));
                assert!(line.contains("2.67 ms vs 20.00 ms requested"));
                assert!(line.contains("Keep your source playing. Pause other low-latency playback"));
                assert!(line.ends_with("A larger buffer may add delay."));
            }
        }
    }

    #[test]
    fn explain_the_shared_period_once_only_for_an_affected_locked_recording() {
        let clean = GapStats::default();
        let hole = GapStats {
            holes: 128,
            ..clean
        };
        for (length, jump, gaps, expected) in [
            (128, 128, [hole, hole], 1),
            (256, 256, [clean, hole], 1),
            (128, 128, [clean, clean], 0),
            (128, 0, [hole, hole], 0),
            (960, 960, [hole, hole], 0),
        ] {
            let tracks = [input(length, jump), input(length, jump)];
            let mut out = Vec::new();
            playback_hints(&mut out, Frames960, true, &tracks, &gaps).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert_eq!(text.matches("--lock-quantum").count(), expected);
            assert_eq!(text.matches("before starting the next").count(), expected);
            assert!(!report(Frames960, &tracks, gaps).contains("--lock-quantum"));
        }
    }

    const HOLE: u64 = 512;

    #[test]
    fn report_short_packets_on_the_affected_input_even_at_maximum_latency() {
        let clean = GapStats::default();
        let hole = GapStats {
            holes: HOLE,
            ..clean
        };
        let tracks = [input(128, 128), input(512, HOLE)];
        let text = report(Frames960, &tracks, [clean, hole]);
        let message = "Microphone: longest packet was 512 frames with a 960-frame request (10.67 ms vs 20.00 ms requested).";
        assert!(text.contains(message));
        assert_eq!(text.matches("low-latency playback").count(), 1);
        assert!(!text.contains("System audio: longest packet"));
        let text = report(Frames2048, &tracks, [hole; 2]);
        assert_eq!(text.matches("with a 2048-frame request").count(), 2);
        assert_eq!(text.matches("42.67 ms requested").count(), 2);
        assert!(text.contains("increase the player's buffer"));
        assert!(!text.contains("Try a"));
    }

    #[test]
    fn playback_hint_requires_the_whole_range_below_the_current_request() {
        let hole = GapStats {
            holes: HOLE,
            ..Default::default()
        };
        let mut tracks = [input(128, HOLE), input(128, 0)];
        for (low, high, hint) in [
            (128, 512, true),
            (128, 960, false),
            (128, 1024, false),
            (0, 128, false),
            (512, 128, false),
        ] {
            tracks[0].shortest = low;
            tracks[0].longest = high;
            let text = report(Frames960, &tracks, [hole; 2]);
            assert_eq!(text.contains("low-latency playback"), hint);
            if hint {
                assert!(text.contains("System audio: longest packet was 512 frames"));
            }
        }
    }

    #[test]
    fn advice_requires_loss_and_short_packets_on_the_same_route() {
        let clean = GapStats::default();
        let hole = GapStats {
            holes: HOLE,
            ..clean
        };
        let tracks = [input(512, HOLE), input(1024, HOLE)];
        assert!(report(Frames960, &tracks, [clean; 2]).is_empty());
        let mic = report(Frames960, &tracks, [clean, hole]);
        assert!(mic.starts_with("Microphone: 512 frames"));
        assert!(!mic.contains("Try"));
        let longer = report(Frames1024, &tracks, [clean, hole]);
        assert!(
            longer.contains("Microphone: observed packets up to 1024 frames. Try a 2048-frame")
        );
        assert!(!report(Frames2048, &tracks, [hole; 2]).contains("Try"));
        assert!(
            !report(Frames960, &[input(512, 0), input(512, HOLE)], [hole, clean]).contains("Try")
        );
        let both = report(Frames960, &[input(512, HOLE), input(512, HOLE)], [hole; 2]);
        assert_eq!(both.matches("Try a 1024-frame").count(), 1);
        assert_eq!(both.matches("inside the buffered interval").count(), 2);
    }

    #[test]
    fn short_marked_changes_use_corrected_end_and_do_not_require_a_raw_jump() {
        let clean = GapStats::default();
        let loss = GapStats { holes: 73, ..clean };
        for (offset, marked, length, expected) in [
            (73, true, 256, true),
            (96, true, 256, true),
            (97, true, 256, false),
            (73, false, 256, false),
            (73, true, 512, false),
            (0, true, 256, false),
            (-1, true, 256, false),
        ] {
            let mut tracks = [EndpointStats::default(), EndpointStats::default()];
            let mut buffer = Default::default();
            let signal = [[0.5, -0.5]; 512];
            tracks[1].observe(&mut buffer, 0, &signal, false);
            tracks[1].observe(
                &mut buffer,
                (512 + offset) as u64,
                &signal[..length],
                marked,
            );
            let hint = "marked packet length changes with short clock skips";
            let text = report(Frames960, &tracks, [clean, loss]);
            assert_eq!(text.contains(hint), expected);
            if expected {
                assert!(text.contains(&format!(
                    "Microphone {hint}: events 1, corrected frames {offset}."
                )));
                assert!(!text.contains("timestamp gaps"));
            }
            assert!(!report(Frames960, &tracks, [loss, clean]).contains(hint));
        }
    }

    #[test]
    fn rejected_timestamp_does_not_replace_the_last_corrected_end() {
        let mut input = EndpointStats::default();
        let mut buffer = Default::default();
        let signal = [[0.5, -0.5]; 512];
        input.observe(&mut buffer, 100, &signal, false);
        input.observe(&mut buffer, 0, &signal, false);
        input.observe(&mut buffer, 685, &signal[..256], true);
        assert_eq!(input.rejected, 1);
        assert_eq!(input.stamps.gaps, 1);
        assert_eq!(input.dispatch.short_marked_frames, 73);
        assert_eq!(input.dispatch.short_marked_changes, 1);
    }

    #[test]
    fn length_advice_requires_same_packet_and_actual_loss_without_tracing() {
        let clean = GapStats::default();
        let loss = GapStats {
            holes: 256,
            ..clean
        };
        let mut tracks = [EndpointStats::default(), EndpointStats::default()];
        let mut buffer = Default::default();
        // A change at +96 frames is within tolerance. The next gap has no
        // change. Only the third boundary has both a change and a gap.
        for (first, len) in [(0, 512), (608, 256), (1024, 256)] {
            tracks[0].observe(&mut buffer, first, &[[0.0; 2]; 512][..len], false);
        }
        let hint = "packet length changed";
        assert!(!report(Frames960, &tracks, [loss, clean]).contains(hint));
        tracks[0].observe(&mut buffer, 1377, &[[0.0; 2]; 512], false);
        let text = report(Frames960, &tracks, [loss, clean]);
        assert!(text.contains("System audio packet length changed at 1 of 2 timestamp gaps. Compare with a fixed PipeWire period."));
        assert!(!report(Frames960, &tracks, [clean, loss]).contains(hint));
        tracks[0].dispatch.native.gaps_at_size_change = 0;
        assert!(!report(Frames960, &tracks, [loss, clean]).contains(hint));
    }

    #[test]
    fn late_gap_counts_distinguish_coincidence_from_separate_intervals() {
        use std::time::{Duration, Instant};
        let clean = GapStats::default();
        let loss = GapStats {
            underrun: 480,
            ..clean
        };
        // All cases have two equal timestamp gaps. A 12 ms interval
        // is still on time for 480 frames, while 13 ms is late.
        for (times, counts, hint) in [
            ([(13, 18), (25, 30)], [0, 0, 1, 1], "PipeWire callback"),
            ([(13, 17), (25, 30)], [1, 1, 0, 0], "Compare capture"),
            ([(12, 18), (24, 31)], [0, 2, 0, 0], "consumer scheduling"),
            ([(12, 17), (24, 29)], [0, 0, 0, 2], "source timestamps"),
        ] {
            let mut tracks = [EndpointStats::default(), EndpointStats::default()];
            let mut buffer = Default::default();
            let start = Instant::now();
            for (stamp, (dequeued, delivered)) in
                [0, 960, 1920].into_iter().zip([(0, 5), times[0], times[1]])
            {
                tracks[1].observe_at(
                    &mut buffer,
                    stamp,
                    &[[0.0; 2]; 480],
                    false,
                    start + Duration::from_millis(delivered),
                    start + Duration::from_millis(dequeued),
                );
            }
            let text = report(Frames960, &tracks, [clean, loss]);
            let [d, m, b, n] = counts;
            assert!(text.contains(&format!(
                "Microphone timestamp gaps (2) with late intervals at dequeue only ({d}), delivery only ({m}), both ({b}) or neither ({n})."
            )));
            assert!(text.contains(hint));
            assert!(!report(Frames960, &tracks, [loss, clean]).contains("timestamp gaps"));
        }
    }

    #[test]
    fn incomplete_or_impossible_pairs_do_not_produce_timing_advice() {
        let mut input = EndpointStats::default();
        input.stamps.packets = 4;
        input.stamps.gaps = 2;
        input.stamps.late_gaps = 1;
        for (packets, gaps, late, both) in [
            (3, 2, 1, 0),
            (4, 1, 1, 0),
            (4, 2, 2, 0),
            (4, 2, 0, 1),
            (4, 2, 2, 2),
        ] {
            input.dispatch.native.packets = packets;
            input.dispatch.native.gaps = gaps;
            input.dispatch.native.late_gaps = late;
            input.dispatch.late_gap_at_both = both;
            let mut out = Vec::new();
            gap_timing(&mut out, "System audio", &input).unwrap();
            assert!(out.is_empty());
        }
    }

    #[test]
    fn gap_waits_keep_original_indices_first_ties_and_fractional_periods() {
        let mut out = Vec::new();
        let waits = [
            (480, None),
            (512, Some(10_666_666)),
            (512, Some(10_666_667)),
            (480, Some(10_000_000)),
            (1024, Some(10_666_667)),
            (0, Some(u64::MAX)),
        ];
        write_gap_waits(&mut out, "Microphone", 8, waits.into_iter()).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            concat!(
                "Microphone capture worker runnable wait measured at 4 of 6 traced gaps (8 total). Peak 10666667 ns at gap 2. Wait reached one packet period in 2 measured intervals.\n",
                "Microphone largest wait relative to packet duration at traced gap 2 (10666667 ns runnable wait, prior packet 512 frames). Check CPU contention and compare with encoding paused.\n"
            )
        );
    }

    #[test]
    fn relative_wait_peak_uses_the_prior_packet_and_keeps_the_first_tie() {
        let waits = [
            (1024, Some(32_000_000)),
            (128, None),
            (240, Some(10_000_000)),
            (480, Some(20_000_000)),
        ];
        let mut out = Vec::new();
        write_gap_waits(&mut out, "System audio", 9, waits.into_iter()).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("Peak 32000000 ns at gap 0."));
        assert!(text.contains("relative to packet duration at traced gap 2 (10000000 ns runnable wait, prior packet 240 frames)"));
        assert_eq!(text.matches("Check CPU contention").count(), 1);
    }

    #[test]
    fn relative_wait_requires_one_full_period_and_handles_large_values() {
        let mut out = Vec::new();
        let short = [(512, Some(10_666_666)), (0, Some(u64::MAX)), (128, None)];
        write_gap_waits(&mut out, "Microphone", 3, short.into_iter()).unwrap();
        assert!(
            !String::from_utf8(out)
                .unwrap()
                .contains("Check CPU contention")
        );
        let mut out = Vec::new();
        let long = [(480, Some(10_000_000)), (512, Some(u64::MAX))];
        write_gap_waits(&mut out, "Microphone", 2, long.into_iter()).unwrap();
        assert!(
            String::from_utf8(out)
                .unwrap()
                .contains("relative to packet duration at traced gap 1")
        );
    }

    #[test]
    fn gap_waits_distinguish_missing_samples_from_measured_zero() {
        let render = |count, wait| {
            let mut out = Vec::new();
            write_gap_waits(&mut out, "System audio", count, [(480, wait)].into_iter()).unwrap();
            String::from_utf8(out).unwrap()
        };
        assert!(render(1, None).ends_with("Wait unavailable.\n"));
        assert!(render(1, Some(0)).contains("Peak 0 ns at gap 0."));
        assert!(render(0, Some(1)).is_empty());
    }

    #[test]
    fn zero_wait_advice_excludes_unknown_intervals_and_omitted_gaps() {
        let waits = [
            (512, None),
            (512, Some(0)),
            (0, Some(0)),
            (512, Some(42)),
            (480, Some(0)),
        ];
        let mut out = Vec::new();
        write_gap_waits(&mut out, "Microphone", 9, waits.into_iter()).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("measured at 3 of 5 traced gaps (9 total). Peak 42 ns at gap 3."));
        assert_eq!(
            text.lines().nth(1),
            Some(
                "Microphone recorded zero runnable wait at 2 of 3 measured gaps. Capture can still stall. Check PipeWire xrun counters across those gaps."
            )
        );
        for wait in [None, Some(1)] {
            let mut out = Vec::new();
            write_gap_waits(&mut out, "Microphone", 1, [(480, wait)].into_iter()).unwrap();
            assert!(!String::from_utf8(out).unwrap().contains("xrun"));
        }
    }

    #[test]
    fn late_matches_are_specific_to_the_input_and_underrun() {
        let clean = GapStats::default();
        let loss = GapStats {
            underrun: 1440,
            ..clean
        };
        let arrivals = LateFrames {
            within_10ms: 192,
            through_50ms: 480,
            through_200ms: 32,
        };
        let inputs = [input(512, 0), input(512, 0)];
        for gaps in [[clean, loss], [loss, loss]] {
            let mut out = Vec::new();
            write(
                &mut out,
                Frames960,
                &inputs,
                &gaps,
                &[LateFrames::default(), arrivals],
            )
            .unwrap();
            let text = String::from_utf8(out).unwrap();
            assert!(text.contains("Microphone: 1440 frames were beyond the available audio at read time. Late input matched 704 positions within 9600 frames of the read cursor, including 192 within 480."));
            assert_eq!(
                text.contains("No late matches observed"),
                gaps[0].underrun > 0
            );
            assert_eq!(text.contains("System audio"), gaps[0].underrun > 0);
            assert!(!text.contains("Try a"));
        }
    }

    #[test]
    fn late_silent_samples_are_counted_once_after_successive_reads() {
        let mut buffer = studio_core::audio::TimelineBuffer::default();
        let mut silent = [[0.0; 2]; studio_core::audio::FRAMES];
        for start in [0, 480] {
            buffer.read_coverage(start, &mut silent);
        }
        for _ in 0..2 {
            buffer.push(288, &silent);
        }
        let mut out = Vec::new();
        write(
            &mut out,
            Frames960,
            &[input(480, 0), input(480, 0)],
            &[buffer.gaps(), GapStats::default()],
            &[buffer.late_frames(), LateFrames::default()],
        )
        .unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("System audio: 960 frames"));
        assert!(text.contains("Late input matched 480 positions within 9600 frames of the read cursor, including 288 within 480."));
        assert!(!text.contains("Microphone"));
    }

    #[test]
    fn either_input_can_rule_out_a_longer_request() {
        let tracks = [input(512, HOLE), input(512, HOLE)];
        let hole = GapStats {
            holes: HOLE,
            ..Default::default()
        };
        for other in [
            GapStats {
                expired: 30,
                ..Default::default()
            },
            GapStats {
                underrun: 60,
                ..Default::default()
            },
        ] {
            for pair in [[other, hole], [hole, other]] {
                let text = report(Frames960, &tracks, pair);
                assert_eq!(text.matches("timestamp gaps (1)").count(), 2);
                assert_eq!(text.matches("frames were").count(), 2);
                assert!(!text.contains("Try"));
                assert_eq!(text.contains("older than"), other.expired == 30);
                assert_eq!(text.contains("at read time"), other.underrun == 60);
            }
        }
    }
}
