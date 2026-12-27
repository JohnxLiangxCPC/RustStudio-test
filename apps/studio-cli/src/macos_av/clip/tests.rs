use super::*;
use crate::{
    RecordingProfile,
    macos_av::{Interval, with_recovery},
};
use std::path::Path;
use studio_media::codec::{EncodedPacket, Encoder};

fn check_marker(image: &[u8], index: u32) {
    if image.len() == 1 {
        assert_eq!(image, &[index as u8]);
    } else {
        assert_eq!(image.len(), RecordingProfile::Hd30.nv12_bytes());
        assert_eq!(image[0], 16 + index as u8);
    }
}

struct Pictures(u32, bool, u32);
impl Video for Pictures {
    fn encode(&mut self, image: &[u8], idr: bool) -> io::Result<Vec<u8>> {
        check_marker(image, self.0);
        assert_eq!(idr, self.0.is_multiple_of(self.2));
        self.0 += 1;
        Ok(if idr {
            vec![
                0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80, 0, 0, 1, 0x65, 1,
            ]
        } else {
            vec![0, 0, 1, 0x41, 1]
        })
    }
    fn finish(self) -> io::Result<u32> {
        Ok(self.0 - u32::from(self.1))
    }
}

struct Sound {
    input: i64,
    next: i64,
    drain: bool,
    bad_pad: bool,
    packets: Option<std::vec::IntoIter<Vec<u8>>>,
}

impl AudioEncoder for Sound {
    fn submit(&mut self, b: AudioBlock<'_>) -> io::Result<()> {
        assert_eq!(b.first_sample, self.input as u64);
        assert_eq!(b.pts.ticks, self.input);
        assert_eq!(b.frames(), if self.input % 1600 == 0 { 1024 } else { 576 });
        for pair in b.samples().as_chunks::<2>().0 {
            assert_eq!(pair, &[self.input as f32 / 1_000_000.0, -0.5]);
            self.input += 1;
        }
        Ok(())
    }
}
impl Audio for Sound {
    fn padding(&self) -> Option<u32> {
        Some((self.next - self.input) as u32 + u32::from(self.bad_pad))
    }
}
impl Encoder for Sound {
    type Error = io::Error;
    fn begin_drain(&mut self) -> io::Result<()> {
        self.drain = true;
        Ok(())
    }
    fn poll_output(&mut self) -> io::Result<EncoderOutput> {
        if !self.drain && self.next + 3072 > self.input {
            return Ok(EncoderOutput::Pending);
        }
        if self.drain && self.next >= self.input {
            return Ok(EncoderOutput::Drained);
        }
        let ticks = self.next;
        self.next += 1024;
        Ok(EncoderOutput::Packet(EncodedPacket {
            stream_id: 2,
            track: Track::Audio,
            config_version: 1,
            pts: Timestamp {
                ticks,
                ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
            },
            dts_ticks: ticks,
            duration: NonZeroU32::new(1024).unwrap(),
            keyframe: true,
            payload: match &mut self.packets {
                Some(packets) => packets.next().unwrap().into(),
                None => vec![1, 2].into(),
            },
        }))
    }
}

fn open(path: &Path) -> io::Result<Clip<Sound, Pictures>> {
    Ok(Clip {
        job: RecordingSession::single_clip(path, RecordingProfile::Hd30, 2112)?,
        video: Pictures(0, false, u32::MAX),
        audio: Sound {
            input: 0,
            next: -2112,
            drain: false,
            bad_pad: false,
            packets: None,
        },
        leading: 2112,
        hardware: false,
        packets: 0,
    })
}

fn samples(index: u32) -> [Stereo; STEP] {
    std::array::from_fn(|j| [(index as usize * STEP + j) as f32 / 1_000_000.0, -0.5])
}

#[test]
fn delayed_packets_cover_non_aligned_intervals_beyond_interleave_capacity() {
    for frames in [1, 30, 97] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("clip");
        let mut clip = open(&path).unwrap();
        for i in 0..frames {
            clip.write(i, &[i as u8], &samples(i)).unwrap();
        }
        assert!(!path.join("00001.mp4").exists());
        let r = clip.finish(frames).unwrap();
        assert!(!r.hardware);
        assert_eq!(r.leading, 2112);
        assert_eq!(r.packets * 1024, frames * 1600 + r.leading + r.padding);
        assert!(r.padding < 1024);
        assert!(path.join("00001.mp4").is_file());
        assert_eq!(std::fs::read_dir(&path).unwrap().count(), 1);
        assert!(open(&path).is_err());
    }
}

