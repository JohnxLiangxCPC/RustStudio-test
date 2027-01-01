//! Compare the first 10 ms of stable input with a continuous decode of
//! exactly the same AAC packets. All positions exclude the initial delay.
use super::*;

const BLOCK: usize = studio_core::audio::FRAMES;

#[derive(Default, Debug, PartialEq)]
struct Recovery {
    episodes: usize,
    complete: usize,
    total_wait: usize,
    brief: usize,
    recovered_loss: usize,
    unresolved_loss: usize,
    longest: usize,
    longest_start: usize,
    longest_loss: usize,
    near_cut: usize,
    // Mix, continuous AAC and independent MP4, each left then right.
    away: [f64; 6],
    near: [f64; 6],
    seam: [f64; 6],
}

fn measure(missing: &[u8], pcm: [&[Stereo]; 3], seam: Option<usize>) -> Recovery {
    let mut result = Recovery::default();
    let energy = |sums: &mut [f64; 6], first: usize| {
        for (samples, pair) in pcm.iter().zip(sums.chunks_exact_mut(2)) {
            for frame in &samples[first..first + BLOCK] {
                for side in 0..2 {
                    assert!(frame[side].is_finite());
                    pair[side] += f64::from(frame[side]).powi(2);
                }
            }
        }
    };
    if let Some(at) = seam {
        energy(&mut result.seam, at);
    }
    let mut start = None;
    let mut good = 0;
    let mut lost = 0;
    for (i, &mask) in missing.iter().enumerate() {
        if mask != 0 {
            lost += 1;
            if start.is_none() {
                start = Some(i);
                result.episodes += 1;
            }
            good = 0;
        } else if let Some(begin) = start {
            good += 1;
            if good == BLOCK {
                let first = i + 1 - BLOCK;
                let wait = first - begin;
                result.complete += 1;
                result.total_wait += wait;
                result.brief += wait - lost;
                result.recovered_loss += lost;
                if wait > result.longest {
                    result.longest = wait;
                    result.longest_start = begin;
                    result.longest_loss = lost;
                }
                lost = 0;
                if seam.is_some_and(|cut| first < cut + AAC_FRAMES && i >= cut) {
                    result.near_cut += 1;
                    energy(&mut result.near, first);
                } else {
                    energy(&mut result.away, first);
                }
                start = None;
            }
        }
    }
    result.unresolved_loss = lost;
    result
}

impl Capture {
    // After the input worker exits, compare the human-readable summary to
    // an independent scan of every mix position, including unpublished PCM.
    pub(in super::super) fn check_full_mix_returns(&self, control: &crate::Control) {
        assert!(control.input_diagnostics().is_some());
        let observed = control.mix_interruption_report();
        let expected = measure(&self.missing, [&self.mixed; 3], None);
        if expected.episodes == 0 {
            assert!(observed.is_none());
            return;
        }
        let mut line = format!(
            "Full mix interruptions (may include unsaved audio)  ·  {} started, {} recovered for at least 10 ms, {} unconfirmed",
            expected.episodes,
            expected.complete,
            expected.episodes - expected.complete
        );
        if expected.episodes > expected.complete {
            line.push_str(&format!(
                "  ·  Missing frames at 48 kHz: {} in recovered interruptions, {} in unconfirmed interruptions",
                expected.recovered_loss, expected.unresolved_loss
            ));
        }
        if expected.complete > 0 {
            line.push_str(&format!(
                "  ·  Wait to first stable input at 48 kHz: {} frames total, {} longest",
                expected.total_wait, expected.longest
            ));
        }
        if expected.brief > 0 {
            line.push_str(&format!(
                "  ·  {} frames of shorter returns included",
                expected.brief
            ));
        }
        if expected.complete > 0 {
            line.push_str(&format!(
                "\nLongest recovered wait in full mix at 48 kHz: start frame {}, stable from frame {}, {} missing, {} briefly complete",
                expected.longest_start,
                expected.longest_start + expected.longest,
                expected.longest_loss,
                expected.longest - expected.longest_loss
            ));
            let wait = &self.missing[expected.longest_start..][..expected.longest];
            let [system, mic, both] = [1, 2, 3].map(|mask| wait.iter().filter(|&&v| v == mask).count());
            line.push_str(&format!(
                "\nRecovered wait loss at 48 kHz: {system} system only, {mic} microphone only, {both} both missing"
            ));
            let [system, mic] = [1, 2].map(|mask| {
                wait.iter()
                    .rposition(|&v| v & mask != 0)
                    .map_or_else(
                        || "uninterrupted".to_owned(),
                        |last| (expected.longest_start + last + 1).to_string(),
                    )
            });
            line.push_str(&format!(
                "\nContinuous coverage after last miss in this wait (48 kHz mix frame): system {system}, microphone {mic}"
            ));
        }
        let observed = observed.unwrap();
        if expected.complete > 0 {
            // This fixture retains the mix only. Check the four pre-gain
            // counts for shape and bounds. Lite compares against raw PCM.
            let next = observed
                .strip_prefix(&line)
                .unwrap()
                .strip_prefix('\n')
                .unwrap();
            let counts: Vec<usize> = next
                .lines()
                .next()
                .unwrap()
                .split_whitespace()
                .filter_map(|s| s.trim_end_matches(',').parse().ok())
                .collect();
            let [BLOCK, sl, sr, ml, mr] = counts[..] else {
                panic!("missing stable channel counts");
            };
            assert!([sl, sr, ml, mr].iter().all(|&n| n <= BLOCK));
            line.push_str(&format!(
                "\nStable return leading zeros before gain (first 480 frames): system left {sl}, right {sr}, microphone left {ml}, right {mr}"
            ));
        }
        if expected.complete > 0
            && let Some(saved) = control.published_mix_range()
            && !saved.is_empty()
        {
            let first = (expected.longest_start + expected.longest) as u64;
            let inside = (first..first + BLOCK as u64).filter(|p| saved.contains(p)).count();
            line.push_str(&format!(
                "\nStable 10 ms after longest recovered wait (stereo frames): {inside} in published MP4s, {} outside",
                BLOCK - inside
            ));
            if inside > 0 {
                // This fixture finalizes one or two one-second files.
                let edited = control.linux_aac_edits();
                let cut = if edited { CUT } else { CUT.next_multiple_of(AAC_FRAMES) };
                let start = first.saturating_sub(saved.start) as usize + AAC_DELAY;
                let end = start + inside;
                let (a, from) = if start < cut { (1, start) } else { (2, start - cut) };
                let (b, to) = if end <= cut { (1, end) } else { (2, end - cut) };
                line.push_str(&format!(
                    "\nSaved return at 48 kHz: {a:05}.mp4 frame {from} to {b:05}.mp4 frame {to} (end excluded)"
                ));
                let overlap = (start..end).filter(|p| (cut..cut + AAC_FRAMES).contains(p)).count();
                if !edited && overlap > 0 {
                    line.push_str(&format!(
                        "\nStandalone AAC playback  ·  The first packet of 00002.mp4 covers {overlap}/480 stable return frames. Compare continuous playback with opening this file alone. The start may sound quieter."
                    ));
                }
            }
        }
        assert_eq!(observed, line);
    }

