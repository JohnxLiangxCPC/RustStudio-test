//! Private tone fixture only. Keep enough metadata to align later gaps with
//! the profiler without extending the full scheduler and delivery history.
use super::{Boundary, ClockAnchor, Interval, MAX_GAPS, NativePollTiming, Stats, recording_wait};
use std::io::{self, Write};

const LIMIT: usize = 4096;

struct Edge {
    packet: u64,
    start: u64,
    frames: u64,
    before: u64,
    after: u64,
    wait: char,
    event: char,
    peer: char,
    earlier_wait: Option<char>,
    direct: Option<char>,
    callback: Option<Callback>,
}

struct Callback {
    first: std::time::Instant,
    offset: u64,
    remaining: u64,
    prior_frames: u64,
    before_poll: u64,
    first_process: u64,
    until_dequeue: u64,
    spa: Option<[u32; 3]>,
}

impl Callback {
    fn read(prior: &Boundary, current: &Boundary, poll: &NativePollTiming) -> Option<Self> {
        // Both inputs share this poll. Its first callback can belong to the peer.
        let start = prior.dispatch.checked_add(poll.before_final_poll)?;
        if start.checked_add(poll.until_dequeue)? != current.dequeued || prior.frames == 0 {
            return None;
        }
        let first = start.checked_add(poll.until_first_process?)?;
        let offset = poll.input_after_first?;
        let remaining = current
            .dequeued
            .checked_duration_since(first.checked_add(offset)?)?;
        let spa = recording_wait::final_event_ns(poll).and(poll.phases);
        Some(Self {
            first,
            offset: offset.as_nanos().try_into().ok()?,
            remaining: remaining.as_nanos().try_into().ok()?,
            prior_frames: prior.frames,
            before_poll: poll.before_final_poll.as_nanos().try_into().ok()?,
            first_process: poll.until_first_process?.as_nanos().try_into().ok()?,
            until_dequeue: poll.until_dequeue.as_nanos().try_into().ok()?,
            spa: spa.map(|p| p.wall_ns),
        })
    }
}

pub(super) struct Tail(Vec<Edge>);

impl Stats {
    pub(in crate::audio_probe) fn enable_tone_tail(&mut self) {
        self.tone_tail = Some(Tail(Vec::with_capacity(LIMIT)));
    }
}

// A lone poll can be classified without interpreting a sum as one wait.
// Preserve the route even when the optional SPA timing is missing.
fn earlier(
    poll: Option<&NativePollTiming>,
    classify: impl Fn(Option<u64>) -> char,
) -> (char, Option<char>) {
    let Some(p) = poll else {
        return ('U', None);
    };
    match p.intervening_polls {
        0 => return ('N', None),
        1 => {}
        _ => return ('M', None),
    }
    let Some(work) = p.intervening_work else {
        return ('W', None);
    };
    let (kind, index) = match (work.with_callback, work.timeouts, work.interrupted) {
        (1, 0, 0) => match work.callback_skips() {
            Some([route]) if route.peer_pcm_only() => {
                let wait = recording_wait::peer_wait_ns(p);
                return (wait.map_or('D', |ns| classify(Some(u64::from(ns)))), None);
            }
            Some([route]) if *route == Default::default() => ('E', 0),
            Some([_]) => ('C', 0),
            _ => return ('W', None),
        },
        (0, 1, 0) => ('T', 1),
        (0, 0, 1) => ('I', 2),
        (0, 0, 0) if work.ready_polls == 1 => ('R', 2),
        _ => return ('W', None),
    };
    let wait = work.spa_wall_ns().map(|times| u64::from(times[index][1]));
    (kind, Some(classify(wait)))
}

// Wall time runs from the previous dispatch through this input's dequeue.
// Runnable wait overlaps those phases and must never be added to them.
fn direct(poll: Option<&NativePollTiming>, frames: u64) -> Option<char> {
    let poll = poll?;
    let long =
        |ns: u128| ns * u128::from(studio_media::SAMPLE_RATE) >= u128::from(frames) * 1_000_000_000;
    let (event, after) = recording_wait::final_event_ns(poll)?;
    if poll.intervening_polls != 0 || long(event.into()) {
        return None;
    }
    let before = poll.before_final_poll.as_nanos();
    let setup = u128::from(poll.phases?.wall_ns[0]);
    Some(match (long(before), long(setup), long(after)) {
        (false, false, false) if long(before + poll.until_dequeue.as_nanos()) => 'G',
        (false, false, false) => 'S',
        (false, true, false) => 'F',
        (false, false, true) => 'A',
        (true, false, false) => {
            let Some(p) = poll.previous_publication else {
                return Some('B');
            };
            publication(
                before,
                [
                    p.transfer_and_unlock.as_nanos(),
                    p.notify.unwrap_or_default().as_nanos(),
                    p.return_to_poll.as_nanos(),
                ],
                long,
            )
        }
        _ => 'M',
    })
}

