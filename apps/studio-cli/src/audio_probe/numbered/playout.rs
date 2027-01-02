//! Device-free replay of four labelled deliveries in a 100 ms window.
//! Only their labels and the repeated start are observations. Surrounding
//! PCM, microphone, deadlines and the swapped order are controls.
use super::super::{EndpointStats, Levels, late_summary};
use super::sample;
use crate::playout::Audio;
use studio_core::audio::{ClockedInput, FRAMES, RejectionStats};
use studio_media::Stereo;
use studio_platform::linux::audio::GraphTime;

const WINDOW: usize = 10 * FRAMES;
const SIZE: usize = 128;
const GAP: usize = 2_096_812 % WINDOW;
const RETURN: usize = GAP + SIZE;
const FOLLOW: usize = RETURN + SIZE;
const FIRST: u32 = 2_134_784 - (GAP - SIZE) as u32;
const MIC: Stereo = [0.03125, -0.03125];

fn pcm(i: usize) -> Stereo {
    [sample(FIRST + i as u32); 2]
}

#[derive(Default)]
struct Mixer {
    levels: Levels,
    buffers: [ClockedInput; 2],
    stats: EndpointStats,
}

impl Mixer {
    fn push(&mut self, at: usize, source: usize, len: usize) {
        let packet: Vec<_> = (source..source + len).map(pcm).collect();
        let clock = GraphTime {
            cycle: at as u64,
            ticks: at as u64,
            rate: (1, 48_000),
        };
        self.stats
            .dispatch
            .graph
            .observe(clock, at as u64, len as u64);
        self.stats
            .observe(&mut self.buffers[0], at as u64, &packet, false);
    }

    fn new() -> Self {
        let mut m = Self::default();
        m.stats.dispatch.graph.enable_trace();
        m.stats.dispatch.repeat_windows.enable_trace();
        m.stats.dispatch.rejected = Some(RejectionStats::default());
        m.buffers[1].push(0, &[MIC; WINDOW], false).unwrap();
        m.push(0, 0, GAP - SIZE);
        m.push(GAP - SIZE, GAP - SIZE, SIZE);
        m
    }

    fn report_pair(&self) {
        let stamps = &self.stats.stamps;
        let mut summary = Vec::new();
        self.stats.write_dequeue(&mut summary, "system").unwrap();
        self.stats
            .dispatch
            .graph
            .write_report(&mut summary, "system", stamps.gaps, 0)
            .unwrap();
        println!(
            "system: replay, rejected {}, latest rate unavailable",
            self.stats.rejected
        );
        println!(
            "system input: {} packets, forward gaps {}, widest {} frames",
            stamps.packets, stamps.gaps, stamps.widest
        );
        let gaps = self.buffers[0].gaps();
        println!(
            "system missing frames: expired {}, holes {}, underrun {}",
            gaps.expired, gaps.holes, gaps.underrun
        );
        println!("{}", late_summary("system", self.buffers[0].late_frames()));
        for line in std::str::from_utf8(&summary).unwrap().lines() {
            if line.starts_with("system rejected repeat")
                || line.starts_with("system repeat snapshot")
                || line.starts_with("system clock rejection")
                || line.starts_with("system gap ")
            {
                println!("{line}");
            }
        }
    }

    fn finish(&mut self) {
        self.push(FOLLOW, FOLLOW, SIZE);
        self.push(FOLLOW + SIZE, FOLLOW + SIZE, WINDOW - FOLLOW - SIZE);
    }

    fn render(&mut self, audio: &mut Audio, out: &mut [Stereo], step: usize) {
        for block in out.chunks_exact_mut(step) {
            audio
                .fill(block, |first| self.levels.sum(&mut self.buffers, first))
                .unwrap();
            assert!(studio_core::audio::limit_interval(block).is_none());
        }
        assert!(out.len().is_multiple_of(step));
    }

    fn check(&self, out: &[Stereo], expected: impl Fn(usize) -> Option<usize>) {
        let mut missing = 0;
        for (i, frame) in out.iter().enumerate() {
            let system = expected(i).map(pcm).unwrap_or_else(|| {
                missing += 1;
                [0.0; 2]
            });
            assert_eq!(
                *frame,
                [system[0] + MIC[0], system[1] + MIC[1]],
                "mix frame {i}"
            );
        }
        assert_eq!(self.levels.control.missing_audio_frames(), [missing, 0]);
        assert_eq!(self.levels.control.both_missing_frames(), 0);
    }
}

