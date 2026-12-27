//! Independent FFmpeg checks for portable replay and the native Windows worker.
use super::*;
use std::{
    fs,
    io::Write,
    num::NonZeroU32,
    path::Path,
    process::{Command, Stdio},
};
use studio_core::recording::RecordingSession;
use studio_media::codec::Track;

// Pipe the large NV12 frames. Store only elementary streams and the small
// stereo input in the temporary directory.
fn encode(root: &Path, profile: RecordingProfile, gop: usize) -> (Vec<u8>, Vec<u8>) {
    let mut video = Command::new("ffmpeg")
        .current_dir(root)
        .args(["-nostdin", "-v", "error", "-xerror", "-f", "rawvideo", "-s"])
        .arg(format!("{}x{}", profile.width(), profile.height()))
        .args(
            "-pix_fmt nv12 -r 30 -i pipe:0 -c:v libx264 -preset ultrafast -g"
                .split_ascii_whitespace(),
        )
        .arg(gop.to_string())
        .args(
            "-bf 0 -sc_threshold 0 -x264-params aud=1 -f h264 video.h264".split_ascii_whitespace(),
        )
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    let mut pcm = Vec::new();
    let mut stdin = video.stdin.take().unwrap();
    let result = generate(profile, |_, nv12, samples| {
        for value in samples.as_flattened() {
            pcm.extend_from_slice(&value.to_le_bytes());
        }
        stdin.write_all(nv12)
    });
    drop(stdin);
    assert!(video.wait().unwrap().success());
    result.unwrap();
    fs::write(root.join("stereo.f32le"), pcm).unwrap();
    assert!(Command::new("ffmpeg").current_dir(root)
        .args("-nostdin -v error -xerror -f f32le -ar 48000 -ac 2 -i stereo.f32le -c:a aac -b:a 128k -f adts audio.aac".split_ascii_whitespace())
        .status().unwrap().success());
    (
        fs::read(root.join("video.h264")).unwrap(),
        fs::read(root.join("audio.aac")).unwrap(),
    )
}

#[test]
#[ignore = "requires FFmpeg with libx264 and AAC, ffprobe and Python 3"]
fn replay_segment_trial_and_preserve_the_interrupted_prefix() {
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        replay(profile, 30);
        // A late IDR at frame 31 moves the next cut to frame 62. The last
        // file holds just one picture and the remaining two AAC packets.
        replay(profile, 31);
    }
}