fn publication(before: u128, parts: [u128; 3], long: impl Fn(u128) -> bool) -> char {
    if parts.iter().sum::<u128>() != before {
        return 'B';
    }
    match parts.map(long) {
        [true, false, false] => 'T',
        [false, true, false] => 'N',
        [false, false, true] => 'R',
        [false, false, false] => 'P',
        _ => 'M',
    }
}

impl Tail {
    pub(super) fn record(
        &mut self,
        packet: u64,
        prior: &Boundary,
        current: &Boundary,
        wait: Option<u64>,
        poll: Option<&NativePollTiming>,
    ) {
        if self.0.len() == LIMIT {
            return;
        }
        // The caller established a forward gap larger than the tolerance.
        let start = prior.first + prior.frames;
        let classify = |duration: Option<u64>| match duration {
            None => 'U',
            Some(ns)
                if u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
                    >= u128::from(prior.frames) * 1_000_000_000 =>
            {
                'L'
            }
            Some(_) => 'S',
        };
        let event_ns = poll
            .and_then(recording_wait::final_event_ns)
            .map(|(ns, _)| u64::from(ns));
        let (peer, earlier_wait) = earlier(poll, classify);
        self.0.push(Edge {
            packet,
            start,
            frames: current.first - start,
            before: prior.graph.cycle,
            after: current.graph.cycle,
            wait: classify(wait),
            event: classify(event_ns),
            peer,
            earlier_wait,
            direct: direct(poll, prior.frames),
            callback: poll.and_then(|p| Callback::read(prior, current, p)),
        });
    }

    pub(super) fn write_callbacks(
        &self,
        out: &mut impl Write,
        name: &str,
        anchor: &ClockAnchor,
    ) -> io::Result<()> {
        let count = self.0.len();
        writeln!(out, "Private tail callbacks {name}: {count} polls")?;
        for (i, edge) in self.0.iter().enumerate() {
            let index = MAX_GAPS + i;
            write!(
                out,
                "Private tail callback {name}: {index} {} ",
                edge.packet
            )?;
            if let Some(sample) = &edge.callback {
                let (low, high) = anchor.offset(sample.first, edge.after);
                write!(
                    out,
                    "{} {low} {high} {} {} poll {} {} {} spa ",
                    sample.prior_frames,
                    sample.offset,
                    sample.remaining,
                    sample.before_poll,
                    sample.first_process,
                    sample.until_dequeue
                )?;
                if let Some([setup, wait, after]) = sample.spa {
                    writeln!(out, "{setup} {wait} {after}")?;
                } else {
                    writeln!(out, "unavailable")?;
                }
            } else {
                writeln!(out, "unavailable")?;
            }
        }
        Ok(())
    }

