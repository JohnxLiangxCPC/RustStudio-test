//! Follow-up checks for completed standalone PipeWire probes only.
use super::EndpointStats;
use std::io::{self, Write};
use studio_core::audio::GapStats;
use studio_platform::linux::audio::AudioLatency;

pub(super) fn write(
    out: &mut impl Write,
    request: AudioLatency,
    stats: &[EndpointStats; 2],
    gaps: &[GapStats; 2],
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
    for ((name, gap), input) in ["System audio", "Microphone"]
        .into_iter()
        .zip(gaps)
        .zip(stats)
    {
        if gap.expired > 0 {
            writeln!(
                out,
                "{name}: {} frames were older than the retained audio. Check for stalls before mixing.",
                gap.expired
            )?;
        }
        if gap.underrun > 0 {
            writeln!(
                out,
                "{name}: {} frames were beyond the available audio at read time. Check late arrivals and CPU load.",
                gap.underrun
            )?;
        }
        if gap.holes == 0 {
            continue;
        }
        writeln!(
            out,
            "{name}: {} frames were missing inside the buffered interval. Check the input connection and capture timing.",
            gap.holes
        )?;
        if !suggested
            && let Some(larger) = next
            && input.stamps.gaps > 0
            && input.stamps.packets >= 2
            && input.shortest > 0
            && input.shortest <= input.longest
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
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use AudioLatency::{Frames960, Frames1024, Frames2048};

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
        write(&mut out, request, stats, &gaps).unwrap();
        String::from_utf8(out).unwrap()
    }

    const HOLE: u64 = 512;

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
                assert_eq!(text.lines().count(), 2);
                assert!(!text.contains("Try"));
                assert_eq!(text.contains("older than"), other.expired == 30);
                assert_eq!(text.contains("at read time"), other.underrun == 60);
            }
        }
    }
}