fn replay(profile: RecordingProfile, gop: usize) {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let (video, audio) = encode(root, profile, gop);
    let mut starts: Vec<_> = video
        .windows(5)
        .enumerate()
        .filter_map(|(i, nal)| (nal == [0, 0, 0, 1, 9]).then_some(i))
        .collect();
    assert_eq!(starts.len(), TRIAL_FRAMES as usize);
    starts.push(video.len());
    replay_deadline(
        &root.join("deadline"),
        profile,
        &video,
        &audio,
        &starts,
        gop,
    );
    let out = root.join("complete");
    let interrupted = root.join("interrupted");
    let control = crate::Control::with_profile(profile);
    let stall = if gop == 30 {
        studio_platform::DeliveryStall::Screen
    } else {
        studio_platform::DeliveryStall::Microphone
    };
    // Interrupt after the first picture of segment three. Even though only
    // two segments were published, the third consumes a second of budget.
    let submitted = (gop * 2 + 1) as u32;
    let partial = interrupted.join("00003.partial.mp4");
    let mut before_retry = None;
    let mut failure = None;
    let mut completion = None;
    let mut attempts = 0;
    let (saved, count) = crate::with_recovery(
        &interrupted,
        Some(&out),
        6,
        &control,
        |path, seconds, current| {
            attempts += 1;
            let first = path == interrupted;
            assert_eq!(seconds, if first { 6 } else { 3 });
            assert_eq!(current.frames(), 0);
            assert_eq!(current.completed_segments(), 0);
            assert_eq!(current.profile(), profile);
            let count =
                crate::record_with_progress(path, NonZeroU32::MIN, current, |mut session| {
                    let frames = if first { submitted } else { TRIAL_FRAMES };
                    replay_packets(&mut session, current, &video, &audio, &starts, gop, frames);
                    use crate::encoder_queue::{WindowsItem, windows_stop};
                    let (tx, rx) = std::sync::mpsc::sync_channel(1);
                    let capture = if first {
                        Err(io::Error::new(io::ErrorKind::TimedOut, stall))
                    } else {
                        current.stop();
                        Ok(())
                    };
                    windows_stop(capture, frames, tx, || {
                        if first {
                            // An ordinary source stall must disconnect without
                            // either end marker, even with a published prefix.
                            assert!(rx.recv().is_err());
                            drop(session);
                            return Ok(None);
                        }
                        let (_, end): (_, WindowsItem<()>) = rx.recv().unwrap();
                        assert!(matches!(end, WindowsItem::Finish));
                        assert!(rx.recv().is_err());
                        session.finish(frames).map(Some)
                    })
                })?;
            assert_eq!(current.frames(), TRIAL_FRAMES);
            assert_eq!(current.completed_segments(), 3);
            completion = Some(replacement_report(current));
            Ok(Some(count))
        },
        |error, remaining| {
            assert_eq!(remaining, 3);
            assert_eq!(
                studio_platform::DeliveryStall::from_error(error),
                Some(stall)
            );
            assert_eq!(control.frames(), submitted);
            assert_eq!(control.completed_segments(), 2);
            assert!(error.to_string().contains("00003.partial.mp4"), "{error}");
            assert!(!out.exists());
            before_retry = Some(fs::read(&partial).unwrap());
            failure = Some(retry_report(&control, error, 6, remaining));
        },
    )
    .unwrap()
    .unwrap();
    assert_eq!(attempts, 2);
    assert_eq!(saved, out);
    assert_eq!(count, 3);
    assert_eq!(control.completed_segments(), 2);
    assert!(before_retry.unwrap() == fs::read(partial).unwrap());
    assert_eq!(interrupted.read_dir().unwrap().count(), 3);
    for name in ["00001.mp4", "00002.mp4"] {
        assert!(
            fs::read(out.join(name)).unwrap() == fs::read(interrupted.join(name)).unwrap(),
            "interruption changed {name}"
        );
    }
    let failure = failure.unwrap();
    verify_recovery(
        &interrupted,
        &out,
        &failure,
        &completion.unwrap(),
        submitted,
        submitted - 1,
    );
    if gop == 30 {
        verify(&out, profile, None);
        verify(&interrupted, profile, Some(&failure));
    } else {
        verify_delayed(&out, profile, None);
        verify_delayed(&interrupted, profile, Some(&failure));
    }
}

/// Exercise the counted Windows end marker with packetized video and audio
/// from the same source used by the unfinalized disconnect and recovery test.
fn replay_deadline(
    path: &Path,
    profile: RecordingProfile,
    video: &[u8],
    audio: &[u8],
    starts: &[usize],
    gop: usize,
) {
    use crate::encoder_queue::{Pressure, WINDOWS_CAPACITY, WindowsItem, windows_stop};
    use std::{
        sync::mpsc::sync_channel,
        time::{Duration, Instant},
    };
    let control = crate::Control::with_profile(profile);
    let error = crate::record_with_progress(path, NonZeroU32::MIN, &control, |mut session| {
        replay_packets(&mut session, &control, video, audio, starts, gop, 59);
        let (tx, rx) = sync_channel(WINDOWS_CAPACITY);
        let deadline = Instant::now();
        let capture = Pressure {
            mode: profile.mode(),
            ..Default::default()
        }
        .submit(
            &tx,
            WindowsItem::Frame(59),
            deadline,
            || deadline + Duration::from_millis(1),
            || panic!("no time to retry"),
        );
        windows_stop(capture, control.frames(), tx, || {
            let (_, end) = rx.recv().unwrap();
            assert!(end.into_frame(59)?.is_none());
            assert!(rx.recv().is_err());
            session.finish(59).map(Some)
        })
    })
    .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    assert_eq!(control.frames(), 59);
    assert_eq!(control.completed_segments(), 2);
    assert_eq!(control.published_video_duration().as_millis(), 1966);
    assert_eq!(
        crate::suggested_profile(&error).is_some(),
        profile == RecordingProfile::FullHd30
    );
    assert!(error.to_string().contains("Saved all 59 submitted frames."));
    let report = verify_deadline(path, &control, &error);
    assert_eq!(report["delayed_cuts"], usize::from(gop == 31));
    assert_eq!(report["max_cut_delay_frames"], gop - 30);
}