#[test]
fn teardown_and_each_incomplete_drain_leave_only_partial_media() {
    for failure in ["capture", "audio", "video"] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("clip");
        let result = super::run(
            &path,
            1,
            &crate::Control::default(),
            || {
                let mut clip = open(&path)?;
                clip.video.1 = failure == "video";
                clip.audio.bad_pad = failure == "audio";
                Ok(clip)
            },
            |send| {
                for i in 0..4 {
                    send(Interval {
                        index: i,
                        host: 90000 + u64::from(i) * 1600,
                        nv12: &[i as u8],
                        pcm: &samples(i),
                    })?;
                }
                if failure == "capture" {
                    return Err(io::Error::other("teardown"));
                }
                Ok(Some(((), 4)))
            },
        );
        let error = result.unwrap_err().to_string();
        assert!(error.contains("No MP4 published."));
        assert!(error.contains("00001.partial.mp4"));
        assert!(error.contains(if failure == "capture" {
            "teardown"
        } else {
            "Incomplete macOS encoder drain"
        }));
        assert!(path.join("00001.partial.mp4").is_file());
        assert!(!path.join("00001.mp4").exists());
    }
}

fn replay_inputs(dir: &Path, video: &[u8], frames: usize) -> (Vec<usize>, Vec<Vec<u8>>) {
    let mut boundaries: Vec<_> = video
        .windows(5)
        .enumerate()
        .filter_map(|(i, w)| (w == [0, 0, 0, 1, 9]).then_some(i))
        .collect();
    assert_eq!(boundaries.len(), frames);
    boundaries.push(video.len());
    let audio = std::fs::read(dir.join("source.aac")).unwrap();
    let mut adts = audio.as_slice();
    let mut packets = Vec::new();
    while !adts.is_empty() {
        assert_eq!(&adts[..2], &[0xff, 0xf1]);
        let len = (u32::from_be_bytes(adts[3..7].try_into().unwrap()) >> 13) & 0x1fff;
        let (packet, rest) = adts.split_at(len as usize);
        packets.push(packet[7..].to_vec());
        adts = rest;
    }
    (boundaries, packets)
}

struct Replay<'a>(&'a [u8], &'a [usize], usize);
impl Video for Replay<'_> {
    fn encode(&mut self, marker: &[u8], idr: bool) -> io::Result<Vec<u8>> {
        let i = self.2;
        check_marker(marker, i as u32);
        assert_eq!(idr, i.is_multiple_of(30));
        self.2 += 1;
        Ok(self.0[self.1[i]..self.1[i + 1]].to_vec())
    }
    fn finish(self) -> io::Result<u32> {
        Ok(self.2 as u32)
    }
}

#[test]
#[ignore = "requires FFmpeg with libx264 and AAC, ffprobe and Python 3"]
fn replay_macos_queue_overflow_across_a_cut() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("overflow");
    for args in [
        "-i testsrc2=s=1280x720:r=30 -frames:v 59 -c:v libx264 -preset ultrafast -g 30 -sc_threshold 0 -bf 0 -x264-params aud=1 -f h264 source.h264",
        "-i sine=frequency=997:sample_rate=48000,atrim=end_sample=94400,adelay=1088S:all=1 -ac 2 -c:a aac -f adts source.aac",
    ] {
        assert!(
            std::process::Command::new("ffmpeg")
                .current_dir(dir.path())
                .args(["-nostdin", "-v", "error", "-xerror", "-f", "lavfi"])
                .args(args.split_ascii_whitespace())
                .status()
                .unwrap()
                .success()
        );
    }
    let video = std::fs::read(dir.path().join("source.h264")).unwrap();
    let (boundaries, packets) = replay_inputs(dir.path(), &video, 59);
    assert_eq!(packets.len(), 95);
    let profile = RecordingProfile::Hd30;
    let report = check_overflow(&path, profile, || {
        let mut clip = open(&path)?;
        clip.audio.packets = Some(packets.into_iter());
        Ok(Clip {
            job: RecordingSession::with_aac_edits(&path, profile, 2112, NonZeroU32::MIN)?,
            video: Replay(&video, &boundaries, 0),
            audio: clip.audio,
            leading: clip.leading,
            hardware: clip.hardware,
            packets: clip.packets,
        })
    });
    assert_eq!(report["packets"], 95);
    assert_eq!(report["leading"], 2112);
    assert_eq!(report["padding"], 768);
}