    pub(in super::super) fn recovery(
        &self,
        decoded: &[Stereo],
        packets: &[u8],
        video: usize,
        edited: bool,
    ) -> io::Result<String> {
        let saved = video - AAC_DELAY;
        let offsets = packet_offsets(packets);
        let cut = CUT.div_ceil(AAC_FRAMES);
        let history = if edited && video > CUT { 3 } else { 0 };
        assert_eq!(offsets.len(), video.div_ceil(AAC_FRAMES) + history);
        let path = tempfile::NamedTempFile::new()?;
        if history != 0 {
            // The second file reuses a suffix of the first for AAC preroll.
            // Verify bytes before removing only the duplicate packets.
            let split = offsets[cut];
            let resume = offsets[cut + history];
            assert_eq!(
                packets[offsets[cut - history]..split],
                packets[split..resume]
            );
            fs::write(
                path.path(),
                [&packets[..split], &packets[resume..]].concat(),
            )?;
        } else {
            fs::write(path.path(), packets)?;
        }
        let joined = crate::aac::decode_fixture(path.path(), saved)?;
        let at = if edited { CUT } else { cut * AAC_FRAMES };
        let result = measure(
            &self.missing[..saved],
            [
                &self.mixed[..saved],
                &joined[AAC_DELAY..video],
                &decoded[AAC_DELAY..video],
            ],
            (video > CUT).then_some(at - AAC_DELAY),
        );
        let values = [result.away, result.near, result.seam]
            .into_iter()
            .flatten()
            .map(|v| ((v * 1_000_000_000.).round() as u64).to_string())
            .collect::<Vec<_>>()
            .join("/");
        Ok(format!(
            "recovery={}/{}/{}/{}/{} playback={values}",
            result.episodes, result.complete, result.total_wait, result.longest, result.near_cut
        ))
    }
}

#[test]
fn merge_short_returns_and_keep_the_unconfirmed_tail_open() {
    let mut mask = vec![0; 1442];
    mask[0] = 1;
    mask[480] = 2; // only 479 complete frames after the first miss
    mask[961] = 3;
    let samples = vec![[0.5, -0.25]; mask.len()];
    let result = measure(&mask[..1441], [&samples; 3], None);
    assert_eq!((result.episodes, result.complete), (2, 1));
    assert_eq!((result.total_wait, result.longest), (481, 481));
    assert_eq!(result.brief, 479);
    assert_eq!((result.recovered_loss, result.unresolved_loss), (2, 1));
    assert_eq!(result.away, [120., 30., 120., 30., 120., 30.]);
    let full = measure(&mask, [&samples; 3], None);
    assert_eq!((full.episodes, full.complete, full.total_wait), (2, 2, 482));
    assert_eq!((full.recovered_loss, full.unresolved_loss), (3, 0));
    assert_eq!(
        measure(&mask[1..480], [&samples; 3], None),
        Recovery::default()
    );
}

#[test]
fn distinguish_the_restart_window_from_adjacent_blocks() {
    let cut = 1200;
    let mut samples = vec![[0.; 2]; 3000];
    samples[cut..cut + BLOCK].fill([1., 0.5]);
    let quiet = vec![[0.; 2]; samples.len()];
    for (first, overlaps) in [
        (cut - BLOCK, 0),
        (cut - BLOCK + 1, 1),
        (cut, 1),
        (cut + AAC_FRAMES - 1, 1),
        (cut + AAC_FRAMES, 0),
    ] {
        let mut mask = vec![0; samples.len()];
        mask[first - 1] = 3;
        let result = measure(&mask, [&samples, &samples, &quiet], Some(cut));
        assert_eq!(result.near_cut, overlaps);
        assert_eq!(result.seam, [480., 120., 480., 120., 0., 0.]);
        if first == cut {
            assert_eq!(result.near, result.seam);
        }
    }
}
