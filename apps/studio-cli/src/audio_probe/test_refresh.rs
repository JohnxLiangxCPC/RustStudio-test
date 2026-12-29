//! Fixture counters for one selective queue check per overdue read.
use std::ops::Range;
use studio_platform::linux::audio::{Endpoint, RefreshSkip};

const OUTCOMES: [&str; 9] = [
    "exchanged",
    "busy",
    "no_needed_packets",
    "system_marked",
    "microphone_marked",
    "system_timestamp",
    "microphone_timestamp",
    "system_limit",
    "microphone_limit",
];

fn outcome_index(skip: Option<RefreshSkip>) -> usize {
    use Endpoint::{Microphone, System};
    use RefreshSkip::*;
    match skip {
        None => 0,
        Some(Busy) => 1,
        Some(NoNeededPackets) => 2,
        Some(Marked(System)) => 3,
        Some(Marked(Microphone)) => 4,
        Some(Timestamp(System)) => 5,
        Some(Timestamp(Microphone)) => 6,
        Some(Limit(System)) => 7,
        Some(Limit(Microphone)) => 8,
    }
}

#[derive(Default)]
struct Attempts {
    count: u64,
    pending: u64,
}

#[derive(Clone, Copy)]
pub(super) struct Restart {
    pub first: u64,
    pub marked: bool,
}

#[derive(Default)]
struct RestartStats {
    count: u64,
    pending: u64,
    covered: u64,
}

#[derive(Default)]
struct RefreshStats {
    outcomes: [Attempts; OUTCOMES.len()],
    extended: u64,
    covered: u64,
    sized_empty: RestartStats,
    forward: RestartStats,
    deferred: Attempts,
}

#[derive(Default)]
pub(super) struct Trace {
    refresh: RefreshStats,
}

impl Trace {
    pub(super) fn deferred(&mut self, read: &Range<u64>, before: u64) {
        self.refreshed(read, before, before, None, None);
        let pending = read.end.saturating_sub(before.max(read.start));
        if pending != 0 {
            self.refresh.deferred.count += 1;
            self.refresh.deferred.pending += pending;
        }
    }

    // A fresh sequence after a forward gap begins at its first valid
    // packet. Never credit the preceding gap, a late prefix or lookahead.
    pub(super) fn refreshed(
        &mut self,
        read: &Range<u64>,
        before: u64,
        after: u64,
        skip: Option<RefreshSkip>,
        restart: Option<Restart>,
    ) {
        let start = read.start.max(before);
        if start < read.end {
            let outcome = outcome_index(skip);
            let attempts = &mut self.refresh.outcomes[outcome];
            attempts.count += 1;
            attempts.pending += read.end - start;
            self.refresh.extended += u64::from(after > before);
            let first = restart.map_or(start, |r| start.max(r.first));
            let covered = read.end.min(after).saturating_sub(first);
            self.refresh.covered += covered;
            if let Some(restart) = restart {
                let row = if restart.marked {
                    &mut self.refresh.sized_empty
                } else {
                    &mut self.refresh.forward
                };
                row.count += 1;
                row.pending += read.end - start;
                row.covered += covered;
            }
        }
    }

    pub(super) fn print(&self, name: &str) {
        let stats = &self.refresh;
        let attempts = stats.outcomes.iter().map(|a| a.count).sum::<u64>();
        if attempts != 0 {
            let pending = stats.outcomes.iter().map(|a| a.pending).sum::<u64>();
            println!(
                "{name} pre-mix refresh: {} attempts, {} extensions, {} of {} pending frames covered",
                attempts, stats.extended, stats.covered, pending
            );
            for (kind, row) in [
                ("sized EMPTY", &stats.sized_empty),
                ("forward", &stats.forward),
            ] {
                if row.count > 0 {
                    println!(
                        "{name} {kind} restart: {} extensions, {} of {} pending frames covered",
                        row.count, row.covered, row.pending
                    );
                }
            }
            if stats.deferred.count != 0 {
                println!(
                    "{name} deferred restart: {} attempts, {} pending frames",
                    stats.deferred.count, stats.deferred.pending
                );
            }
            for (outcome, row) in OUTCOMES.iter().zip(&stats.outcomes) {
                if row.count != 0 {
                    println!(
                        "{name} refresh outcome: {outcome} {} attempts, {} pending frames",
                        row.count, row.pending
                    );
                }
            }
        }
    }
}