// Replay real compressed access units at the codec boundary without a Mac.
// The independent decoder must see the same pictures and audible samples.
#[test]
#[ignore = "requires FFmpeg with libx264 and AAC"]
fn replay_real_packets_through_recording_worker() {
    use std::process::Command;
    let dir = tempfile::tempdir().unwrap();
    let run = |args: &str| {
        let output = Command::new("ffmpeg")
            .current_dir(dir.path())
            .args(["-nostdin", "-v", "error", "-xerror"])
            .args(args.split_ascii_whitespace())
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        output.stdout
    };
    run(
        "-f lavfi -i testsrc2=s=1280x720:r=30 -frames:v 4 -c:v libx264 -preset ultrafast -bf 0 -x264-params aud=1 -f h264 source.h264",
    );
    // 1088 samples of silence plus 1024 of encoder delay model the Apple edit.
    run(
        "-f lavfi -i sine=frequency=997:sample_rate=48000,atrim=end_sample=6400,adelay=1088S:all=1 -ac 2 -c:a aac -f adts source.aac",
    );
    let video = std::fs::read(dir.path().join("source.h264")).unwrap();
    let (boundaries, packets) = replay_inputs(dir.path(), &video, 4);
    assert_eq!(packets.len(), 9);
    use crate::macos_av::{Driver, Input};
    let original = run("-i source.aac -f f32le pipe:1");
    let source = run("-i source.h264 -f rawvideo -pix_fmt yuv420p pipe:1");
    let size = 1280 * 720 * 3 / 2;
    assert_eq!(source.len(), 4 * size);
    for (name, stop, frames, count, padding) in [
        ("full", false, 4, 9, 704),
        ("early", true, 3, 7, 256),
        ("retry", false, 4, 9, 704),
    ] {
        let path = dir.path().join(name);
        let control = crate::Control::default();
        let interrupted = dir.path().join("interrupted");
        let partial = interrupted.join("00001.partial.mp4");
        let recover = name == "retry";
        let first = if recover { &interrupted } else { &path };
        let mut before = None;
        let attempt = |destination: &Path, limit: u32, control: &crate::Control| {
            super::run(
                destination,
                limit,
                control,
                || {
                    let mut clip = open(destination)?;
                    clip.audio.packets = Some(packets.clone().into_iter());
                    Ok(Clip {
                        video: Replay(&video, &boundaries, 0),
                        job: clip.job,
                        audio: clip.audio,
                        leading: clip.leading,
                        hardware: clip.hardware,
                        packets: clip.packets,
                    })
                },
                |send| {
                    let mut driver = Driver::controlled(control, 1, limit * 30, send);
                    for i in 0..4 {
                        driver.timeline.video(7000 + i * 1600, &[i as u8])?;
                    }
                    // All attempts receive the same 140 ms of confirmed audio.
                    // Stop after 2 pictures and still deliver the final batch.
                    for n in 0..=14 {
                        let t = 7000 + n * 480;
                        let block: [Stereo; 480] = std::array::from_fn(|j| {
                            [(n as usize * 480 + j) as f32 / 1_000_000.0, -0.5]
                        });
                        driver.audio(Input::Playback, t, &block)?;
                        driver.audio(Input::Microphone, t, &[[0.0; 2]; 480])?;
                        if stop && n == 7 {
                            assert_eq!(control.frames(), 2);
                            control.stop();
                        }
                    }
                    if destination == interrupted {
                        assert_eq!(control.frames(), 4);
                        return Err(io::Error::new(
                            io::ErrorKind::TimedOut,
                            studio_platform::DeliveryStall::Microphone,
                        ));
                    }
                    let (_, report) = driver.finish(4)?;
                    Ok(Some((report, control.frames())))
                },
            )
        };
        let (saved, (report, summary)) = with_recovery(
            first,
            recover.then_some(path.as_path()),
            2,
            &control,
            attempt,
            |error, left| {
                assert_eq!(left, 1);
                assert!(error.to_string().contains("No MP4 published."));
                assert!(error.to_string().contains("00001.partial.mp4"));
                assert!(!path.exists());
                before = Some(std::fs::read(&partial).unwrap());
            },
        )
        .unwrap()
        .unwrap();
        assert_eq!(saved, path);
        if recover {
            let before = before.unwrap();
            assert!(!before.is_empty());
            assert_eq!(std::fs::read(&partial).unwrap(), before);
            assert!(!interrupted.join("00001.mp4").exists());
        }
        assert_eq!(report.frames, frames);
        let ticks = frames * 1600;
        assert_eq!(report.tail, u64::from(6720 - ticks));
        assert_eq!(report.unused, u64::from(4 - frames));
        assert_eq!((summary.packets, summary.padding), (count, padding));
        let edited = run(&format!("-i {name}/00001.mp4 -map 0:a -f f32le pipe:1"));
        assert!((ticks * 8..=(ticks + padding) * 8).contains(&(edited.len() as u32)));
        assert!(edited[..ticks as usize * 8] == original[2112 * 8..(2112 + ticks as usize) * 8]);
        let images = run(&format!(
            "-i {name}/00001.mp4 -map 0:v -fps_mode passthrough -f rawvideo -pix_fmt yuv420p pipe:1"
        ));
        assert!(images == source[..frames as usize * size]);
        let probe = Command::new("ffprobe")
            .args([
                "-v",
                "error",
                "-of",
                "csv=p=0",
                "-show_entries",
                "stream=start_pts,duration_ts,nb_frames",
            ])
            .arg(path.join("00001.mp4"))
            .output()
            .unwrap();
        assert!(probe.status.success());
        assert_eq!(
            String::from_utf8(probe.stdout)
                .unwrap()
                .lines()
                .collect::<Vec<_>>(),
            [format!("0,{ticks},{frames}"), format!("0,{ticks},{count}")]
        );
    }
}

