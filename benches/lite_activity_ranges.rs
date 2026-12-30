use std::fmt::Write;

mod studio_recorder {
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum SignalSide {
        Left,
        Right,
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub struct OneSidedRun {
        pub signal: SignalSide,
        pub start: u64,
        pub end: u64,
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub struct SilentRun {
        pub start: u64,
        pub end: u64,
    }

    #[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
    pub struct InputActivity {
        pub signal_blocks: u64,
        pub left_only_blocks: u64,
        pub right_only_blocks: u64,
        pub longest_one_sided: Option<OneSidedRun>,
        pub stereo_return: Option<u64>,
        pub silent_blocks: u64,
        pub longest_silence: Option<SilentRun>,
        pub muted_blocks: u64,
    }

    #[derive(Clone, Copy, Default)]
    pub struct InputDiagnostics {
        pub activity: InputActivity,
    }
}

fn audio_time(first: u64) -> String {
    let ms = first / 48;
    format!(
        "{:02}:{:02}:{:02}.{:03}",
        ms / 3_600_000,
        ms / 60_000 % 60,
        ms / 1000 % 60,
        ms % 1000
    )
}

fn append_run_overlap(
    report: &mut String,
    label: &str,
    name: &str,
    run: std::ops::Range<u64>,
    saved: &std::ops::Range<u64>,
) {
    let start = run.start.max(saved.start);
    let end = run.end.min(saved.end);
    let within = end.saturating_sub(start);
    write!(
        report,
        "\n{label}  ·  {name}  ·  {within} stereo frames within, {} outside",
        run.end - run.start - within,
    )
    .unwrap();
    if within > 0 {
        write!(report, " (mix frame range {start}..{end})").unwrap();
    }
}

fn append_activity(
    report: &mut String,
    inputs: &[studio_recorder::InputDiagnostics; 2],
    published: Option<&std::ops::Range<u64>>,
) {
    report.push_str(
        "\n\nComplete 10 ms input blocks after volume, before mixing\nBlocks with missing samples are excluded. Counts may include audio beyond the saved files.",
    );
    for (name, input) in ["System audio", "Microphone"].into_iter().zip(inputs) {
        let activity = input.activity;
        write!(
            report,
            "\nInput activity  ·  {name}  ·  {} with signal, {} silent, {} muted or at zero volume",
            activity.signal_blocks, activity.silent_blocks, activity.muted_blocks
        )
        .unwrap();
        write!(
            report,
            "\nOf the blocks with signal  ·  {name}  ·  {} left only, {} right only",
            activity.left_only_blocks, activity.right_only_blocks
        )
        .unwrap();
        if let Some(run) = activity.longest_silence {
            write!(
                report,
                "\nLongest enabled silence  ·  {name}  ·  {} ms from {} (mix frame range {}..{})",
                (run.end - run.start) / 48,
                audio_time(run.start),
                run.start,
                run.end,
            )
            .unwrap();
            if let Some(saved) = published {
                append_run_overlap(
                    report,
                    "Longest silence in published video",
                    name,
                    run.start..run.end,
                    saved,
                );
            }
        }
        if let Some(run) = activity.longest_one_sided {
            let side = match run.signal {
                studio_recorder::SignalSide::Left => "left",
                studio_recorder::SignalSide::Right => "right",
            };
            write!(
                report,
                "\nLongest one-sided input  ·  {name}  ·  {side} only for {} ms from {} (mix frame range {}..{})",
                (run.end - run.start) / 48,
                audio_time(run.start),
                run.start,
                run.end,
            )
            .unwrap();
            if let Some(saved) = published {
                append_run_overlap(
                    report,
                    "Published part of longest one-sided run",
                    name,
                    run.start..run.end,
                    saved,
                );
            }
            append_stereo_return(
                report,
                name,
                activity.stereo_return.filter(|&start| start >= run.end),
                published,
            );
        }
    }
}

fn append_stereo_return(
    report: &mut String,
    name: &str,
    start: Option<u64>,
    published: Option<&std::ops::Range<u64>>,
) {
    write!(
        report,
        "\nBoth channels after longest one-sided input  ·  {name}  ·  "
    )
    .unwrap();
    if let Some(first) = start
        && let Some(end) = first.checked_add(2400)
    {
        write!(
            report,
            "50 ms from {} (mix frame range {first}..{end})",
            audio_time(first)
        )
        .unwrap();
        // The mixer can run beyond the last confirmed segment. Keep its
        // original clock even when only part of the return reached disk.
        if let Some(saved) = published {
            append_run_overlap(
                report,
                "Published part of stereo recovery",
                name,
                first..end,
                saved,
            );
        }
    } else {
        report.push_str("50 ms not confirmed");
    }
}

#[test]
fn channel_return_is_a_mix_observation_and_can_be_unconfirmed() {
    let mut report = String::new();
    append_stereo_return(&mut report, "System audio", None, None);
    append_stereo_return(&mut report, "Microphone", Some(4800), None);
    assert!(report.contains("System audio  ·  50 ms not confirmed"));
    assert!(
        report.contains("Microphone  ·  50 ms from 00:00:00.100 (mix frame range 4800..7200)")
    );
}

#[test]
fn one_sided_run_intersects_the_confirmed_mix_even_between_block_boundaries() {
    let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
    inputs[1].activity.signal_blocks = 4;
    inputs[1].activity.right_only_blocks = 4;
    inputs[1].activity.longest_one_sided = Some(studio_recorder::OneSidedRun {
        signal: studio_recorder::SignalSide::Right,
        start: 480,
        end: 2400,
    });
    for (published, expected) in [
        (
            0..1600,
            "1120 stereo frames within, 800 outside (mix frame range 480..1600)",
        ),
        (
            640..1600,
            "960 stereo frames within, 960 outside (mix frame range 640..1600)",
        ),
        (
            1600..3200,
            "800 stereo frames within, 1120 outside (mix frame range 1600..2400)",
        ),
        (0..480, "0 stereo frames within, 1920 outside"),
        (2400..2880, "0 stereo frames within, 1920 outside"),
        (0..0, "0 stereo frames within, 1920 outside"),
    ] {
        let mut report = String::new();
        append_activity(&mut report, &inputs, Some(&published));
        let published_line =
            format!("Published part of longest one-sided run  ·  Microphone  ·  {expected}");
        assert_eq!(
            report
                .lines()
                .filter(
                    |line| line.starts_with("Published part of longest one-sided run")
                        || line.starts_with("Both channels after longest one-sided input")
                )
                .collect::<Vec<_>>(),
            [
                published_line.as_str(),
                "Both channels after longest one-sided input  ·  Microphone  ·  50 ms not confirmed",
            ]
        );
    }
    let mut report = String::new();
    append_activity(&mut report, &inputs, None);
    assert!(report.contains("right only for 40 ms"));
    assert!(!report.contains("Published part of longest one-sided run"));
}

#[test]
fn published_silence_excludes_preroll_and_unfinished_audio_on_both_boundaries() {
    let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
    inputs[1].activity.silent_blocks = 34;
    inputs[1].activity.longest_silence = Some(studio_recorder::SilentRun {
        start: 43200,
        end: 59520,
    });
    for (published, expected) in [
        (
            0..46400,
            "3200 stereo frames within, 13120 outside (mix frame range 43200..46400)",
        ),
        (
            44000..48000,
            "4000 stereo frames within, 12320 outside (mix frame range 44000..48000)",
        ),
        (0..43200, "0 stereo frames within, 16320 outside"),
        (59520..62400, "0 stereo frames within, 16320 outside"),
        (0..0, "0 stereo frames within, 16320 outside"),
    ] {
        let mut report = String::new();
        append_activity(&mut report, &inputs, Some(&published));
        assert!(report.ends_with(&format!(
            "Longest silence in published video  ·  Microphone  ·  {expected}"
        )));
    }
    let mut report = String::new();
    append_activity(&mut report, &inputs, None);
    assert!(!report.contains("Longest silence in published video"));
}

#[test]
fn silence_report_keeps_the_mixer_clock_even_beyond_published_audio() {
    let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
    inputs[0].activity.muted_blocks = 300;
    inputs[1].activity.silent_blocks = 301;
    inputs[1].activity.longest_silence = Some(studio_recorder::SilentRun {
        start: 48_000 * 3661,
        end: 48_000 * 3661 + 301 * 480,
    });
    let mut text = String::new();
    append_activity(&mut text, &inputs, None);
    assert_eq!(text.matches("Longest enabled silence").count(), 1);
    assert!(text.contains("Longest enabled silence  ·  Microphone  ·  3010 ms from 01:01:01.000 (mix frame range 175728000..175872480)"));
    assert!(text.contains("Counts may include audio beyond the saved files."));
}

#[test]
fn stereo_return_is_clipped_to_published_video_without_moving_the_mix_clock() {
    let mut inputs = [studio_recorder::InputDiagnostics::default(); 2];
    inputs[1].activity.longest_one_sided = Some(studio_recorder::OneSidedRun {
        signal: studio_recorder::SignalSide::Right,
        start: 480,
        end: 4800,
    });
    inputs[1].activity.stereo_return = Some(4800);
    for (saved, expected) in [
        (
            0..9600,
            "2400 stereo frames within, 0 outside (mix frame range 4800..7200)",
        ),
        (
            0..6400,
            "1600 stereo frames within, 800 outside (mix frame range 4800..6400)",
        ),
        (
            6400..8000,
            "800 stereo frames within, 1600 outside (mix frame range 6400..7200)",
        ),
        (
            5000..5100,
            "100 stereo frames within, 2300 outside (mix frame range 5000..5100)",
        ),
        (0..4800, "0 stereo frames within, 2400 outside"),
        (7200..8000, "0 stereo frames within, 2400 outside"),
        (0..0, "0 stereo frames within, 2400 outside"),
    ] {
        let mut report = String::new();
        append_activity(&mut report, &inputs, Some(&saved));
        assert!(report.contains("50 ms from 00:00:00.100 (mix frame range 4800..7200)"));
        let prefix = "Published part of stereo recovery";
        let expected = format!("{prefix}  ·  Microphone  ·  {expected}");
        assert_eq!(
            report
                .lines()
                .filter(|line| line.starts_with(prefix))
                .collect::<Vec<_>>(),
            [expected.as_str()]
        );
    }
    let mut report = String::new();
    append_activity(&mut report, &inputs, None);
    assert!(!report.contains("Published part of stereo recovery"));
    for invalid in [None, Some(4799), Some(u64::MAX)] {
        inputs[1].activity.stereo_return = invalid;
        report.clear();
        append_activity(&mut report, &inputs, Some(&(0..9600)));
        assert!(report.contains("Microphone  ·  50 ms not confirmed"));
        assert!(!report.contains("Published part of stereo recovery"));
    }
}