    pub(super) fn write(
        &self,
        out: &mut impl Write,
        name: &str,
        origin: u64,
        gaps: u64,
        trace: &[Interval],
    ) -> io::Result<()> {
        let remaining = gaps.saturating_sub(MAX_GAPS as u64 + self.0.len() as u64);
        writeln!(
            out,
            "Private gap tail {name}: {} intervals, {remaining} omitted",
            self.0.len()
        )?;
        // The corrected packet position can differ from the driver's
        // cycle. Only report the signed distance to an existing trace point.
        if let Some(gap) = trace.first() {
            writeln!(
                out,
                "Private mix anchor {name}: {} frames from first gap cycle",
                i128::from(origin) - i128::from(gap.before)
            )?;
        }
        for (i, edge) in self.0.iter().enumerate() {
            write!(
                out,
                "Private edge {name}: {} {} {} {} {} {} {} {} {}",
                MAX_GAPS + i,
                edge.packet,
                i128::from(edge.start) - i128::from(origin),
                edge.frames,
                edge.before,
                edge.after,
                edge.wait,
                edge.event,
                edge.peer
            )?;
            if let Some(wait) = edge.earlier_wait {
                write!(out, "{wait}")?;
            }
            writeln!(out)?;
        }
        let prefix = trace
            .iter()
            .map(|row| direct(row.native_poll.as_ref(), row.prior_frames));
        let overflow = self
            .0
            .iter()
            .zip(MAX_GAPS..)
            .map(|(edge, i)| (i, edge.direct));
        for (i, code) in prefix.enumerate().chain(overflow) {
            if let Some(code) = code {
                writeln!(out, "Private direct {name}: {i} {code}")?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::GraphTime;
    use super::*;

    fn clock(i: u64) -> GraphTime {
        GraphTime {
            cycle: i * 256,
            ticks: i * 512,
            rate: (1, 96_000),
        }
    }

    #[test]
    fn tail_begins_after_the_full_trace_and_does_not_change_it() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.enable_tone_tail();
        for i in 0..=66 {
            stats.observe(clock(i), i * 256, 128);
        }
        let mut out = Vec::new();
        stats
            .write_report(&mut out, "system", 66, 65 * 256)
            .unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains("system gap trace: 64 intervals, 2 omitted"));
        assert!(report.contains("Private gap tail system: 2 intervals, 0 omitted"));
        assert!(report.contains("Private mix anchor system: 16640 frames from first gap cycle"));
        assert!(report.contains("Private edge system: 64 65 -128 128 16384 16640 U U U\n"));
        assert!(report.contains("Private edge system: 65 66 128 128 16640 16896 U U U\n"));
        stats.enable_trace();
        assert!(stats.tone_tail.is_none());
    }

    #[test]
    fn compact_callbacks_use_the_local_entry_and_the_same_clock_anchor() {
        use std::time::Duration;
        let ns = Duration::from_nanos;
        let prior = Stats::test_boundary(clock(0), 0, 128);
        let mut current = Stats::test_boundary(clock(1), 256, 512);
        current.dequeued = prior.dispatch + ns(300);
        let mut poll = NativePollTiming {
            poll_request_ms: 10,
            intervening_polls: 0,
            intervening_time: None,
            intervening_work: None,
            previous_publication: None,
            before_final_poll: ns(100),
            until_dequeue: ns(200),
            until_first_process: Some(ns(20)),
            first_process_cpu: None,
            input_after_first: Some(ns(130)),
            phases: Some(studio_platform::linux::audio::NativePollPhases {
                wall_ns: [2, 15, 3],
                cpu_ns: None,
                wait_cpu_ns: None,
            }),
        };
        let anchor = ClockAnchor {
            before: prior.dispatch,
            ns: 5_333_333,
            after: prior.dispatch + ns(9),
        };
        let mut tail = Tail(Vec::with_capacity(2));
        tail.record(65, &prior, &current, Some(0), Some(&poll));
        poll.input_after_first = None;
        tail.record(68, &prior, &current, None, Some(&poll));
        let mut out = Vec::new();
        tail.write_callbacks(&mut out, "system", &anchor).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            concat!(
                "Private tail callbacks system: 2 polls\n",
                "Private tail callback system: 64 65 128 111 120 130 50 poll 100 20 200 spa 2 15 3\n",
                "Private tail callback system: 65 68 unavailable\n",
            )
        );
        poll.input_after_first = Some(ns(130));
        poll.phases.as_mut().unwrap().wall_ns[0] += 1;
        let sample = Callback::read(&prior, &current, &poll).unwrap();
        assert!(sample.spa.is_none());
        poll.input_after_first = Some(ns(181));
        assert!(Callback::read(&prior, &current, &poll).is_none());
        poll.input_after_first = Some(ns(180));
        assert_eq!(
            Callback::read(&prior, &current, &poll).unwrap().remaining,
            0
        );
        current.dequeued += ns(1);
        assert!(Callback::read(&prior, &current, &poll).is_none());
    }

    #[test]
    fn earlier_poll_keeps_the_return_route_without_spa_timing() {
        let mut work = studio_platform::linux::audio::EarlierPolls::default();
        let read = |work| {
            let poll = NativePollTiming {
                poll_request_ms: 10,
                intervening_polls: 1,
                intervening_time: None,
                intervening_work: Some(work),
                previous_publication: None,
                before_final_poll: std::time::Duration::ZERO,
                until_dequeue: std::time::Duration::ZERO,
                until_first_process: None,
                first_process_cpu: None,
                input_after_first: None,
                phases: None,
            };
            earlier(Some(&poll), |ns| if ns.is_some() { 'S' } else { 'U' })
        };
        assert_eq!(read(work), ('W', None));
        work.ready_polls = 1;
        assert_eq!(read(work), ('R', Some('U')));
        work.ready_polls = 0;
        work.interrupted = 1;
        assert_eq!(read(work), ('I', Some('U')));
        work.interrupted = 0;
        work.timeouts = 1;
        assert_eq!(read(work), ('T', Some('U')));
        work.timeouts = 0;
        work.with_callback = 1;
        assert_eq!(read(work), ('E', Some('U')));
    }