fn replay_packets(
    session: &mut RecordingSession,
    current: &crate::Control,
    video: &[u8],
    audio: &[u8],
    starts: &[usize],
    gop: usize,
    frames: u32,
) {
    // Use real encoded packets for the Windows preflight check on hosts
    // without Media Foundation. Exercise both supported priming layouts.
    let mut preflight = crate::software_check::windows::Output::default();
    let mut usage = crate::control::PictureTracker::new(current);
    let mut adts = audio;
    // libavcodec includes one priming packet before the 99 media packets.
    let mut ticks = -1024i64;
    for (i, range) in starts.windows(2).take(frames as usize).enumerate() {
        let mut push = |track, stamp, data: &[u8]| {
            if i < 32 {
                match track {
                    Track::Video => preflight.video(stamp, data).unwrap(),
                    Track::Audio if stamp >= 0 || gop == 30 => {
                        preflight.audio(stamp, data).unwrap()
                    }
                    Track::Audio => {}
                }
            }
            session.push(track, stamp, data.to_vec()).unwrap();
        };
        let pts = i as i64 * 1600;
        push(Track::Video, pts, &video[range[0]..range[1]]);
        while ticks < pts + 1600 {
            assert_eq!(&adts[..2], &[0xff, 0xf1]);
            let size = (u32::from_be_bytes(adts[3..7].try_into().unwrap()) >> 13) & 0x1fff;
            let (packet, rest) = adts.split_at(size as usize);
            push(Track::Audio, ticks, &packet[7..]);
            adts = rest;
            ticks += 1024;
        }
        current.submitted((i + 1) as u32);
        usage.observe(pts as u64);
        if i == 30 {
            assert!(preflight.complete().is_err());
        } else if i == 31 {
            assert_eq!(ticks, 50 * 1024);
            preflight.complete().unwrap();
        }
    }
    if frames == TRIAL_FRAMES {
        assert!(adts.is_empty());
        assert_eq!(ticks, 99 * 1024);
    }
}

// Preserve the first attempt before a retry can replace its diagnostics.
// Keep this file outside the recording directory checked by the trial.
pub(crate) fn failure_report(control: &crate::Control, error: &io::Error) -> tempfile::TempPath {
    let report = tempfile::NamedTempFile::new().unwrap().into_temp_path();
    let video = control.published_video_report().expect("published prefix");
    let counts = control
        .submitted_video()
        .map(|v| format!("{v}\n"))
        .unwrap_or_default();
    fs::write(
        &report,
        format!("{counts}{video}\nRecording interrupted: {error}\n"),
    )
    .unwrap();
    report
}

// Capture the original counters inside the callback. The success line is
// appended only after the replacement actually completes.
pub(crate) fn retry_report(
    control: &crate::Control,
    error: &io::Error,
    total: u32,
    remaining: u32,
) -> tempfile::TempPath {
    let report = failure_report(control, error);
    let mut file = fs::OpenOptions::new().append(true).open(&report).unwrap();
    let row = control
        .windows_recovery_report(error, total, NonZeroU32::MIN, remaining, false)
        .unwrap();
    let hint = crate::input_retry_hint(error).unwrap();
    writeln!(file, "{}", control.picture_use().unwrap()).unwrap();
    writeln!(file, "{row}").unwrap();
    writeln!(file, "Retry after {} submitted frames, up to {remaining} s. {hint} Select a source again to record system audio and the default microphone, or cancel.", control.frames()).unwrap();
    report
}

pub(crate) fn replacement_report(control: &crate::Control) -> String {
    // The trial feeds a distinct picture and a full stereo interval on each
    // submission. Its 63-picture stop is shorter than the three-second limit.
    let us = control
        .stop_to_finalization()
        .unwrap()
        .as_nanos()
        .div_ceil(1000);
    format!(
        "Stop to final MP4: {}.{:03} ms\n{}\nWindows recording {} frames={} segments={} segment_seconds=1 missing_system=0 missing_microphone=0 missing_both=0\n",
        us / 1000,
        us % 1000,
        control.picture_use().unwrap(),
        control.profile().name(),
        control.frames(),
        control.completed_segments()
    )
}