#[test]
fn mixer_deadline_includes_the_tail_carried_into_the_next_picture() {
    // Hold the repeat until immediately before or after the read which
    // covers both the hole and the return. The first 52 follower frames
    // are also committed when the full block is pulled before delivery.
    for (step, written, cursor) in [
        (1600, 3200, 3360),
        (800, 3200, 3360),
        (800, 4000, 4320),
        (1600, 4800, 4800),
    ] {
        for (returned, repeated) in [(GAP, RETURN), (RETURN, GAP)] {
            let mut mixer = Mixer::new();
            let mut audio = Audio::new(0);
            let mut output = vec![[0.0; 2]; WINDOW];
            mixer.push(RETURN, returned, SIZE);
            mixer.render(&mut audio, &mut output[..written], step);
            assert_eq!(audio.next_reads(step).start, cursor as u64);
            let coverage = mixer.buffers[0].peek_coverage(GAP as u64);
            assert_eq!(coverage.retention_bounds(), (cursor as u64, FOLLOW as u64));
            mixer.push(RETURN, repeated, SIZE);
            let consumed = cursor > GAP;
            let stats = &mixer.stats.dispatch;
            assert_eq!(stats.rejected_repeat_after_gap, 1);
            assert_eq!(stats.repeat_windows.intact, u64::from(!consumed));
            assert_eq!(stats.repeat_windows.open, if consumed { 0 } else { 128 });
            assert_eq!(stats.repeat_windows.occupied, 0);
            assert_eq!(
                stats.repeat_windows.unavailable,
                if consumed { 128 } else { 0 }
            );
            assert_eq!(
                stats.repeat_positions,
                Some(if consumed { [0, 0, 128] } else { [0, 128, 0] })
            );
            // The device-free benchmark consumes the same summary lines as
            // a live recorder. Emit no PCM or absolute timestamps.
            println!("\nrepeat fixture {step} {written} {returned}");
            mixer.report_pair();
            assert_eq!(mixer.buffers[0].corrected_end(), Some(FOLLOW as u64));
            mixer.finish();
            mixer.render(&mut audio, &mut output[written..], step);
            assert_eq!(mixer.stats.rejected, 1);
            assert_eq!(mixer.buffers[0].gaps().holes, 128);
            assert_eq!(
                mixer.buffers[0].gaps().underrun,
                cursor.saturating_sub(FOLLOW) as u64
            );
            let recovery = mixer.levels.shared.longest_confirmed_wait_detail();
            if cursor == WINDOW {
                assert!(recovery.is_none());
            } else {
                let wait = recovery.unwrap();
                let stable = cursor.max(RETURN) as u64;
                assert_eq!(wait.span, GAP as u64..stable);
                assert_eq!(wait.input_returns, [Some(stable), None]);
                assert_eq!(wait.brief_frames, if consumed { SIZE as u64 } else { 0 });
                println!("{}", crate::control::mix_returns::location(wait));
            }
            mixer.check(&output, |i| match i {
                GAP..RETURN => None,
                RETURN..FOLLOW => Some(returned + (i - RETURN)),
                FOLLOW.. if i < cursor => None,
                _ => Some(i),
            });
        }
    }
}

#[test]
fn no_fixed_assignment_of_two_unread_packets_fits_both_source_orders() {
    for (a, b) in [(GAP, RETURN), (RETURN, GAP)] {
        for swap in [false, true] {
            let (left, right) = if swap { (b, a) } else { (a, b) };
            let mut mixer = Mixer::new();
            // Counterfactual only. Both labels known before admitting the
            // pair. No production packet is moved or admitted twice.
            mixer.push(GAP, left, SIZE);
            mixer.push(RETURN, right, SIZE);
            mixer.finish();
            let mut output = vec![[0.0; 2]; WINDOW];
            mixer.render(&mut Audio::new(0), &mut output, 1600);
            mixer.check(&output, |i| {
                Some(match i {
                    GAP..RETURN => left + (i - GAP),
                    RETURN..FOLLOW => right + (i - RETURN),
                    _ => i,
                })
            });
            let wrong = output
                .iter()
                .enumerate()
                .filter(|(i, frame)| frame[0] != pcm(*i)[0] + MIC[0])
                .count();
            assert_eq!(wrong, if left == GAP { 0 } else { 2 * SIZE });
            assert_eq!(mixer.stats.rejected, 0);
        }
    }
}