#[test]
fn interruption_requires_a_fresh_destination_and_independent_session() {
    let dir = tempfile::tempdir().unwrap();
    let first = dir.path().join("first");
    let second = dir.path().join("second");
    let control = crate::Control::default();
    let attempt = |path: &Path, control: &crate::Control, interrupt: bool| {
        super::run(
            path,
            2,
            control,
            || open(path),
            |send| {
                for index in 0..3 {
                    send(Interval {
                        index,
                        host: 9000 + u64::from(index) * 1600,
                        nv12: &[index as u8],
                        pcm: &samples(index),
                    })?;
                    control.submitted(index + 1);
                }
                if interrupt {
                    control.stop();
                    return Err(io::Error::new(
                        io::ErrorKind::BrokenPipe,
                        "stream interrupted",
                    ));
                }
                Ok(Some(((), 3)))
            },
        )
    };
    let error = attempt(&first, &control, true).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
    assert!(error.to_string().contains("stream interrupted"));
    let partial = first.join("00001.partial.mp4");
    let bytes = std::fs::read(&partial).unwrap();
    assert!(!bytes.is_empty());
    assert_eq!(
        attempt(&second, &control, false).unwrap_err().kind(),
        io::ErrorKind::InvalidInput
    );
    let next = crate::Control::default();
    assert_eq!(
        attempt(&first, &next, false).unwrap_err().kind(),
        io::ErrorKind::AlreadyExists
    );
    assert_eq!(next.frames(), 0);
    assert!(attempt(&second, &next, false).unwrap().is_some());
    assert!(second.join("00001.mp4").is_file());
    assert_eq!(std::fs::read(partial).unwrap(), bytes);
    assert!(!first.join("00001.mp4").exists());
}

#[test]
fn capture_cleanup_and_a_late_capacity_rejection_survive_the_mac_worker_join() {
    use studio_core::recording::{RecordingProgress, StorageShortfall};
    use studio_platform::DeliveryStall;

    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("take");
    let control = crate::Control::default();
    let error = super::run::<_, _, ()>(
        &path,
        1,
        &control,
        || {
            let mut clip = open(&path)?;
            let mut readings = [u64::MAX, 17].into_iter();
            clip.job = clip
                .job
                .prepare_live(30, move |_| Ok(readings.next().unwrap()))?;
            Ok(clip)
        },
        |send| {
            send(Interval {
                index: 0,
                host: 0,
                nv12: &[0],
                pcm: &samples(0),
            })?;
            studio_platform::after_capture_cleanup(
                Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    DeliveryStall::Screen,
                )),
                [Err(io::Error::other("detach failed"))],
            )
        },
    )
    .unwrap_err();
    let message = error.to_string();
    for part in [
        DeliveryStall::Screen.to_string().as_str(),
        "detach failed",
        "only 17 available",
        "No MP4 published.",
    ] {
        assert_eq!(message.matches(part).count(), 1, "{message}");
    }
    assert_eq!(error.kind(), io::ErrorKind::StorageFull);
    assert!(RecordingProgress::preflight_failed(&error));
    assert_eq!(StorageShortfall::from_error(&error).unwrap().available, 17);
    assert!(DeliveryStall::from_error(&error).is_none());
    assert_eq!(control.completed_segments(), 0);
    assert!(!path.exists());
}