pub(crate) fn verify_recovery(
    first: &Path,
    replacement: &Path,
    failure: &Path,
    completion: &str,
    submitted: u32,
    published: u32,
) {
    let mut file = fs::OpenOptions::new().append(true).open(failure).unwrap();
    writeln!(
        file,
        "Recovery completed separately. Counts cover only the new recording."
    )
    .unwrap();
    drop(file);
    let report = tempfile::NamedTempFile::new().unwrap().into_temp_path();
    fs::write(&report, completion).unwrap();
    let output = Command::new(if cfg!(windows) { "python" } else { "python3" })
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args(["-B", "windows_recovery.py", "--allow-early-stop"])
        .arg(first)
        .arg(replacement)
        .arg("--diagnostics")
        .arg(failure)
        .arg("--report")
        .arg(&report)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let data: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(data["budget"]["remaining_seconds"], 3);
    assert_eq!(data["budget"]["submitted_frames"], submitted);
    assert_eq!(data["budget"]["unpublished_frames"], submitted - published);
    assert_eq!(data["interrupted"]["frames"], published);
    assert_eq!(data["recovered"]["frames"], TRIAL_FRAMES);
    assert_eq!(data["recovered"]["segments"], 3);
}

pub(crate) fn inspect_segments(
    script: &str,
    path: &Path,
    profile: &str,
    failure: Option<&Path>,
) -> serde_json::Value {
    let mut check = Command::new(if cfg!(windows) { "python" } else { "python3" });
    check
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args(["-B", script, "--check-seeks"])
        .arg(path)
        .args(["--segment-seconds", "1", "--profile", profile]);
    if let Some(report) = failure {
        check.arg("--failure-report").arg(report);
    }
    let output = check.output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

pub(crate) fn verify_deadline(
    path: &Path,
    control: &crate::Control,
    error: &io::Error,
) -> serde_json::Value {
    let failure = failure_report(control, error);
    let report = inspect_segments(
        "windows_segments.py",
        path,
        control.profile().name(),
        Some(&failure),
    );
    assert_eq!(report["reported_published_ms"], 1966);
    assert_eq!(report["interrupted"], true);
    assert_eq!(report["saved_frames"], 59);
    assert_eq!(report["reported_video_frames"]["saved"], 59);
    assert_eq!(report["frames"], 59);
    assert_eq!(report["audio_packets"], if cfg!(windows) { 94 } else { 93 });
    assert_eq!(report["audio_excess_frames"], 832);
    assert_eq!(report["segments"], 2);
    assert_eq!(report["verified_seeks"], 8);
    assert!(report["partial"].is_null());
    report
}

fn verify_delayed(path: &Path, profile: RecordingProfile, failure: Option<&Path>) {
    let interrupted = failure.is_some();
    let report = inspect_segments("windows_segments.py", path, profile.name(), failure);
    assert_eq!(report["frames"], if interrupted { 62 } else { 63 });
    let packets = if interrupted { 97 } else { 99 };
    assert_eq!(report["audio_packets"], packets + i32::from(cfg!(windows)));
    assert_eq!(
        report["audio_excess_frames"],
        if interrupted { 128 } else { 576 }
    );
    assert_eq!(report["segments"], if interrupted { 2 } else { 3 });
    // Each 31-frame segment has four distinct checkpoints. The final
    // one-picture file is a single valid seek target on a complete run.
    assert_eq!(report["verified_seeks"], if interrupted { 8 } else { 9 });
    assert_eq!(report["delayed_cuts"], 2);
    assert_eq!(report["max_cut_delay_frames"], 1);
    assert_eq!(report["interrupted"], interrupted);
    if interrupted {
        assert_eq!(report["partial"], "00003.partial.mp4");
        assert_eq!(report["reported_published_ms"], 2066);
        assert_eq!(report["reported_partial_phase"], "writing");
    } else {
        assert!(report["partial"].is_null());
    }
}

pub(crate) fn verify(path: &Path, profile: RecordingProfile, failure: Option<&Path>) {
    let mut check = Command::new(if cfg!(windows) { "python" } else { "python3" });
    check
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args(["-B", "windows_segment_trial.py", "check", profile.name()])
        .arg(path);
    if let Some(failure) = failure {
        check.arg("--interrupted");
        let report = inspect_segments("windows_segments.py", path, profile.name(), Some(failure));
        assert_eq!(
            report["reported_published_ms"],
            1000 * report["segments"].as_u64().unwrap()
        );
        assert_eq!(report["reported_partial_phase"], "writing");
    }
    assert!(check.status().unwrap().success());
}
