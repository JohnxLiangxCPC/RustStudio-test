//! Private tone fixture only. Keep enough metadata to align later gaps with
//! the profiler without extending the full scheduler and delivery history.
use super::{Boundary, MAX_GAPS, NativePollTiming, Stats, recording_wait};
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
        });
    }

    pub(super) fn write(
        &self,
        out: &mut impl Write,
        name: &str,
        origin: u64,
        gaps: u64,
    ) -> io::Result<()> {
        let remaining = gaps.saturating_sub(MAX_GAPS as u64 + self.0.len() as u64);
        writeln!(
            out,
            "Private gap tail {name}: {} intervals, {remaining} omitted",
            self.0.len()
        )?;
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
        assert!(report.contains("Private edge system: 64 65 -128 128 16384 16640 U U U\n"));
        assert!(report.contains("Private edge system: 65 66 128 128 16640 16896 U U U\n"));
        stats.enable_trace();
        assert!(stats.tone_tail.is_none());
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
        tail.write(&mut out, "microphone", 0, (MAX_GAPS + LIMIT + 1) as u64)
            .unwrap();
        assert!(out.starts_with(b"Private gap tail microphone: 4096 intervals, 1 omitted\nPrivate edge microphone: 64 65 128 128 0 256 S L N\n"));
    }
}