#[test]
fn picker_observes_prepared_video_toolbox_mode_and_a_retry_rechecks_it() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("capture");
    let first = crate::Control::with_preview();
    for (control, hardware) in [(&first, true), (&first.next_attempt(), false)] {
        assert_eq!(control.encoder(), None);
        let expected = crate::RecordingEncoder::VideoToolbox { hardware };
        let result = super::run(
            &path,
            1,
            control,
            || {
                let mut clip = open(&path)?;
                clip.hardware = hardware;
                Ok(clip)
            },
            |_| {
                assert_eq!(control.encoder(), Some(expected));
                assert_eq!(control.software_preflight(), None);
                Ok(None::<((), u32)>)
            },
        )
        .unwrap();
        assert!(result.is_none());
        assert_eq!(control.encoder(), Some(expected));
        assert!(!path.exists());
    }
    assert_eq!(
        first.encoder(),
        Some(crate::RecordingEncoder::VideoToolbox { hardware: true })
    );
}

#[test]
fn stop_before_selection_skips_setup_and_cancelled_picker_creates_no_directory() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("out");
    let stop = crate::Control::default();
    stop.stop();
    let result = super::run::<Sound, Pictures, ()>(
        &path,
        1,
        &stop,
        || panic!("opened encoders"),
        |_| panic!("opened picker"),
    );
    assert!(result.unwrap().is_none());
    assert_eq!(stop.encoder(), None);
    let result = super::run(
        &path,
        1,
        &crate::Control::default(),
        || open(&path),
        |_| Ok(None::<((), u32)>),
    );
    assert!(result.unwrap().is_none());
    assert!(!path.exists());
}

#[test]
fn rotation_forces_only_boundary_idrs_and_counts_unique_encoder_packets() {
    for frames in [29, 30, 31, 60, 61, 93] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("parts");
        let mut clip = open(&path).unwrap();
        clip.job =
            RecordingSession::with_aac_edits(&path, RecordingProfile::Hd30, 2112, NonZeroU32::MIN)
                .unwrap();
        clip.video.2 = 30;
        for i in 0..frames {
            clip.write(i, &[i as u8], &samples(i)).unwrap();
        }
        let report = clip.finish(frames).unwrap();
        assert_eq!(report.segments, frames.div_ceil(30));
        assert_eq!(report.packets * 1024, frames * 1600 + 2112 + report.padding);
        assert_eq!(
            std::fs::read_dir(&path).unwrap().count(),
            report.segments as usize
        );
        for n in 1..=report.segments {
            assert!(path.join(format!("{n:05}.mp4")).is_file());
        }
    }
}

#[test]
fn failed_drain_keeps_the_published_prefix() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("parts");
    let mut clip = open(&path).unwrap();
    clip.job =
        RecordingSession::with_aac_edits(&path, RecordingProfile::Hd30, 2112, NonZeroU32::MIN)
            .unwrap();
    clip.video.2 = 30;
    clip.audio.bad_pad = true;
    let progress = clip.job.progress();
    for i in 0..65 {
        clip.write(i, &[i as u8], &samples(i)).unwrap();
    }
    assert_eq!(progress.completed_segments(), 2);
    let error = progress.failure(clip.finish(65).unwrap_err()).to_string();
    assert!(error.contains("00001.mp4 through 00002.mp4"));
    assert!(error.contains("00003.partial.mp4"));
    for n in 1..=2 {
        assert!(path.join(format!("{n:05}.mp4")).is_file());
    }
    assert!(!path.join("00003.mp4").exists());
}

