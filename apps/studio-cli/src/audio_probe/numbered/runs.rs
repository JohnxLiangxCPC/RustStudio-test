//! Compress successive verified 128-frame labels without assuming clock continuity.
use std::io::{self, Write};

// Only private numbered playback uses this preallocated table. At a
// 128-frame quantum a busy minute can fragment into more than 512 runs.
// Match the extended gap budget without growing storage on the audio thread.
const LIMIT: usize = 4096;
const PACKET: u64 = 128;

struct Run {
    packet: u64,
    first: u32,
    count: u64,
}

pub(super) struct Runs {
    rows: Vec<Run>,
    omitted: u64,
}

impl Runs {
    pub(super) fn new() -> Self {
        Self {
            rows: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    pub(super) fn observe(&mut self, packet: u64, label: Option<u32>, size: usize) {
        let Some(first) = label else { return };
        if size as u64 != PACKET {
            self.omitted += 1;
            return;
        }
        if let Some(last) = self.rows.last_mut()
            && last.packet + last.count == packet
            && u64::from(last.first) + last.count * PACKET == u64::from(first)
        {
            last.count += 1;
        } else if self.rows.len() < LIMIT {
            self.rows.push(Run {
                packet,
                first,
                count: 1,
            });
        } else {
            self.omitted += 1;
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system label runs: {} retained, {} packets omitted",
            self.rows.len(),
            self.omitted
        )?;
        for row in &self.rows {
            writeln!(
                out,
                "system label run: {} {} {}",
                row.packet, row.first, row.count
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn breaks_at_unknown_packets_repeats_and_nonstandard_sizes() {
        let mut runs = Runs::new();
        for (i, first) in [Some(0), Some(128), None, Some(256), Some(256)]
            .into_iter()
            .enumerate()
        {
            runs.observe(i as u64, first, 128);
        }
        runs.observe(5, Some(384), 256);
        runs.observe(6, Some(384), 128);
        let mut out = Vec::new();
        runs.write(&mut out).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "system label runs: 4 retained, 1 packets omitted\nsystem label run: 0 0 2\nsystem label run: 3 256 1\nsystem label run: 4 256 1\nsystem label run: 6 384 1\n"
        );
    }

    #[test]
    fn full_storage_still_extends_a_verified_run_and_counts_dropped_packets() {
        let mut runs = Runs::new();
        let storage = runs.rows.as_ptr();
        for i in 0..LIMIT as u64 {
            runs.observe(i, Some(0), 128);
        }
        runs.observe(LIMIT as u64, Some(128), 128);
        runs.observe(LIMIT as u64 + 1, Some(128), 128);
        runs.observe(LIMIT as u64 + 2, Some(256), 128);
        assert_eq!(runs.rows.as_ptr(), storage);
        assert_eq!(runs.rows.len(), 4096);
        assert_eq!(runs.rows[512].packet, 512);
        assert_eq!(runs.rows[LIMIT - 1].count, 2);
        assert_eq!(runs.omitted, 2);
    }
}