    #[test]
    fn direct_return_uses_disjoint_wall_intervals_and_the_previous_period() {
        use std::time::Duration;
        let read = |prior, setup, wait, callback, dequeue, intervening| {
            let poll = NativePollTiming {
                poll_request_ms: 10,
                intervening_polls: intervening,
                intervening_time: None,
                intervening_work: None,
                previous_publication: None,
                before_final_poll: Duration::from_nanos(prior),
                until_dequeue: Duration::from_nanos(dequeue),
                until_first_process: Some(Duration::from_nanos(callback)),
                first_process_cpu: None,
                input_after_first: None,
                phases: Some(studio_platform::linux::audio::NativePollPhases {
                    wall_ns: [setup, wait, 0],
                    cpu_ns: None,
                    wait_cpu_ns: None,
                }),
            };
            direct(Some(&poll), 128)
        };
        assert_eq!(read(0, 0, 1, 1, 2_666_666, 0), Some('S'));
        assert_eq!(read(1, 0, 1, 1, 2_666_666, 0), Some('G'));
        assert_eq!(read(0, 0, 1, 1, 2_666_668, 0), Some('A'));
        assert_eq!(read(2_666_667, 0, 1, 1, 1, 0), Some('B'));
        assert_eq!(read(0, 2_666_667, 0, 2_666_667, 2_666_667, 0), Some('F'));
        assert_eq!(read(2_666_667, 0, 0, 0, 2_666_667, 0), Some('M'));
        assert_eq!(read(0, 0, 2_666_667, 2_666_667, 2_666_667, 0), None);
        assert_eq!(read(0, 0, 0, 0, 0, 1), None);
        assert_eq!(read(0, 0, 1, 0, 1, 0), None);
        let split = |parts| publication(10, parts, |n| n >= 5);
        assert_eq!(split([5, 2, 3]), 'T');
        assert_eq!(split([2, 5, 3]), 'N');
        assert_eq!(split([3, 0, 7]), 'R');
        assert_eq!(split([4, 2, 4]), 'P');
        assert_eq!(split([5, 5, 0]), 'M');
        assert_eq!(split([9, 0, 0]), 'B');
    }

    #[test]
    fn tail_bounds_storage_and_compares_wait_to_the_prior_period() {
        let mut stats = Stats::default();
        stats.enable_tone_tail();
        let tail = stats.tone_tail.as_mut().unwrap();
        let prior = Stats::test_boundary(clock(0), 0, 128);
        let after = Stats::test_boundary(clock(1), 256, 512);
        for i in 0..=LIMIT {
            let ns = 2_666_667 - i as u32;
            let duration = std::time::Duration::from_nanos(ns.into());
            let poll = NativePollTiming {
                poll_request_ms: 10,
                intervening_polls: i as u64,
                intervening_time: None,
                intervening_work: None,
                previous_publication: None,
                before_final_poll: std::time::Duration::ZERO,
                until_dequeue: duration,
                until_first_process: Some(duration),
                first_process_cpu: None,
                input_after_first: None,
                phases: Some(studio_platform::linux::audio::NativePollPhases {
                    wall_ns: [0, ns, 0],
                    cpu_ns: None,
                    wait_cpu_ns: None,
                }),
            };
            tail.record(
                65 + i as u64,
                &prior,
                &after,
                Some(2_666_666 + i as u64),
                Some(&poll),
            );
        }
        assert_eq!(tail.0.len(), LIMIT);
        assert_eq!(tail.0[0].wait, 'S');
        assert_eq!(tail.0[1].wait, 'L');
        assert_eq!(tail.0[0].event, 'L');
        assert_eq!(tail.0[1].event, 'S');
        assert_eq!(tail.0[0].peer, 'N');
        assert_eq!(tail.0[1].peer, 'W');
        assert_eq!(tail.0[2].peer, 'M');
        let mut out = Vec::new();
        tail.write(
            &mut out,
            "microphone",
            0,
            (MAX_GAPS + LIMIT + 1) as u64,
            &[],
        )
        .unwrap();
        assert!(out.starts_with(b"Private gap tail microphone: 4096 intervals, 1 omitted\nPrivate edge microphone: 64 65 128 128 0 256 S L N\n"));
    }
}