#[test]
fn offline_trial_preserves_tone_phase_and_frame_order_across_cuts() {
    struct Check(RecordingProfile, u32, Option<u32>);
    impl Writer for Check {
        type Output = u32;
        fn write(&mut self, index: u32, nv12: &[u8], pcm: &[Stereo; STEP]) -> io::Result<()> {
            assert_eq!(index, self.1);
            if self.2 == Some(index) {
                return Err(io::Error::other("encode failure"));
            }
            let pixels = self.0.width() * self.0.height();
            assert_eq!(nv12.len(), self.0.nv12_bytes());
            assert_eq!(nv12[0], 32 + 20 * (index % 9) as u8);
            assert_eq!(nv12[pixels - 1], nv12[0]);
            assert_eq!(
                &nv12[pixels..pixels + 2],
                &[72 + 12 * (index / 9) as u8, 168]
            );
            assert_eq!(&nv12[nv12.len() - 2..], &[72 + 12 * (index / 9) as u8, 168]);
            for block in pcm.as_chunks::<64>().0 {
                assert_eq!(block[0], [0.0, 0.0]);
                assert_eq!(block[16][0], 0.4);
                assert_eq!(block[8][1], 0.2);
            }
            self.1 += 1;
            Ok(())
        }
        fn finish(self, frames: u32) -> io::Result<u32> {
            assert_eq!(frames, self.1);
            Ok(frames)
        }
    }
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        assert_eq!(trial(Check(profile, 0, None), profile).unwrap(), 63);
        assert_eq!(
            trial(Check(profile, 0, Some(30)), profile)
                .unwrap_err()
                .to_string(),
            "encode failure"
        );
    }
}

#[test]
fn recovery_after_rotation_preserves_both_published_and_incomplete_files() {
    // Acknowledge each encode so this deterministic test never depends on
    // the relative scheduling of the producer and the six-slot worker.
    struct Paced(Pictures, std::sync::mpsc::Sender<()>);
    impl Video for Paced {
        fn encode(&mut self, image: &[u8], idr: bool) -> io::Result<Vec<u8>> {
            let packet = self.0.encode(image, idr)?;
            self.1.send(()).unwrap();
            Ok(packet)
        }
        fn finish(self) -> io::Result<u32> {
            self.0.finish()
        }
    }
    let root = tempfile::tempdir().unwrap();
    let first = root.path().join("original");
    let second = root.path().join("recovered");
    let read_first =
        || ["00001.mp4", "00002.partial.mp4"].map(|name| std::fs::read(first.join(name)).unwrap());
    let mut snapshot = None;
    let original = crate::Control::default();
    let mut recovered = None;
    let (saved, (frames, encoded)) = with_recovery(
        &first,
        Some(&second),
        3,
        &original,
        |path, limit, control| {
            assert_eq!(control.completed_segments(), 0);
            if path == second {
                recovered = Some(control.clone());
            }
            let (ack, received) = std::sync::mpsc::channel();
            super::run(
                path,
                limit,
                control,
                || {
                    let clip = open(path)?;
                    Ok(Clip {
                        video: Paced(Pictures(0, false, 30), ack),
                        job: RecordingSession::with_aac_edits(
                            path,
                            RecordingProfile::Hd30,
                            2112,
                            NonZeroU32::MIN,
                        )?,
                        audio: clip.audio,
                        leading: clip.leading,
                        hardware: false,
                        packets: 0,
                    })
                },
                |send| {
                    let frames = if path == first { 40 } else { limit * 30 };
                    for index in 0..frames {
                        send(Interval {
                            index,
                            host: u64::from(index) * 1600,
                            nv12: &[index as u8],
                            pcm: &samples(index),
                        })?;
                        control.submitted(index + 1);
                        received.recv().unwrap();
                    }
                    if path == first {
                        assert_eq!(control.completed_segments(), 1);
                        assert!(first.join("00001.mp4").is_file());
                        return Err(io::Error::new(
                            io::ErrorKind::TimedOut,
                            studio_platform::DeliveryStall::Screen,
                        ));
                    }
                    Ok(Some((frames, frames)))
                },
            )
        },
        |error, seconds| {
            assert_eq!(seconds, 1);
            assert!(error.to_string().contains("Published MP4: 00001.mp4"));
            assert!(error.to_string().contains("00002.partial.mp4"));
            snapshot = Some(read_first());
        },
    )
    .unwrap()
    .unwrap();
    assert_eq!(saved, second);
    assert_eq!(original.completed_segments(), 1);
    assert_eq!(recovered.unwrap().completed_segments(), 1);
    assert_eq!((frames, encoded.segments), (30, 1));
    assert!(second.join("00001.mp4").is_file());
    assert_eq!(read_first(), snapshot.unwrap());
    assert!(!first.join("00002.mp4").exists());
}

