//! After a rejected calibration, compare detector boundaries with the
//! complete raw trace. Temporal overlap does not establish causation.
use super::{AudioReport, pulses::Comparison};
use std::io::{self, Write};

pub(super) struct Gap {
    pub start: i128,
    pub frames: u64,
    pub wait_ns: Option<u64>,
}

fn boundary(
    out: &mut impl Write,
    name: &str,
    event: &str,
    missing: u64,
    gaps: impl Iterator<Item = Gap>,
) -> io::Result<()> {
    let position = i128::from(missing);
    let mut matches = gaps
        .enumerate()
        .filter(|(_, gap)| gap.start <= position && position < gap.start + i128::from(gap.frames));
    let Some((index, gap)) = matches.next() else {
        return Ok(());
    };
    if matches.next().is_some() {
        return Ok(());
    }
    write!(
        out,
        "{name} pulse {event} at missing frame {missing} overlaps timestamp gap {index} ({} frames). Capture worker runnable wait",
        gap.frames
    )?;
    match gap.wait_ns {
        Some(wait) => writeln!(out, " {wait} ns."),
        None => writeln!(out, " unavailable."),
    }
}

pub(super) fn write(
    out: &mut impl Write,
    report: &AudioReport,
    pulses: &Comparison,
) -> io::Result<()> {
    let Some(origin) = report.levels.origin else {
        return Ok(());
    };
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let input = &report.stats[i];
        for (event, missing) in ["reset", "short guard"]
            .into_iter()
            .zip(pulses.interruptions(i))
        {
            if let Some(frame) = missing
                && let Some(gaps) = input.dispatch.graph.pulse_gaps(origin, input.stamps.gaps)
            {
                boundary(out, name, event, frame, gaps)?;
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gap(start: i128, wait_ns: Option<u64>) -> Gap {
        Gap {
            start,
            frames: 10,
            wait_ns,
        }
    }

    #[test]
    fn preserves_indices_and_distinguishes_zero_from_unavailable() {
        let mut out = Vec::new();
        for frame in [0, 5] {
            boundary(
                &mut out,
                "System audio",
                "reset",
                frame,
                [gap(-5, None), gap(5, Some(0))].into_iter(),
            )
            .unwrap();
        }
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "System audio pulse reset at missing frame 0 overlaps timestamp gap 0 (10 frames). Capture worker runnable wait unavailable.\nSystem audio pulse reset at missing frame 5 overlaps timestamp gap 1 (10 frames). Capture worker runnable wait 0 ns.\n"
        );
    }

    #[test]
    fn repeated_positions_and_exclusive_end_have_no_hint() {
        let mut out = Vec::new();
        for frame in [9, 17, 25] {
            boundary(
                &mut out,
                "Microphone",
                "short guard",
                frame,
                [gap(10, Some(1)), gap(15, Some(2))].into_iter(),
            )
            .unwrap();
        }
        assert!(out.is_empty());
        assert!(
            boundary(
                &mut &mut [0_u8; 1][..],
                "Microphone",
                "short guard",
                10,
                [gap(10, Some(1))].into_iter()
            )
            .is_err()
        );
    }
}
