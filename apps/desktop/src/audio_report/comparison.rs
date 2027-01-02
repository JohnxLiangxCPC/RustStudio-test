//! Compare the last two successful takes in memory. Never retain input identities,
//! the output directory, or a chain of reports from earlier recordings.
use super::Ui;
use std::fmt::Write;
use studio_recorder::{Control, RecordingMode};

#[derive(Clone, Copy)]
struct Saved {
    frames: u64,
    holes: [u64; 2],
    shared: u64,
    mode: RecordingMode,
    packets: [Option<(u64, u64)>; 2],
    // Initial length, temporary length and number of temporary raw packets.
    returns: [Option<(u64, u64, u64)>; 2],
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    rejected_repeats: [Option<u64>; 2],
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    first_repeats: [Option<studio_recorder::RepeatComparison>; 2],
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    first_intervals: [Option<studio_recorder::RepeatTiming>; 2],
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    request: u32,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    steady_requested: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    short_audio_slice: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    worker_cpus_at_open: Option<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    worker_cpus: Option<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    worker_timing: Option<studio_platform::linux::audio::DispatchTiming>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    recording_timing: Option<studio_platform::linux::audio::DispatchTiming>,
}

// Packet lengths describe the whole raw input, including rejected packets.
// Missing measurements must not invalidate an otherwise complete saved mix.
pub(super) fn packet_range(timing: studio_recorder::InputTiming) -> Option<(u64, u64)> {
    let sizes = timing.packet_sizes?;
    let (min, max) = (sizes.minimum, sizes.maximum);
    let rest = sizes.packets.checked_sub(1)?;
    if min == 0
        || min > max
        || sizes.changes > rest
        || (sizes.changes == 0) != (min == max)
        || sizes.rejected_frames > sizes.raw_frames
        || timing.gaps > rest
        || timing.dequeue.is_some_and(|t| t.packets != sizes.packets)
    {
        return None;
    }
    // Both endpoints must have occurred at least once.
    let low = u128::from(min) * u128::from(rest) + u128::from(max);
    let high = u128::from(max) * u128::from(rest) + u128::from(min);
    (low..=high)
        .contains(&u128::from(sizes.raw_frames))
        .then_some((min, max))
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn repeat_count(timing: studio_recorder::InputTiming) -> Option<u64> {
    let dequeue = timing.dequeue?;
    let count = dequeue.rejected_repeat_after_gap;
    // Each match needs two accepted packets and a rejection. The rejection
    // cannot be part of the next match or itself begin a forward gap.
    (count <= timing.gaps
        && count <= dequeue.packets / 3
        && timing.gaps.checked_add(count)? < dequeue.packets)
        .then_some(count)
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn first_repeat(timing: studio_recorder::InputTiming) -> Option<studio_recorder::RepeatComparison> {
    let remaining = repeat_count(timing)?.checked_sub(1)?;
    let first = timing.dequeue?.first_repeat?;
    let frames = first
        .equal
        .checked_add(first.different)?
        .checked_add(first.unavailable)?;
    let (low, high) = packet_range(timing)?;
    let minimum = low.max(studio_core::audio::TIMESTAMP_TOLERANCE + 1);
    let budget = timing.packet_sizes?.rejected_frames.checked_sub(frames)?;
    ((minimum..=high).contains(&frames) && remaining <= budget / minimum).then_some(first)
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn append_worker_rates(
    text: &mut String,
    scope: &str,
    timing: Option<studio_platform::linux::audio::DispatchTiming>,
) {
    let Some(t) = timing.filter(|t| !t.elapsed.is_zero()) else {
        return;
    };
    // Each counter range has its own clock, independent of saved video length.
    let elapsed = t.elapsed.as_nanos();
    let rate = |ns| super::worker_rate(ns, elapsed, 1_000);
    let ms = (elapsed + 500_000) / 1_000_000;
    write!(
        text,
        "\nAudio worker {scope}  ·  {}.{:03} s  ·  CPU {} ms/s  ·  Runnable wait ",
        ms / 1000,
        ms % 1000,
        rate(t.runtime_ns)
    )
    .unwrap();
    if t.runnable_wait_ns == 0 {
        text.push_str("unavailable (0 ns recorded, kernel wait accounting may be off)");
    } else {
        write!(text, "{} ms/s", rate(t.runnable_wait_ns)).unwrap();
    }
    write!(
        text,
        "  ·  {} scheduling slices/s",
        super::worker_rate(t.timeslices, elapsed, 1_000_000_000)
    )
    .unwrap();
}

impl Saved {
    fn capture(take: &crate::Recorder, control: &Control) -> Option<Self> {
        let timing = take.saved_inputs.as_ref()?.each_ref().map(|i| i.timing);
        let saved = Self {
            frames: control.published_submission_frames()?,
            holes: take.published_input_holes?,
            shared: take.published_shared_holes?,
            mode: control.mode(),
            packets: timing.map(|t| t.and_then(packet_range)),
            returns: timing.map(|t| t.and_then(super::packet_return)),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            rejected_repeats: timing.map(|t| t.and_then(repeat_count)),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            first_repeats: timing.map(|t| t.and_then(first_repeat)),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            first_intervals: timing.map(|t| t?.dequeue?.first_repeat_timing),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            request: control.audio_latency() as u32,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            steady_requested: control.linux_quantum_lock(),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            short_audio_slice: control.short_audio_slice(),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_cpus_at_open: control.audio_cpus_at_open(),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_cpus: control.audio_cpus_at_stop(),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_timing: control.audio_worker_timing(),
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            recording_timing: control.recording_worker_timing(),
        };
        for (i, input) in take.saved_inputs.as_ref()?.iter().enumerate() {
            super::unmatched_waiting_frames(take.missing[i], input)?;
            if saved.holes[i] > input.gaps.holes {
                return None;
            }
        }
        saved.distinct()?;
        Some(saved)
    }

    fn distinct(self) -> Option<u64> {
        let [system, mic] = self.holes;
        let count = system.checked_sub(self.shared)?.checked_add(mic)?;
        (self.frames > 0 && self.shared <= mic && count <= self.frames).then_some(count)
    }

    fn rate(self, frames: u64) -> String {
        let ms = frames as f64 * 60_000.0 / self.frames as f64;
        if frames > 0 && ms < 0.01 {
            "<0.01".into()
        } else {
            format!("{ms:.2}")
        }
    }

    fn append(self, text: &mut String, label: &str) {
        write!(
            text,
            "\n{label}  ·  {}  ·  {:.3} s",
            self.mode.name(),
            self.frames as f64 / 48_000.0
        )
        .unwrap();
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        write!(text, "  ·  {} frames requested", self.request).unwrap();
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        {
            super::append_audio_cpus(text, self.worker_cpus_at_open, self.worker_cpus);
            if self.worker_cpus == Some(1) && self.holes != [0, 0] {
                text.push_str(". If your launcher restricts CPUs, compare a take with normal desktop settings.");
            }
            append_worker_rates(text, "incl. preview", self.worker_timing);
            append_worker_rates(text, "after preview", self.recording_timing);
        }
        if self.packets.iter().any(Option::is_some) {
            text.push_str("\nRaw packet sizes (frames)");
            for (name, range) in ["System", "Mic"].into_iter().zip(self.packets) {
                write!(text, "  ·  {name} ").unwrap();
                match range {
                    Some((lo, hi)) if lo != hi => write!(text, "{lo}–{hi}").unwrap(),
                    Some((size, _)) => write!(text, "{size}").unwrap(),
                    None => text.push_str("unavailable"),
                }
            }
        }
        for (name, sequence) in ["System audio", "Microphone"].into_iter().zip(self.returns) {
            if let Some(sequence) = sequence {
                super::append_packet_return(text, name, sequence);
            }
        }
        for (name, n) in [
            ("System audio", self.holes[0]),
            ("Microphone", self.holes[1]),
            ("Both at once", self.shared),
        ] {
            let unit = if n == 1 { "frame" } else { "frames" };
            write!(text, "\n{name}  ·  {n} {unit}  ·  {} ms/min", self.rate(n)).unwrap();
        }
    }
}

#[derive(Default)]
pub(crate) struct Comparison {
    previous: Option<Saved>,
    current: Option<Saved>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    saves_until_advice: u8,
}

impl Comparison {
    pub(crate) fn save(take: &mut crate::Recorder, control: &Control) {
        let next = Saved::capture(take, control);
        take.gap_comparison.push(next);
    }

    // A completed take with unknown coverage interrupts the pair. A cancelled
    // preview or failed recording never reaches this method.
    fn push(&mut self, next: Option<Saved>) {
        self.previous = self.current;
        self.current = next;
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        if next.is_some() {
            self.saves_until_advice = self.saves_until_advice.saturating_sub(1);
        }
    }

    // Preserve clipboard evidence, but do not suggest a scheduling or latency
    // change from takes made with a different microphone policy or encoder.
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(crate) fn restart_advice(&mut self) {
        self.saves_until_advice = 2;
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(crate) fn latest_settings_match(&self) -> bool {
        self.saves_until_advice < 2
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn advice_pair(&self) -> Option<(Saved, Saved)> {
        self.pair().filter(|_| self.saves_until_advice == 0)
    }

    // A launcher change may require restarting Lite. Keep this one take
    // self-contained so a user can compare copied reports across sessions.
    pub(super) fn saved_rates(&self, take: &crate::Recorder) -> Option<String> {
        let saved = self.current?;
        let union = saved.distinct()?;
        if take.published_input_holes? != saved.holes
            || take.published_shared_holes? != saved.shared
        {
            return None;
        }
        let text = format!(
            "Saved buffer gaps  ·  {}  ·  {:.3} s  ·  ms/min  ·  System {}  ·  Mic {}  ·  Both {}  ·  Either input (overlap counted once) {}",
            saved.mode.name(),
            saved.frames as f64 / 48_000.0,
            saved.rate(saved.holes[0]),
            saved.rate(saved.holes[1]),
            saved.rate(saved.shared),
            saved.rate(union),
        );
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        if saved.worker_cpus == Some(1) && union > 0 {
            return Some(format!(
                "{text}\nOnly one logical CPU was allowed at stop. If your launcher restricts CPUs, save this report and compare another take with normal desktop settings."
            ));
        }
        Some(text)
    }

    fn pair(&self) -> Option<(Saved, Saved)> {
        let (previous, current) = (self.previous?, self.current?);
        let before = previous.distinct()?;
        let after = current.distinct()?;
        // A changed time slice or observed packet duration can affect
        // scheduling even when neither recording lost samples.
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        if previous.short_audio_slice != current.short_audio_slice
            || packet_change(previous, current).is_some()
            // Raw rejections can occur before the saved mix starts.
            || previous
                .rejected_repeats
                .into_iter()
                .chain(current.rejected_repeats)
                .flatten()
                .any(|count| count > 0)
        {
            return Some((previous, current));
        }
        let temporary = previous
            .returns
            .into_iter()
            .chain(current.returns)
            .any(|s| s.is_some());
        (before > 0 || after > 0 || temporary).then_some((previous, current))
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(crate) fn latency_tip(&self, take: &crate::Recorder) -> Option<String> {
        take.saved_files()?;
        let (previous, current) = self.advice_pair()?;
        if current.request <= previous.request
            || current.request != take.audio_latency() as u32
            || previous.mode != current.mode
            || current.mode != take.mode()
            || previous.short_audio_slice != current.short_audio_slice
            || current.short_audio_slice != take.short_audio_slice
            || previous.steady_requested != current.steady_requested
            || current.steady_requested != take.hold_period
        {
            return None;
        }
        // Only compare an input with saved gaps in both takes. The other
        // input may have changed its packet length independently.
        let affected = |i: usize| {
            let (lo, hi) = current.packets[i]?;
            (previous.holes[i] > 0
                && current.holes[i] > 0
                && (1..u64::from(previous.request)).contains(&lo)
                && lo == hi
                && previous.packets[i] == Some((lo, hi)))
            .then_some(lo)
        };
        let detail = match (affected(0), affected(1)) {
            (Some(a), Some(b)) if a == b => format!("both inputs stayed at {a} frames"),
            (Some(a), Some(b)) => format!("system audio stayed at {a} frames and the mic at {b}"),
            (Some(a), None) => format!("system audio stayed at {a} frames"),
            (None, Some(b)) => format!("the mic stayed at {b} frames"),
            _ => return None,
        };
        Some(format!(
            "Input latency request rose from {} to {} frames, but {detail} per packet. Both saves had gaps. Try a larger playback buffer before previewing again.",
            previous.request, current.request
        ))
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(crate) fn short_slice_tip(&self, take: &crate::Recorder) -> Option<String> {
        take.saved_files()?;
        let (previous, current) = self.advice_pair()?;
        if !take.short_audio_slice
            || previous.short_audio_slice
            || !current.short_audio_slice
            || take.mode() != current.mode
            || take.audio_latency() as u32 != current.request
            || take.hold_period != current.steady_requested
        {
            return None;
        }
        let (a, b) = comparable_packets(previous, current)?;
        let cpus = current.worker_cpus.filter(|n| *n > 0)?;
        if a != b
            || previous.worker_cpus != Some(cpus)
            || previous.worker_cpus_at_open != Some(cpus)
            || current.worker_cpus_at_open != Some(cpus)
        {
            return None;
        }
        let rise = |before: u64, after: u64| {
            if u128::from(after) * u128::from(previous.frames)
                <= u128::from(before) * u128::from(current.frames)
            {
                return None;
            }
            let (old, new) = (previous.rate(before), current.rate(after));
            (old != new).then_some((old, new))
        };
        if let Some((old, new)) = rise(previous.distinct()?, current.distinct()?) {
            return Some(format!(
                "Saved buffer gaps rose from {old} to {new} ms/min with the short time slice on. Try turning it off for another take under similar load."
            ));
        }
        // Greater overlap can hide a regression on either or even both inputs.
        let affected = [0, 1].map(|i| rise(previous.holes[i], current.holes[i]));
        let detail = match affected {
            [Some(_), Some(_)] => String::from("Gap rates rose on both inputs"),
            [Some((a, b)), None] => format!("System audio gaps rose from {a} to {b} ms/min"),
            [None, Some((a, b))] => format!("Mic gaps rose from {a} to {b} ms/min"),
            [None, None] => return None,
        };
        Some(format!(
            "{detail} with the short time slice on. Compare both inputs before keeping this setting."
        ))
    }

    pub(super) fn show(&self, ui: &mut Ui) {
        let Some((previous, current)) = self.pair() else {
            return;
        };
        ui.collapsing("Compare buffer gaps", |ui| {
            let text = report(previous, current);
            ui.add(eframe::egui::Label::new(text.as_str()).wrap());
            if ui.small_button("Copy comparison").clicked() {
                ui.ctx().copy_text(text);
            }
        });
    }
}

fn rate_change(previous: Saved, current: Saved, before: u64, after: u64) -> String {
    change(
        previous.frames,
        current.frames,
        before,
        after,
        60_000,
        "ms/min",
    )
}

fn change(old_len: u64, new_len: u64, before: u64, after: u64, scale: u32, unit: &str) -> String {
    // Compare fractions before display rounding. Each product fits in u128.
    let a = u128::from(before) * u128::from(new_len);
    let b = u128::from(after) * u128::from(old_len);
    if a == b {
        String::from("unchanged")
    } else {
        let direction = if b > a { "up" } else { "down" };
        let denominator = u128::from(old_len) * u128::from(new_len);
        let delta = a.abs_diff(b);
        if delta < denominator.div_ceil(u128::from(scale) * 100) {
            format!("{direction} <0.01 {unit}")
        } else {
            let ms = delta as f64 * f64::from(scale) / denominator as f64;
            format!("{direction} {ms:.2} {unit}")
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn comparable_packets(previous: Saved, current: Saved) -> Option<(u64, u64)> {
    if previous.mode != current.mode
        || previous.request != current.request
        || previous.steady_requested != current.steady_requested
    {
        return None;
    }
    // Use raw measurements only. A request need not match the graph period.
    let fixed = |take: Saved| {
        let [Some((lo, hi)), Some(mic)] = take.packets else {
            return None;
        };
        (lo > 0 && lo == hi && mic == (lo, hi)).then_some(lo)
    };
    Some((fixed(previous)?, fixed(current)?))
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn packet_change(previous: Saved, current: Saved) -> Option<(u64, u64)> {
    if previous.short_audio_slice != current.short_audio_slice {
        return None;
    }
    let (before, after) = comparable_packets(previous, current)?;
    (before != after).then_some((before, after))
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn worker_change(previous: Saved, current: Saved) -> Option<String> {
    if previous.short_audio_slice == current.short_audio_slice {
        let (before, after) = comparable_packets(previous, current)?;
        // Equal combined rates can hide a change in which input lost samples.
        if before == after {
            let same = |a: u64, b: u64| {
                u128::from(a) * u128::from(current.frames)
                    == u128::from(b) * u128::from(previous.frames)
            };
            if same(previous.distinct()?, current.distinct()?)
                && same(previous.holes[0], current.holes[0])
                && same(previous.holes[1], current.holes[1])
            {
                return None;
            }
        }
    }
    // Never substitute lifetime counters when either post-preview sample is missing.
    let a = previous.recording_timing?;
    let b = current.recording_timing?;
    let old = u64::try_from(a.elapsed.as_nanos()).ok()?;
    let new = u64::try_from(b.elapsed.as_nanos()).ok()?;
    if old == 0 || new == 0 {
        return None;
    }
    let cpu = change(old, new, a.runtime_ns, b.runtime_ns, 1000, "ms/s");
    let wait = if a.runnable_wait_ns == 0 || b.runnable_wait_ns == 0 {
        // A zero may mean the kernel did not account for runnable wait.
        String::from("unavailable")
    } else {
        change(
            old,
            new,
            a.runnable_wait_ns,
            b.runnable_wait_ns,
            1000,
            "ms/s",
        )
    };
    let slices = change(
        old,
        new,
        a.timeslices,
        b.timeslices,
        1_000_000_000,
        "slices/s",
    );
    Some(format!(
        "After preview  ·  Audio thread CPU {cpu}  ·  Runnable wait {wait}  ·  Scheduling {slices}"
    ))
}

fn combined_change(previous: Saved, current: Saved) -> Option<String> {
    let before = previous.distinct()?;
    let after = current.distinct()?;
    let change = rate_change(previous, current, before, after);
    // A lower union can conceal higher loss on one of the two inputs.
    let [system, mic] =
        [0, 1].map(|i| rate_change(previous, current, previous.holes[i], current.holes[i]));
    let mut text = format!(
        "Either input (overlap counted once)  ·  {} → {} ms/min  ·  {change}\nSystem {system}  ·  Mic {mic}",
        previous.rate(before),
        current.rate(after)
    );
    if previous.shared > 0 || current.shared > 0 {
        let overlap = rate_change(previous, current, previous.shared, current.shared);
        write!(
            text,
            "\nBoth inputs together  ·  {} → {} ms/min  ·  {overlap}",
            previous.rate(previous.shared),
            current.rate(current.shared)
        )
        .unwrap();
    }
    Some(text)
}

fn report(previous: Saved, current: Saved) -> String {
    let mut text = String::from("Buffer gaps per minute of saved video (48 kHz, before volume)");
    if let Some(change) = combined_change(previous, current) {
        write!(text, "\n{change}").unwrap();
    }
    previous.append(&mut text, "Previous");
    current.append(&mut text, "Latest");
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if previous.short_audio_slice || current.short_audio_slice {
        let slice = |short: bool| if short { "500 µs" } else { "inherited" };
        write!(
            text,
            "\nAudio CPU time slice  ·  Previous {}  ·  Latest {}",
            slice(previous.short_audio_slice),
            slice(current.short_audio_slice),
        )
        .unwrap();
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if let Some((a, b)) = packet_change(previous, current) {
        write!(
            text,
            "\nPacket duration on both inputs  ·  {a} frames ({:.2} ms) → {b} frames ({:.2} ms)",
            a as f64 / 48.0,
            b as f64 / 48.0,
        )
        .unwrap();
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if let Some(delta) = worker_change(previous, current) {
        write!(text, "\n{delta}").unwrap();
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if previous.steady_requested || current.steady_requested {
        let state = |requested: bool| if requested { "on" } else { "off" };
        write!(
            text,
            "\nKeep audio period steady  ·  Previous {}  ·  Latest {}",
            state(previous.steady_requested),
            state(current.steady_requested),
        )
        .unwrap();
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let counts = [previous.rejected_repeats[i], current.rejected_repeats[i]];
        if counts.iter().flatten().any(|&count| count > 0) {
            let [before, after] =
                counts.map(|n| n.map_or_else(|| "unavailable".to_owned(), |n| n.to_string()));
            write!(
                text,
                "\n{name} rejected repeated starts after one-packet gaps  ·  Previous {before}  ·  Latest {after}  ·  Raw counts, separate from missing frames."
            )
            .unwrap();
            if previous.first_repeats[i].is_some() || current.first_repeats[i].is_some() {
                let describe = |s: &Saved| match (s.rejected_repeats[i], s.first_repeats[i]) {
                    (Some(0), _) => "no repeat".to_owned(),
                    (Some(_), Some(first)) => first.to_string(),
                    _ => "unavailable".to_owned(),
                };
                write!(
                    text,
                    "\n{name} first rejected repeat vs buffered audio  ·  Previous {}  ·  Latest {}",
                    describe(&previous),
                    describe(&current),
                )
                .unwrap();
            }
            for (label, take) in [("Previous", &previous), ("Latest", &current)] {
                if take.rejected_repeats[i].is_some_and(|n| n > 0)
                    && take.first_repeats[i].is_some()
                    && let Some(interval) = take.first_intervals[i]
                {
                    write!(
                        text,
                        "\n{name} return to first rejected repeat  ·  {label}  ·  {interval}"
                    )
                    .unwrap();
                    if let Some(sample) = interval.dispatch {
                        write!(
                            text,
                            "\n{name} first repeat dispatch  ·  {label}  ·  {sample}"
                        )
                        .unwrap();
                    }
                }
            }
        }
        if previous.holes[i] == 0 && current.holes[i] == 0 {
            continue;
        }
        let (Some((a, b)), Some((lo, hi))) = (previous.packets[i], current.packets[i]) else {
            continue;
        };
        // Overlapping ranges cannot establish a direction for every packet.
        if previous.request == current.request {
            let direction = if hi < a {
                "shorter"
            } else if lo > b {
                "longer"
            } else {
                continue;
            };
            write!(
                text,
                "\n{name} packets were {direction} in the latest take with the same {}-frame request. Check which playback apps were active.",
                current.request
            )
            .unwrap();
        } else if lo == hi && (a, b) == (lo, hi) {
            write!(
                text,
                "\n{name} used {lo}-frame packets in both takes despite the change in requested latency."
            )
            .unwrap();
        }
    }
    text.push_str("\nShared frames count toward both inputs. Expired frames and waits for input are excluded. Check that the sources and load were similar.");
    text
}

// Headless report viewport, independent of the scroll position of other controls.
#[cfg(test)]
pub(crate) fn copy_comparison(app: &mut crate::Desktop, size: eframe::egui::Vec2) -> String {
    use eframe::egui;
    let ctx = egui::Context::default();
    ctx.all_styles_mut(|s| s.animation_time = 0.0);
    let render = |app: &mut crate::Desktop, events| {
        let raw = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, size)),
            events,
            ..Default::default()
        };
        let mut output = ctx.run_ui(raw, |ui| app.offer_audio_report(ui));
        output.textures_delta.clear();
        output
    };
    let click = |app: &mut crate::Desktop, label: &str| {
        let pos = render(app, vec![])
            .shapes
            .into_iter()
            .find_map(|item| match item.shape {
                egui::Shape::Text(t) if t.galley.text() == label => {
                    Some(t.visual_bounding_rect().center())
                }
                _ => None,
            })
            .expect(label);
        let button = |pressed| egui::Event::PointerButton {
            pos,
            button: egui::PointerButton::Primary,
            pressed,
            modifiers: egui::Modifiers::NONE,
        };
        render(app, vec![egui::Event::PointerMoved(pos), button(true)]);
        render(app, vec![button(false)]).platform_output.commands
    };
    assert!(click(app, "Compare buffer gaps").is_empty());
    let commands = click(app, "Copy comparison");
    match commands.as_slice() {
        [egui::OutputCommand::CopyText(s)] => s.clone(),
        _ => panic!("expected one comparison"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use eframe::egui;

    fn take(frames: u64, holes: [u64; 2], shared: u64) -> Saved {
        Saved {
            frames,
            holes,
            shared,
            mode: RecordingMode::Hd30,
            packets: [None; 2],
            returns: [None; 2],
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            rejected_repeats: [None; 2],
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            first_repeats: [None; 2],
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            first_intervals: [None; 2],
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            request: 960,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            steady_requested: false,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            short_audio_slice: false,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_cpus_at_open: None,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_cpus: None,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            worker_timing: None,
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            recording_timing: None,
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn rejected_repeat_counts_distinguish_zero_from_unavailable() {
        use studio_recorder::{DequeueTiming, InputTiming};
        let count = |packets, gaps, repeats| {
            repeat_count(InputTiming {
                gaps,
                dequeue: Some(DequeueTiming {
                    packets,
                    rejected_repeat_after_gap: repeats,
                    ..Default::default()
                }),
                ..Default::default()
            })
        };
        assert_eq!(repeat_count(InputTiming::default()), None);
        assert_eq!(count(0, 0, 0), None);
        assert_eq!(count(3, 1, 0), Some(0));
        assert_eq!(count(6, 2, 2), Some(2));
        assert_eq!(count(5, 2, 2), None);
        assert_eq!(count(6, 1, 2), None);
        assert_eq!(count(6, 4, 2), None);
        assert_eq!(count(6, u64::MAX, 1), None);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn first_repeat_checks_length_budget_and_keeps_each_saved_input_separate() {
        use studio_recorder::{DequeueTiming, InputPacketSizes, InputTiming, RepeatComparison};
        let first = RepeatComparison {
            equal: 3,
            different: 120,
            unavailable: 5,
        };
        let timing = |count, rejected, value| InputTiming {
            gaps: 2,
            dequeue: Some(DequeueTiming {
                packets: 6,
                rejected_repeat_after_gap: count,
                first_repeat: Some(value),
                ..Default::default()
            }),
            packet_sizes: Some(InputPacketSizes {
                packets: 6,
                minimum: 128,
                maximum: 128,
                changes: 0,
                raw_frames: 768,
                rejected_frames: rejected,
            }),
            ..Default::default()
        };
        assert_eq!(first_repeat(timing(2, 256, first)), Some(first));
        assert_eq!(first_repeat(timing(2, 255, first)), None);
        assert_eq!(first_repeat(timing(0, 128, first)), None);
        for equal in [2, 4, u64::MAX] {
            let invalid = RepeatComparison { equal, ..first };
            assert_eq!(first_repeat(timing(1, 256, invalid)), None);
        }
        let mut a = take(48_000, [0, 0], 0);
        let mut b = a;
        a.rejected_repeats = [Some(1), None];
        a.first_repeats = [Some(first), None];
        b.rejected_repeats = [Some(0), Some(2)];
        b.first_repeats = [None, Some(first)];
        let text = report(a, b);
        assert!(text.contains(&format!(
            "System audio first rejected repeat vs buffered audio  ·  Previous {first}  ·  Latest no repeat"
        )));
        assert!(text.contains(&format!(
            "Microphone first rejected repeat vs buffered audio  ·  Previous unavailable  ·  Latest {first}"
        )));
        assert_eq!(text.matches("first rejected repeat").count(), 2);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn first_intervals_need_a_valid_repeat_on_the_same_input_and_take() {
        let mut a = take(48_000, [0, 0], 0);
        let first = studio_recorder::RepeatComparison {
            equal: 0,
            different: 128,
            unavailable: 0,
        };
        let interval = studio_recorder::RepeatTiming {
            dequeue: std::time::Duration::from_nanos(24000),
            delivery: std::time::Duration::from_nanos(8500),
            graph_step: Some(0),
            stream_step: Some(0),
            dispatch: Some(studio_recorder::RepeatDispatch {
                same_dispatch: true,
                queue_change: -128,
            }),
        };
        let next = studio_recorder::RepeatTiming {
            graph_step: Some(-1),
            stream_step: None,
            dispatch: Some(studio_recorder::RepeatDispatch {
                same_dispatch: false,
                queue_change: 0,
            }),
            ..interval
        };
        a.rejected_repeats = [Some(1), Some(0)];
        a.first_repeats = [Some(first); 2];
        a.first_intervals = [Some(interval); 2];
        let mut b = a;
        b.rejected_repeats = [Some(1), Some(1)];
        b.first_repeats = [None, Some(first)];
        b.first_intervals = [Some(next); 2];
        let text = report(a, b);
        assert_eq!(text.matches("return to first rejected repeat").count(), 2);
        assert!(text.contains(&format!(
            "System audio return to first rejected repeat  ·  Previous  ·  {interval}"
        )));
        assert!(text.contains(&format!(
            "Microphone return to first rejected repeat  ·  Latest  ·  {next}"
        )));
        assert_eq!(text.matches("first repeat dispatch").count(), 2);
        assert!(text.contains(
            "System audio first repeat dispatch  ·  Previous  ·  same dispatch true, queue change -128 frames"
        ));
        assert!(text.contains(
            "Microphone first repeat dispatch  ·  Latest  ·  same dispatch false, queue change 0 frames"
        ));
        b.first_intervals[1].as_mut().unwrap().dispatch = None;
        let partial = report(a, b);
        assert_eq!(partial.matches("first repeat dispatch").count(), 1);
        assert_eq!(
            partial.matches("return to first rejected repeat").count(),
            2
        );
        a.first_intervals = [None; 2];
        b.rejected_repeats = [None; 2];
        assert!(!report(a, b).contains("return to first rejected repeat"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn repeated_start_alone_opens_a_comparison_without_claiming_mix_loss() {
        let mut clean = take(48_000, [0, 0], 0);
        clean.rejected_repeats = [Some(0), None];
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let history = &mut app.recorder.gap_comparison;
        history.push(Some(clean));
        history.push(Some(clean));
        assert!(history.pair().is_none());
        let mut rejected = clean;
        rejected.rejected_repeats = [Some(0), Some(1)];
        history.push(Some(rejected));
        let copied = copy_comparison(&mut app, egui::vec2(640.0, 900.0));
        assert_eq!(copied, report(clean, rejected));
        assert!(copied.contains("Previous unavailable  ·  Latest 1  ·  Raw counts"));
        assert!(!copied.contains("Audio CPU time slice"));
        let history = &mut app.recorder.gap_comparison;
        history.push(Some(clean));
        assert!(history.pair().is_some());
        history.push(Some(clean));
        assert!(history.pair().is_none());
        rejected.rejected_repeats = [Some(1), None];
        history.push(Some(rejected));
        assert!(history.pair().is_some());
        history.push(None);
        assert!(history.pair().is_none());
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn comparison_copies_per_input_repeat_counts_separately_from_buffer_holes() {
        let mut a = take(48_000, [48, 0], 0);
        let mut b = take(96_000, [0, 0], 0);
        let change = combined_change(a, b);
        assert!(!report(a, b).contains("rejected repeated starts"));
        a.rejected_repeats = [Some(0), Some(1)];
        b.rejected_repeats = [None, Some(0)];
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let text = copy_comparison(&mut app, egui::vec2(640.0, 900.0));
        assert_eq!(text, report(a, b));
        assert_eq!(change, combined_change(a, b));
        assert_eq!(text.matches("rejected repeated starts").count(), 1);
        assert!(text.contains("Microphone rejected repeated starts"));
        assert!(text.contains("Previous 1  ·  Latest 0  ·  Raw counts"));
        a.rejected_repeats = [Some(2), None];
        assert!(report(a, b).contains("Previous 2  ·  Latest unavailable"));
        assert!(report(b, a).contains("Previous unavailable  ·  Latest 2"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn recording_worker_rates_keep_each_takes_own_time_base() {
        let mut a = take(48000, [128, 0], 0);
        let b = take(96000, [0, 0], 0);
        let timing = studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::from_secs(4),
            runtime_ns: 100_000_000,
            runnable_wait_ns: 20_000_000,
            timeslices: 10,
        };
        a.worker_timing = Some(timing);
        a.recording_timing = Some(studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::from_secs(2),
            runnable_wait_ns: 8_000_000,
            ..timing
        });
        let text = report(a, b);
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(
            previous.contains(
                "incl. preview  ·  4.000 s  ·  CPU 25.00 ms/s  ·  Runnable wait 5.00 ms/s"
            )
        );
        assert!(
            previous.contains(
                "after preview  ·  2.000 s  ·  CPU 50.00 ms/s  ·  Runnable wait 4.00 ms/s"
            )
        );
        assert!(!latest.contains("after preview"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn comparison_worker_rates_use_preview_time_and_preserve_unknowns() {
        let mut a = take(48000, [128, 0], 0);
        let mut b = take(96000, [0, 0], 0);
        let timing = studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::from_secs(4),
            runtime_ns: 100_000_000,
            runnable_wait_ns: 1,
            timeslices: 1,
        };
        a.worker_timing = Some(timing);
        b.worker_timing = Some(studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::ZERO,
            ..timing
        });
        let text = report(a, b);
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(previous.contains("4.000 s  ·  CPU 25.00 ms/s  ·  Runnable wait <0.01 ms/s"));
        assert!(!latest.contains("Runnable wait"));
        assert!(!text.contains("accounting may be off"));
        b.worker_timing = a.worker_timing;
        a.worker_timing = None;
        let text = report(a, b);
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(!previous.contains("Runnable wait"));
        assert!(latest.contains("CPU 25.00 ms/s"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn comparison_worker_rates_copy_zero_and_round_each_worker_independently() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let mut a = take(48000, [128, 0], 0);
        let mut b = take(48000, [0, 0], 0);
        let timing = studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::from_secs(2),
            runtime_ns: 10_010_000,
            runnable_wait_ns: 0,
            timeslices: 15,
        };
        a.worker_timing = Some(timing);
        b.worker_timing = Some(studio_platform::linux::audio::DispatchTiming {
            elapsed: std::time::Duration::from_millis(2500),
            runnable_wait_ns: 25_000,
            ..timing
        });
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let text = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        assert_eq!(text, report(a, b));
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(previous.contains("2.000 s  ·  CPU 5.01 ms/s  ·  Runnable wait unavailable"));
        assert!(previous.contains("0 ns recorded"));
        assert!(!previous.contains("Runnable wait 0.00 ms/s"));
        assert!(previous.contains("kernel wait accounting may be off"));
        assert!(latest.contains("2.500 s  ·  CPU 4.00 ms/s  ·  Runnable wait 0.01 ms/s"));
        assert!(!latest.contains("accounting may be off"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn comparison_cpu_snapshots_survive_independent_missing_readings() {
        let mut a = take(48000, [128, 0], 0);
        let mut b = take(48000, [0, 0], 0);
        a.worker_cpus_at_open = Some(1);
        b.worker_cpus = Some(4);
        let text = report(a, b);
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(previous.contains("Audio worker at open  ·  Allowed logical CPUs 1"));
        assert!(!previous.contains("at stop"));
        assert!(!latest.contains("at open"));
        assert!(latest.contains("Audio worker at stop  ·  Allowed logical CPUs 4"));
        assert!(!text.contains("launcher"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn comparison_cpu_snapshots_follow_each_take_on_the_clipboard() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let mut a = take(48000, [128, 0], 0);
        a.worker_cpus_at_open = Some(4);
        a.worker_cpus = Some(1);
        let mut b = take(96000, [0, 0], 0);
        b.worker_cpus_at_open = Some(2);
        b.worker_cpus = Some(4);
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let text = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        assert_eq!(text, report(a, b));
        let (previous, latest) = text.split_once("Latest").unwrap();
        assert!(previous.contains("at open  ·  Allowed logical CPUs 4"));
        assert!(previous.contains("at stop  ·  Allowed logical CPUs 1."));
        assert!(latest.contains("at open  ·  Allowed logical CPUs 2"));
        assert!(latest.contains("at stop  ·  Allowed logical CPUs 4"));
        assert_eq!(text.matches("launcher").count(), 1);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn final_affinity_hint_requires_one_allowed_cpu_and_saved_holes_on_that_take() {
        let mut lost = take(48000, [128, 0], 0);
        let mut clean = take(48000, [0, 0], 0);
        assert!(!report(lost, clean).contains("Audio worker"));
        clean.worker_cpus = Some(1);
        lost.worker_cpus = Some(4);
        let text = report(lost, clean);
        assert!(text.contains("Allowed logical CPUs 4"));
        assert!(text.contains("Allowed logical CPUs 1"));
        assert!(!text.contains("launcher"));
        lost.worker_cpus = Some(1);
        assert_eq!(report(clean, lost).matches("launcher").count(), 1);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn measured_packet_duration_compares_clean_saves_after_preview() {
        use std::time::Duration;
        use studio_platform::linux::audio::DispatchTiming;

        let timing = DispatchTiming {
            elapsed: Duration::from_secs(1),
            runtime_ns: 10_000_000,
            runnable_wait_ns: 3_000_000,
            timeslices: 10,
        };
        let mut a = take(48000, [0, 0], 0);
        a.packets = [Some((128, 128)); 2];
        a.worker_timing = Some(timing);
        let b = Saved {
            packets: [Some((256, 256)); 2],
            recording_timing: Some(DispatchTiming {
                elapsed: Duration::from_secs(2),
                runtime_ns: 20_000_000,
                runnable_wait_ns: 2_000_000,
                ..timing
            }),
            ..a
        };
        assert!(worker_change(a, b).is_none());
        a.recording_timing = Some(timing);
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let copied = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        let line = "Packet duration on both inputs  ·  128 frames (2.67 ms) → 256 frames (5.33 ms)";
        assert_eq!(copied.matches(line).count(), 1);
        assert!(copied.contains("CPU unchanged  ·  Runnable wait down 2.00 ms/s"));
        assert!(!copied.contains("Audio CPU time slice"));
        assert!(report(b, a).contains("256 frames (5.33 ms) → 128 frames (2.67 ms)"));
        assert!(report(b, a).contains("Runnable wait up 2.00 ms/s"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn measured_packet_duration_requires_matching_settings_and_fixed_inputs() {
        let mut a = take(48000, [0, 0], 0);
        a.packets = [Some((128, 128)); 2];
        let mut b = a;
        for packets in [
            a.packets,
            [Some((256, 256)), None],
            [Some((256, 256)), Some((128, 128))],
            [Some((128, 256)); 2],
            [Some((0, 0)); 2],
        ] {
            b.packets = packets;
            assert!(packet_change(a, b).is_none());
            assert!(packet_change(b, a).is_none());
        }
        b.packets = [Some((256, 256)); 2];
        assert_eq!(packet_change(a, b), Some((128, 256)));
        for other in [
            Saved {
                mode: RecordingMode::FullHd30,
                ..b
            },
            Saved { request: 480, ..b },
            Saved {
                steady_requested: true,
                ..b
            },
            Saved {
                short_audio_slice: true,
                ..b
            },
        ] {
            assert!(packet_change(a, other).is_none());
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn unchanged_packet_size_takes_precedence_over_another_latency_button() {
        use studio_platform::linux::audio::AudioLatency::{Frames1024, Frames2048};

        let mut app = crate::Desktop::new(false);
        let r = &mut app.recorder;
        r.set_audio_latency(Frames1024);
        super::super::tests::finish_take(r, 1);
        r.take_latency = Frames1024;
        // Seed the same pending action as a saved take with short packets.
        r.remember_interrupted_check();
        assert_eq!(r.suggested_latency(), Some(Frames2048));
        let first = Saved {
            mode: r.mode(),
            packets: [Some((128, 128)); 2],
            ..take(48_000, [128, 0], 0)
        };
        let current = Saved {
            request: 1024,
            ..first
        };
        r.gap_comparison.push(Some(first));
        r.gap_comparison.push(Some(current));

        let ctx = egui::Context::default();
        let visible = |app: &mut crate::Desktop| {
            let mut output = ctx.run_ui(Default::default(), |ui| app.settings(ui));
            output.textures_delta.clear();
            let mut counts = [0; 2];
            for shape in output.shapes {
                if let egui::Shape::Text(t) = shape.shape {
                    let label = t.galley.text();
                    counts[0] += usize::from(label.starts_with("Input latency request rose"));
                    counts[1] += usize::from(label == "Try 2048 frames");
                }
            }
            counts
        };
        assert_eq!(visible(&mut app), [1, 0]);
        assert_eq!(app.recorder.audio_latency(), Frames1024);
        app.confirm = true;
        assert_eq!(visible(&mut app), [0, 0]);
        app.confirm = false;
        app.recorder.gap_comparison.previous = Some(Saved {
            packets: [Some((256, 256)); 2],
            ..first
        });
        assert_eq!(visible(&mut app), [0, 1]);
        app.recorder.set_audio_latency(Frames2048);
        assert_eq!(visible(&mut app), [0, 0]);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn latency_tip_requires_persistent_gaps_on_the_same_fixed_input() {
        use studio_platform::linux::audio::AudioLatency::Frames1024;

        let mut app = crate::Desktop::new(false);
        let recorder = &mut app.recorder;
        recorder.audio_latency = Frames1024;
        super::super::tests::finish_take(recorder, 1);
        let mut a = take(48_000, [128, 256], 0);
        a.mode = recorder.mode();
        a.packets = [Some((128, 128)), Some((256, 256))];
        let b = Saved { request: 1024, ..a };
        let mut pair = Comparison::default();
        pair.push(Some(a));
        pair.push(Some(b));
        let note = pair.latency_tip(recorder).unwrap();
        assert!(note.contains("960 to 1024"));
        assert!(note.contains("system audio stayed at 128 frames and the mic at 256"));
        let mut other = b;
        other.packets[0] = Some((128, 256));
        pair.current = Some(other);
        assert!(
            pair.latency_tip(recorder)
                .unwrap()
                .contains("the mic stayed")
        );
        other.holes[1] = 0;
        pair.current = Some(other);
        assert!(pair.latency_tip(recorder).is_none());
        let mut variants = [a; 7];
        variants[0].holes = [0, 0];
        variants[1].packets = [None; 2];
        variants[2].packets = [Some((512, 512)); 2];
        variants[3].short_audio_slice = true;
        variants[4].steady_requested = true;
        variants[5].request = 1024;
        variants[6].request = 2048;
        pair.current = Some(b);
        for previous in variants {
            pair.previous = Some(previous);
            assert!(pair.latency_tip(recorder).is_none());
        }
        pair.previous = Some(a);
        recorder.gap_comparison = pair;
        let ctx = egui::Context::default();
        let visible = |app: &mut crate::Desktop| {
            let mut output = ctx.run_ui(Default::default(), |ui| app.settings(ui));
            output.textures_delta.clear();
            output
                .shapes
                .iter()
                .any(|item| matches!(&item.shape, egui::Shape::Text(t) if t.galley.text() == note))
        };
        assert!(visible(&mut app));
        app.confirm = true;
        assert!(!visible(&mut app));
        app.confirm = false;
        app.recorder.hold_period = true;
        assert!(!visible(&mut app));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn audio_advice_needs_new_takes_after_microphone_or_encoder_changes() {
        use studio_platform::linux::audio::AudioLatency::Frames1024;
        use studio_platform::linux_codecs::hardware::Backend;

        let mut app = crate::Desktop::new(false);
        let recorder = &mut app.recorder;
        super::super::tests::finish_take(recorder, 1);
        recorder.set_audio_latency(Frames1024);
        let first = Saved {
            mode: recorder.mode(),
            packets: [Some((128, 128)); 2],
            worker_cpus: Some(3),
            worker_cpus_at_open: Some(3),
            ..take(48_000, [128, 128], 128)
        };
        let raised = Saved {
            request: 1024,
            ..first
        };
        let shorter = Saved {
            short_audio_slice: true,
            holes: [256, 256],
            shared: 256,
            ..raised
        };
        recorder.gap_comparison.push(Some(first));
        recorder.gap_comparison.push(Some(raised));
        let tip = |r: &crate::Recorder| r.gap_comparison.latency_tip(r);
        recorder.keep_microphone(false);
        recorder.set_hardware(None);
        assert!(tip(recorder).is_some());
        recorder.keep_microphone(true);
        assert!(tip(recorder).is_none());
        recorder.keep_microphone(false);
        assert!(tip(recorder).is_none());
        assert!(recorder.gap_comparison.pair().is_some());
        recorder.short_audio_slice = true;
        let slice = |r: &crate::Recorder| r.gap_comparison.short_slice_tip(r);
        assert!(!recorder.gap_comparison.latest_settings_match());
        recorder.gap_comparison.push(Some(shorter));
        assert!(recorder.gap_comparison.latest_settings_match());
        assert!(slice(recorder).is_none());
        recorder.gap_comparison.push(Some(raised));
        recorder.gap_comparison.push(Some(shorter));
        assert!(slice(recorder).is_some());
        recorder.set_hardware(Some(Backend::Nvenc));
        assert!(slice(recorder).is_none());
        recorder.set_hardware(None);
        assert!(slice(recorder).is_none());
        let (a, b) = recorder.gap_comparison.pair().unwrap();
        assert!(report(a, b).contains("Latest 500 µs"));
        recorder.gap_comparison.push(None);
        recorder.gap_comparison.push(Some(first));
        assert_eq!(recorder.gap_comparison.saves_until_advice, 1);
        recorder.short_audio_slice = false;
        recorder.gap_comparison.push(Some(raised));
        assert!(tip(recorder).is_some());
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_slice_tip_requires_comparable_saves_and_current_settings() {
        let mut app = crate::Desktop::new(false);
        let recorder = &mut app.recorder;
        recorder.short_audio_slice = true;
        super::super::tests::finish_take(recorder, 1);
        let mut a = take(48_000, [24, 24], 24);
        a.mode = recorder.mode();
        a.request = recorder.audio_latency() as u32;
        a.packets = [Some((128, 128)); 2];
        a.worker_cpus = Some(3);
        a.worker_cpus_at_open = Some(3);
        let b = Saved {
            frames: 96_000,
            holes: [96, 96],
            shared: 96,
            short_audio_slice: true,
            ..a
        };
        let mut pair = Comparison::default();
        pair.push(Some(a));
        pair.push(Some(b));
        let note = pair.short_slice_tip(recorder).unwrap();
        assert!(note.contains("30.00 to 60.00 ms/min"));
        recorder.hold_period = true;
        assert!(pair.short_slice_tip(recorder).is_none());
        recorder.hold_period = false;
        recorder.short_audio_slice = false;
        assert!(pair.short_slice_tip(recorder).is_none());
        recorder.short_audio_slice = true;
        let mut others = [b; 8];
        others[0].frames = 192_000;
        others[1].frames = 240_000;
        others[2].worker_cpus = Some(2);
        others[3].worker_cpus_at_open = None;
        others[4].packets = [Some((256, 256)); 2];
        others[5].packets = [Some((64, 128)); 2];
        others[6].request += 1;
        others[7].short_audio_slice = false;
        for other in others {
            pair.current = Some(other);
            assert!(pair.short_slice_tip(recorder).is_none());
        }
        pair.current = Some(b);
        recorder.gap_comparison = pair;
        let ctx = egui::Context::default();
        let shows_tip = |app: &mut crate::Desktop| {
            let mut output = ctx.run_ui(Default::default(), |ui| app.settings(ui));
            output.textures_delta.clear();
            output
                .shapes
                .iter()
                .any(|item| matches!(&item.shape, egui::Shape::Text(t) if t.galley.text() == note))
        };
        assert!(shows_tip(&mut app));
        app.confirm = true;
        assert!(!shows_tip(&mut app));
        app.confirm = false;
        app.recorder.short_audio_slice = false;
        assert!(!shows_tip(&mut app));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_slice_tip_checks_each_input_even_when_combined_gaps_fall() {
        let mut app = crate::Desktop::new(false);
        let recorder = &mut app.recorder;
        recorder.short_audio_slice = true;
        super::super::tests::finish_take(recorder, 1);
        let a = Saved {
            mode: recorder.mode(),
            request: recorder.audio_latency() as u32,
            packets: [Some((128, 128)); 2],
            worker_cpus: Some(3),
            worker_cpus_at_open: Some(3),
            ..take(48_000, [16, 16], 0)
        };
        let mut pair = Comparison::default();
        pair.push(Some(a));
        let mut b = Saved {
            frames: 96_000,
            holes: [32, 48],
            shared: 32,
            short_audio_slice: true,
            ..a
        };
        pair.push(Some(b));
        let note = pair.short_slice_tip(recorder).unwrap();
        assert!(note.starts_with("Mic gaps rose from 20.00 to 30.00 ms/min"));
        b.holes.swap(0, 1);
        pair.current = Some(b);
        let text = pair.short_slice_tip(recorder).unwrap();
        assert!(text.starts_with("System audio gaps rose from 20.00 to 30.00 ms/min"));
        b.holes = [48, 48];
        pair.current = Some(b);
        let text = pair.short_slice_tip(recorder).unwrap();
        assert!(text.starts_with("Gap rates rose on both inputs"));
        b.shared = 0;
        pair.current = Some(b);
        let text = pair.short_slice_tip(recorder).unwrap();
        assert!(text.starts_with("Saved buffer gaps rose from 40.00 to 60.00 ms/min"));
        b.shared = 49;
        pair.current = Some(b);
        assert!(pair.short_slice_tip(recorder).is_none());
        b.shared = 32;
        b.worker_cpus = None;
        pair.current = Some(b);
        assert!(pair.short_slice_tip(recorder).is_none());

        b.worker_cpus = Some(3);
        b.holes = [32, 48];
        pair.current = Some(b);
        recorder.gap_comparison = pair;
        let ctx = egui::Context::default();
        let displayed = |app: &mut crate::Desktop| {
            let mut output = ctx.run_ui(Default::default(), |ui| app.settings(ui));
            output.textures_delta.clear();
            output
                .shapes
                .iter()
                .filter(|item| matches!(&item.shape, egui::Shape::Text(t) if t.galley.text() == note))
                .count()
        };
        assert_eq!(displayed(&mut app), 1);
        app.recorder.short_audio_slice = false;
        assert_eq!(displayed(&mut app), 0);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn fixed_packets_compare_worker_when_any_saved_gap_rate_changes() {
        use std::time::Duration;
        use studio_platform::linux::audio::DispatchTiming;

        let mut a = take(48_000, [128, 128], 128);
        a.packets = [Some((128, 128)); 2];
        let timing = DispatchTiming {
            elapsed: Duration::from_secs(1),
            runtime_ns: 10_000_000,
            runnable_wait_ns: 2_000_000,
            timeslices: 12,
        };
        a.recording_timing = Some(timing);
        let mut b = Saved {
            frames: 96_000,
            shared: 0,
            recording_timing: Some(DispatchTiming {
                elapsed: Duration::from_secs(2),
                ..timing
            }),
            ..a
        };
        // Both takes lose the same fraction of the mix. The second take
        // loses half as much on each individual input and has no overlap.
        assert!(report(a, b).contains("Runnable wait down 1.00 ms/s"));
        let mut scaled = Saved {
            holes: [256, 256],
            shared: 256,
            ..b
        };
        assert!(worker_change(a, scaled).is_none());
        scaled.holes[1] -= 1;
        scaled.shared -= 1;
        assert!(worker_change(a, scaled).is_some());
        scaled.holes.swap(0, 1);
        assert!(worker_change(a, scaled).is_some());
        b.shared = 128;
        assert!(report(a, b).contains("After preview  ·  Audio thread CPU down 5.00 ms/s"));
        assert!(report(b, a).contains("Runnable wait up 1.00 ms/s"));
        assert!(!report(a, b).contains("Packet duration on both inputs"));
        b.packets[1] = Some((128, 256));
        assert!(worker_change(a, b).is_none());
        b.packets = a.packets;
        b.request = 480;
        assert!(worker_change(a, b).is_none());
        b.request = a.request;
        b.recording_timing = None;
        b.worker_timing = Some(timing);
        assert!(worker_change(a, b).is_none());
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_audio_slice_changes_use_only_post_preview_measurements() {
        use std::time::Duration;
        use studio_platform::linux::audio::DispatchTiming;

        let t = DispatchTiming {
            elapsed: Duration::from_secs(1),
            runtime_ns: 10_000_000,
            runnable_wait_ns: 2_000_000,
            timeslices: 12,
        };
        let mut a = take(48000, [0, 0], 0);
        a.worker_timing = Some(t);
        let mut b = Saved {
            short_audio_slice: true,
            recording_timing: Some(DispatchTiming {
                elapsed: Duration::from_secs(2),
                runtime_ns: 20_000_001,
                runnable_wait_ns: 1_000_000,
                ..t
            }),
            ..a
        };
        assert!(worker_change(a, b).is_none());
        a.recording_timing = Some(t);
        assert!(worker_change(b, b).is_none());
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let line =
            "After preview  ·  Audio thread CPU up <0.01 ms/s  ·  Runnable wait down 1.50 ms/s";
        let copied = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        assert_eq!(copied.matches(line).count(), 1);
        assert!(copied.contains("12.00 scheduling slices/s"));
        assert!(copied.contains("6.00 scheduling slices/s"));
        assert!(copied.contains("Scheduling down 6.00 slices/s"));
        assert!(report(b, a).contains("CPU down <0.01 ms/s  ·  Runnable wait up 1.50 ms/s"));
        b.recording_timing = Some(DispatchTiming {
            runnable_wait_ns: 0,
            ..t
        });
        assert!(report(a, b).contains("CPU unchanged  ·  Runnable wait unavailable"));
        b.recording_timing.as_mut().unwrap().elapsed = Duration::ZERO;
        assert!(worker_change(a, b).is_none());
        b.recording_timing.as_mut().unwrap().elapsed = Duration::MAX;
        assert!(worker_change(a, b).is_none());
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn scheduling_rates_follow_their_own_intervals_when_wait_accounting_is_off() {
        use std::time::Duration;
        use studio_platform::linux::audio::DispatchTiming;

        let t = DispatchTiming {
            elapsed: Duration::from_secs(4),
            runtime_ns: 10_000_000,
            runnable_wait_ns: 0,
            timeslices: 20,
        };
        let mut a = take(48000, [0, 0], 0);
        a.worker_timing = Some(t);
        a.recording_timing = Some(DispatchTiming {
            elapsed: Duration::from_secs(2),
            timeslices: 9,
            ..t
        });
        a.packets = [Some((128, 128)); 2];
        let mut b = Saved {
            packets: [Some((256, 256)); 2],
            recording_timing: Some(DispatchTiming {
                elapsed: Duration::from_secs(1),
                timeslices: 6,
                ..t
            }),
            ..a
        };
        let text = report(a, b);
        assert_eq!(text.matches("5.00 scheduling slices/s").count(), 2);
        assert!(text.contains("4.50 scheduling slices/s"));
        assert!(text.contains("Runnable wait unavailable  ·  Scheduling up 1.50 slices/s"));
        b.recording_timing = a.recording_timing;
        assert!(report(a, b).contains("Scheduling unchanged"));
        b.recording_timing.as_mut().unwrap().elapsed += Duration::from_nanos(1);
        assert!(report(a, b).contains("Scheduling down <0.01 slices/s"));
        b.recording_timing = None;
        assert!(!report(a, b).contains("Scheduling down"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_audio_slice_comparison_keeps_each_saved_request() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let normal = take(48_000, [128, 0], 0);
        let short = Saved {
            short_audio_slice: true,
            ..take(96_000, [0, 0], 0)
        };
        assert!(!report(normal, normal).contains("Audio CPU time slice"));
        assert!(report(short, normal).contains("Previous 500 µs  ·  Latest inherited"));
        assert!(report(short, short).contains("Previous 500 µs  ·  Latest 500 µs"));
        app.recorder.gap_comparison.push(Some(normal));
        app.recorder.gap_comparison.push(Some(short));
        app.recorder.short_audio_slice = false;
        let copied = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        assert_eq!(copied, report(normal, short));
        assert!(copied.contains("Previous inherited  ·  Latest 500 µs"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn period_comparison_uses_each_saved_setting_even_after_a_change() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let normal = take(48_000, [128, 0], 0);
        let held = Saved {
            steady_requested: true,
            ..take(96_000, [0, 0], 0)
        };
        assert!(!report(normal, normal).contains("Keep audio period steady"));
        assert!(report(held, normal).contains("Previous on  ·  Latest off"));
        assert!(report(held, held).contains("Previous on  ·  Latest on"));
        app.recorder.gap_comparison.push(Some(normal));
        app.recorder.gap_comparison.push(Some(held));
        app.recorder.hold_period = false;
        let copied = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        assert_eq!(copied, report(normal, held));
        assert_eq!(
            copied
                .matches("Keep audio period steady  ·  Previous off  ·  Latest on")
                .count(),
            1
        );
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn same_request_only_reports_disjoint_ranges_on_affected_inputs() {
        let mut a = take(48_000, [0, 256], 0);
        a.packets = [Some((512, 512)), Some((256, 512))];
        let mut b = take(96_000, [0, 0], 0);
        b.packets = [Some((128, 128)), Some((64, 128))];
        let text = report(a, b);
        assert!(text.contains("Microphone packets were shorter in the latest take"));
        assert!(!text.contains("System audio packets were"));
        assert!(report(b, a).contains("Microphone packets were longer"));
        for range in [None, Some((64, 256)), Some((300, 300)), Some((512, 960))] {
            b.packets[1] = range;
            assert!(!report(a, b).contains("packets were"));
            assert!(!report(b, a).contains("packets were"));
        }
        b.packets[1] = Some((128, 128));
        b.request = 1024;
        assert!(!report(a, b).contains("packets were"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn same_request_clipboard_keeps_opposite_input_changes_separate() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let mut a = take(48_000, [128, 0], 0);
        a.packets = [Some((512, 512)), Some((128, 128))];
        let mut b = take(96_000, [0, 256], 0);
        b.packets = [Some((128, 128)), Some((512, 512))];
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let text = copy_comparison(&mut app, egui::vec2(400.0, 800.0));
        assert_eq!(text, report(a, b));
        assert_eq!(text.matches("same 960-frame request").count(), 2);
        assert!(text.contains("System audio packets were shorter"));
        assert!(text.contains("Microphone packets were longer"));
        assert!(!app.audio_report().contains("same 960-frame request"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn changed_request_requires_fixed_packets_and_a_gap_on_that_input() {
        let mut a = take(48_000, [128, 0], 0);
        a.packets = [Some((128, 128)), Some((512, 512))];
        let mut b = a;
        b.holes = [0, 0];
        let note = "packets in both takes";
        assert!(!report(a, b).contains(note));
        b.request = 2048;
        for text in [report(a, b), report(b, a)] {
            assert!(text.contains("System audio used 128-frame packets in both takes"));
            assert_eq!(text.matches(note).count(), 1);
        }
        for size in [None, Some((64, 128)), Some((512, 512))] {
            b.packets[0] = size;
            assert!(!report(a, b).contains(note));
            assert!(!report(b, a).contains(note));
        }
        a.packets[0] = Some((128, 256));
        b.packets[0] = a.packets[0];
        assert!(!report(a, b).contains(note));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn changed_request_uses_the_two_saved_takes_in_the_comparison_clipboard() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let mut a = take(48_000, [128, 0], 0);
        a.packets = [Some((128, 128)), Some((512, 512))];
        let mut b = take(96_000, [0, 512], 0);
        b.request = 1024;
        b.packets = a.packets;
        app.recorder.gap_comparison.push(Some(a));
        app.recorder.gap_comparison.push(Some(b));
        let text = copy_comparison(&mut app, egui::vec2(400.0, 800.0));
        assert_eq!(text, report(a, b));
        assert_eq!(text.matches("packets in both takes").count(), 2);
        assert!(text.contains("Microphone used 512-frame packets"));
        assert!(!app.audio_report().contains("packets in both takes"));
    }

    #[test]
    fn packet_sizes_are_independent_of_the_request_and_saved_duration() {
        let mut a = take(48000, [128, 0], 0);
        let mut b = take(48000, [0, 0], 0);
        a.packets = [Some((128, 512)), None];
        b.packets = [Some((512, 512)), Some((256, 256))];
        let text = report(a, b);
        let rows: Vec<_> = text
            .lines()
            .filter(|s| s.starts_with("Raw packet"))
            .collect();
        assert_eq!(
            rows,
            [
                "Raw packet sizes (frames)  ·  System 128–512  ·  Mic unavailable",
                "Raw packet sizes (frames)  ·  System 512  ·  Mic 256",
            ]
        );
        b.packets = [None; 2];
        assert!(!report(b, b).contains("Raw packet"));
    }

    #[test]
    fn packet_ranges_require_consistent_counts_and_reachable_extrema() {
        use studio_recorder::{InputPacketSizes, InputTiming};
        let pair = InputPacketSizes {
            packets: 2,
            raw_frames: 640,
            rejected_frames: 128,
            minimum: 128,
            maximum: 512,
            changes: 1,
        };
        let range = |sizes| {
            packet_range(InputTiming {
                packet_sizes: Some(sizes),
                ..Default::default()
            })
        };
        assert_eq!(range(pair), Some((128, 512)));
        for invalid in [
            InputPacketSizes {
                raw_frames: 639,
                ..pair
            },
            InputPacketSizes {
                raw_frames: 641,
                ..pair
            },
            InputPacketSizes { changes: 0, ..pair },
            InputPacketSizes { changes: 2, ..pair },
            InputPacketSizes {
                rejected_frames: 641,
                ..pair
            },
            InputPacketSizes { packets: 0, ..pair },
            InputPacketSizes {
                packets: u64::MAX,
                ..pair
            },
        ] {
            assert_eq!(range(invalid), None);
        }
        let fixed = InputPacketSizes {
            packets: 1,
            maximum: 128,
            raw_frames: 128,
            changes: 0,
            ..pair
        };
        assert_eq!(range(fixed), Some((128, 128)));
        assert_eq!(
            packet_range(InputTiming {
                gaps: 1,
                packet_sizes: Some(fixed),
                ..Default::default()
            }),
            None
        );
    }

    #[test]
    fn input_changes_can_move_in_opposite_directions_when_the_total_falls() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let history = &mut app.recorder.gap_comparison;
        history.push(Some(take(48_000, [48, 96], 24)));
        history.push(Some(take(96_000, [144, 144], 144)));
        let text = copy_comparison(&mut app, egui::vec2(360.0, 680.0));
        assert!(text.contains("150.00 → 90.00 ms/min  ·  down 60.00 ms/min"));
        assert!(text.contains("Both inputs together  ·  30.00 → 90.00 ms/min  ·  up 60.00 ms/min"));
        assert_eq!(
            text.lines().nth(2),
            Some("System up 30.00 ms/min  ·  Mic down 30.00 ms/min")
        );
        assert!(!app.audio_report().contains("System up"));
    }

    #[test]
    fn temporary_lengths_follow_their_own_saved_input_even_without_holes() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let fixed = take(48_000, [0, 0], 0);
        let mut first = fixed;
        first.packets[0] = Some((128, 256));
        first.returns[0] = Some((256, 128, 7));
        let mut next = fixed;
        next.packets[1] = Some((128, 512));
        next.returns[1] = Some((128, 512, 1));
        app.recorder.gap_comparison.push(Some(first));
        app.recorder.gap_comparison.push(Some(next));
        let text = copy_comparison(&mut app, egui::vec2(480.0, 900.0));
        let (a, b) = text.split_once("\nLatest  ·").unwrap();
        assert!(a.contains("System audio  ·  256 → 128 → 256 frames  ·  7 packets at 128"));
        assert!(b.contains("Microphone  ·  128 → 512 → 128 frames  ·  1 packet at 512"));
        assert_eq!(text.matches("Raw packet lengths").count(), 2);
        assert!(!text.contains("Both inputs together"));
        let history = &mut app.recorder.gap_comparison;
        history.push(Some(fixed));
        assert!(history.pair().is_some());
        history.push(Some(fixed));
        assert!(history.pair().is_none());
        history.push(Some(next));
        assert!(history.pair().is_some());
        history.push(None);
        assert!(history.pair().is_none());
    }

    #[test]
    fn compare_simultaneous_gaps_independently_of_the_union() {
        let single = take(48_000, [48, 0], 0);
        let shared = take(96_000, [96, 96], 96);
        let line = "Both inputs together  ·  ";
        assert!(!report(single, single).contains(line));
        assert!(report(shared, single).contains("60.00 → 0.00 ms/min  ·  down 60.00 ms/min"));
        let equal = report(shared, take(48_000, [48, 48], 48));
        assert!(equal.contains("Both inputs together  ·  60.00 → 60.00 ms/min  ·  unchanged"));
        let a = take(u64::MAX, [2, 2], 1);
        let b = take(u64::MAX, [2, 2], 2);
        assert!(
            report(a, b).contains("Both inputs together  ·  <0.01 → <0.01 ms/min  ·  up <0.01")
        );
        assert!(combined_change(shared, take(48_000, [0, 48], 48)).is_none());
    }

    #[test]
    fn input_changes_preserve_small_shifts_and_exact_ties() {
        let a = take(u64::MAX, [u64::MAX, 0], 0);
        let b = take(u64::MAX, [u64::MAX - 1, 1], 0);
        assert!(report(a, b).contains("System down <0.01 ms/min  ·  Mic up <0.01 ms/min"));
        let a = take(48_000, [48, 96], 24);
        let b = take(96_000, [96, 192], 0);
        assert!(report(a, b).contains("System unchanged  ·  Mic unchanged"));
        assert!(report(a, b).contains("150.00 → 180.00 ms/min  ·  up 30.00 ms/min"));
    }

    #[test]
    fn compare_union_rates_before_rounding_and_account_for_different_lengths() {
        let a = take(48_000, [48, 96], 24);
        let b = take(96_000, [144, 144], 144);
        assert!(report(a, b).contains("150.00 → 90.00 ms/min  ·  down 60.00 ms/min"));
        assert!(report(b, a).contains("90.00 → 150.00 ms/min  ·  up 60.00 ms/min"));
        let same = take(96_000, [240, 0], 0);
        assert!(report(a, same).contains("150.00 → 150.00 ms/min  ·  unchanged"));
        let clear = take(96_000, [0, 0], 0);
        assert!(report(clear, a).contains("0.00 → 150.00 ms/min  ·  up 150.00 ms/min"));
        assert!(combined_change(a, take(96_000, [1, 0], 1)).is_none());
        assert!(combined_change(take(0, [0, 0], 0), b).is_none());
    }

    #[test]
    fn sub_display_changes_keep_their_direction_at_large_counts() {
        let a = take(u64::MAX, [u64::MAX, 0], 0);
        let b = take(u64::MAX, [u64::MAX - 1, 0], 0);
        assert!(report(a, b).contains("60000.00 → 60000.00 ms/min  ·  down <0.01 ms/min"));
        assert!(report(b, a).contains("up <0.01 ms/min"));
        assert!(report(a, a).contains("unchanged"));
    }

    #[test]
    fn rates_use_each_saved_duration_and_preserve_the_intersection() {
        let a = take(48_000, [48, 96], 24);
        let b = take(96_000, [96, 0], 0);
        assert_eq!(a.distinct(), Some(120));
        let text = report(a, b);
        assert!(text.contains("System audio  ·  48 frames  ·  60.00 ms/min"));
        assert!(text.contains("System audio  ·  96 frames  ·  60.00 ms/min"));
        assert!(text.contains("Both at once  ·  24 frames  ·  30.00 ms/min"));
        assert!(text.contains("Microphone  ·  0 frames  ·  0.00 ms/min"));
        assert!(report(a, take(10_000_000, [1, 0], 0)).contains("1 frame  ·  <0.01 ms/min"));
    }

    #[test]
    fn missing_or_invalid_measurements_do_not_bridge_unrelated_saves() {
        let lost = take(48000, [128, 0], 0);
        let clear = take(48000, [0, 0], 0);
        for invalid in [
            None,
            Some(take(0, [0, 0], 0)),
            Some(take(10, [8, 9], 1)),
            Some(take(12, [4, 1], 2)),
            Some(take(12, [1, 4], 2)),
            Some(take(u64::MAX, [u64::MAX, 1], 0)),
        ] {
            let mut history = Comparison::default();
            history.push(Some(lost));
            assert!(history.pair().is_none());
            history.push(invalid);
            assert!(history.pair().is_none());
            history.push(Some(clear));
            assert!(history.pair().is_none());
            history.push(Some(clear));
            assert!(history.pair().is_none());
            history.push(Some(lost));
            assert!(history.pair().is_some());
            history.push(Some(clear));
            assert!(history.pair().is_some());
        }
    }

    #[test]
    fn standalone_report_has_only_the_latest_saved_rates_and_counts_overlap_once() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        app.recorder.published_input_holes = Some([48, 96]);
        app.recorder.published_shared_holes = Some(24);
        app.recorder
            .gap_comparison
            .push(Some(take(48000, [48, 96], 24)));
        let text = app.audio_report();
        assert!(text.contains("Saved buffer gaps  ·  720p30  ·  1.000 s  ·  ms/min  ·  System 60.00  ·  Mic 120.00  ·  Both 30.00  ·  Either input (overlap counted once) 150.00"));
        assert!(!text.contains("Previous"));
        app.recorder.published_shared_holes = None;
        assert!(!app.audio_report().contains("Saved buffer gaps"));
        app.recorder.published_shared_holes = Some(0);
        app.recorder.published_input_holes = Some([0, 0]);
        app.recorder
            .gap_comparison
            .push(Some(take(96000, [0, 0], 0)));
        let text = app.audio_report();
        assert_eq!(text.matches("Saved buffer gaps").count(), 1);
        assert!(text.contains("2.000 s  ·  ms/min  ·  System 0.00"));
        assert!(!text.contains("150.00"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn standalone_cpu_advice_requires_buffer_gaps_in_saved_video() {
        let mut app = crate::Desktop::new(false);
        super::super::tests::finish_take(&mut app.recorder, 1);
        for (cpus, holes, expected) in [
            (None, 1, false),
            (Some(4), 1, false),
            (Some(1), 1, true),
            (Some(1), 0, false),
        ] {
            let mut sample = take(10_000_000, [0, holes], 0);
            sample.worker_cpus = cpus;
            app.recorder.published_input_holes = Some(sample.holes);
            app.recorder.published_shared_holes = Some(0);
            app.recorder.gap_comparison.push(Some(sample));
            let report = app.audio_report();
            assert_eq!(report.contains("save this report"), expected);
            assert_eq!(report.contains("Mic <0.01"), holes > 0);
        }
    }

    #[test]
    fn comparison_is_separate_from_the_single_take_clipboard() {
        let mut app = crate::Desktop::new(false);
        let previous = take(48000, [96, 0], 0);
        let latest = take(96000, [0, 0], 0);
        super::super::tests::finish_take(&mut app.recorder, 1);
        let history = &mut app.recorder.gap_comparison;
        history.push(Some(previous));
        history.push(Some(latest));
        assert!(!app.audio_report().contains("Previous"));
        assert_eq!(
            copy_comparison(&mut app, egui::vec2(360.0, 680.0)),
            report(previous, latest)
        );
        app.recorder.select("", true, 1, 1, [100; 2]);
        let mut output =
            egui::Context::default().run_ui(Default::default(), |ui| app.offer_audio_report(ui));
        output.textures_delta.clear();
        assert!(!output.shapes.into_iter().any(|item| matches!(item.shape, egui::Shape::Text(t) if t.galley.text()=="Compare buffer gaps")));
        super::super::tests::finish_take(&mut app.recorder, 1);
        assert!(app.recorder.gap_comparison.pair().is_none());
    }
}