#[test]
fn monitoring_never_opens_a_file_and_recording_starts_at_the_first_fresh_sample() {
    use crate::{Control, host_mix::Input, macos_av::Driver};
    use std::sync::mpsc::{Sender, channel};
    use std::time::Duration;

    // Pace this offline producer on actual encoder input so a slow CI disk
    // cannot fill the bounded live queue. Pictures checks IDRs and markers.
    struct CheckedPictures(Pictures, Sender<()>);
    impl Video for CheckedPictures {
        fn encode(&mut self, image: &[u8], idr: bool) -> io::Result<Vec<u8>> {
            let packet = self.0.encode(&image[..1], idr)?;
            self.1.send(()).unwrap();
            Ok(packet)
        }
        fn finish(self) -> io::Result<u32> {
            self.0.finish()
        }
    }

    for cancel in [true, false] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("take");
        let control = Control::with_preview();
        let (ack, encoded) = channel();
        let result = super::run(
            &path,
            2,
            &control,
            || {
                let mut c = open(&path)?;
                c.job = RecordingSession::with_aac_edits(
                    &path,
                    control.profile(),
                    2112,
                    NonZeroU32::MIN,
                )?;
                Ok(Clip {
                    video: CheckedPictures(Pictures(0, false, 30), ack),
                    audio: c.audio,
                    job: c.job,
                    leading: c.leading,
                    hardware: false,
                    packets: 0,
                })
            },
            |send| {
                let bytes = control.profile().nv12_bytes();
                let mut driver = Driver::controlled(&control, bytes, 60, |i: Interval<'_>| {
                    send(i)?;
                    encoded.recv_timeout(Duration::from_secs(5)).unwrap();
                    Ok(())
                });
                let mut image = vec![128; bytes];
                driver.timeline.video(0, &image)?;
                for n in 0..=8 {
                    for source in [Input::Playback, Input::Microphone] {
                        driver.audio(source, n * 480, &[[0.375; 2]; 480])?;
                    }
                }
                // The offline clip must publish a monitoring image even
                // if the test thread is descheduled past the UI age limit.
                let preview = control.take_pending_preview().unwrap();
                assert!(!preview.recording);
                let [width, height] = crate::PREVIEW_SIZE;
                assert_eq!(preview.rgb.len(), width * height * 3);
                assert_eq!(control.frames(), 0);
                assert!(!path.exists());
                if cancel {
                    control.stop();
                    assert!(driver.timeline.complete());
                    return Ok(None);
                }
                control.start();
                driver.check_start(|| Ok(4800))?;
                let mut next = 0;
                for n in 0..=110 {
                    let offset = n * 480;
                    if offset >= next && next < 33 * 1600 {
                        image[0] = (next / 1600) as u8;
                        driver.timeline.video(4800 + next, &image)?;
                        next += 1600;
                    }
                    let block: [Stereo; 480] =
                        std::array::from_fn(|j| [(offset + j as u64) as f32 / 1_000_000.0, -0.5]);
                    driver.audio(Input::Playback, 4800 + offset, &block)?;
                    driver.audio(Input::Microphone, 4800 + offset, &[[0.0; 2]; 480])?;
                    if control.frames() == 32 {
                        control.stop();
                    }
                }
                let (_, report) = driver.finish(34)?;
                assert_eq!((report.frames, report.repeats, report.unused), (33, 0, 1));
                Ok(Some(((), control.frames())))
            },
        )
        .unwrap();
        if cancel {
            assert!(result.is_none());
            assert!(!path.exists());
        } else {
            let (_, summary) = result.unwrap();
            assert_eq!(summary.segments, 2);
            assert_eq!(summary.packets * 1024, 33 * 1600 + 2112 + summary.padding);
            assert_eq!(std::fs::read_dir(&path).unwrap().count(), 2);
            for name in ["00001.mp4", "00002.mp4"] {
                assert!(path.join(name).is_file());
            }
        }
    }
}

// Pace the first 53 submissions, then hold index 52 in the encoder while
// six more intervals fill the queue. No wall-clock sleeps or live devices.
fn overflow<A: Audio, V: Video>(
    path: &Path,
    control: &crate::Control,
    make: impl FnOnce() -> io::Result<Clip<A, V>> + Send,
    before_drain: impl FnOnce(),
) -> io::Error {
    use std::sync::mpsc::{self, Receiver, Sender};

    struct Gate<V> {
        inner: V,
        index: u32,
        started: Sender<()>,
        release: Receiver<()>,
    }
    impl<V: Video> Video for Gate<V> {
        fn encode(&mut self, image: &[u8], idr: bool) -> io::Result<Vec<u8>> {
            if self.index <= 52 {
                self.started.send(()).unwrap();
                if self.index == 52 {
                    self.release.recv().unwrap();
                }
            }
            self.index += 1;
            self.inner.encode(image, idr)
        }
        fn finish(self) -> io::Result<u32> {
            self.inner.finish()
        }
    }

    let (started, wait) = mpsc::channel();
    let (release, gate) = mpsc::channel();
    let profile = control.profile();
    super::run(
        path,
        3,
        control,
        || {
            let clip = make()?;
            Ok(Clip {
                video: Gate {
                    inner: clip.video,
                    index: 0,
                    started,
                    release: gate,
                },
                job: clip.job,
                audio: clip.audio,
                leading: clip.leading,
                hardware: clip.hardware,
                packets: clip.packets,
            })
        },
        |send| {
            let mut image = vec![128; profile.nv12_bytes()];
            let result = (0..60).try_for_each(|index| {
                image[..profile.width() * profile.height()].fill(16 + index as u8);
                send(Interval {
                    index,
                    host: u64::from(index) * STEP as u64,
                    nv12: &image,
                    pcm: &samples(index),
                })?;
                control.submitted(index + 1);
                if index <= 52 {
                    wait.recv().unwrap();
                }
                Ok::<_, io::Error>(())
            });
            before_drain();
            let previous = control.completed_segments();
            let _ = release.send(());
            drop(release);
            result
                .map(|_| Some(((), 60)))
                .inspect_err(|_| assert_eq!(previous, 1))
        },
    )
    .unwrap_err()
}

#[test]
fn queue_overflow_must_preserve_an_existing_file_and_report_failed_publication() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("collision");
    let second = path.join("00002.mp4");
    let control = crate::Control::default();
    let error = overflow(
        &path,
        &control,
        || {
            let mut clip = open(&path)?;
            clip.job = RecordingSession::with_aac_edits(
                &path,
                RecordingProfile::Hd30,
                2112,
                NonZeroU32::MIN,
            )?;
            clip.video = Pictures(0, false, 30);
            Ok(clip)
        },
        || std::fs::write(&second, b"unrelated").unwrap(),
    );
    let message = error.to_string();
    assert_eq!(error.kind(), io::ErrorKind::AlreadyExists, "{message}");
    assert!(message.contains("macOS encoder queue full."));
    assert!(message.contains("00002.partial.mp4 was finalized and synced"));
    assert_eq!(message.matches("Recording directory:").count(), 1);
    assert!(!message.contains("Saved all"));
    assert_eq!(control.completed_segments(), 1);
    assert_eq!(std::fs::read(second).unwrap(), b"unrelated");
    assert!(path.join("00002.partial.mp4").is_file());
    assert!(path.join("00001.mp4").is_file());
}

pub(in crate::macos_av) fn check_overflow<A: Audio, V: Video>(
    path: &Path,
    profile: RecordingProfile,
    make: impl FnOnce() -> io::Result<Clip<A, V>> + Send,
) -> serde_json::Value {
    let control = crate::Control::with_profile(profile);
    let error = overflow(path, &control, make, || {});
    assert_eq!(error.kind(), io::ErrorKind::WouldBlock, "{error}");
    assert!(
        error.to_string().contains("Saved all 59 submitted frames."),
        "{error}"
    );
    assert_eq!(control.frames(), 59);
    assert_eq!(control.completed_segments(), 2);
    let failure = crate::segment_trial::tests::failure_report(&control, &error);
    let report = crate::segment_trial::tests::inspect_segments(
        "macos_segments.py",
        path,
        profile.name(),
        Some(&failure),
    );
    assert_eq!(report["reported_published_ms"], 1966);
    assert_eq!(report["saved_frames"], 59);
    assert_eq!(report["reported_video_frames"]["saved"], 59);
    assert_eq!(report["segments"], 2);
    assert_eq!(report["partial"], false);
    assert_eq!(report["verified_seeks"], 8);
    report
}
