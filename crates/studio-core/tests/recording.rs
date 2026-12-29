use std::{
    fs::{self, File},
    num::NonZeroU32,
    process::Command,
};
use studio_core::flv::Flv;
use studio_core::{
    recording::{Recording, RecordingConfig, RecordingMode, RecordingProgress, RecordingSession},
    router::{Delivery, Router},
};
use studio_media::{
    codec::{EncodedPacket, PacketSink, Track},
    frame::Timestamp,
};

fn config() -> RecordingConfig {
    RecordingConfig {
        width: 320,
        height: 180,
        sps: vec![0x67, 0x42, 0, 0x1f],
        pps: vec![0x68, 0x80],
        segment_seconds: NonZeroU32::MIN,
    }
}

// Structural tests use short placeholder NALs. The FFmpeg test below uses real media.
fn packet(track: Track, pts: i64, duration: u32, idr: bool) -> EncodedPacket {
    EncodedPacket {
        stream_id: if track == Track::Video { 1 } else { 2 },
        track,
        pts: Timestamp {
            ticks: pts,
            ticks_per_second: NonZeroU32::new(48000).unwrap(),
        },
        dts_ticks: pts,
        duration: NonZeroU32::new(duration).unwrap(),
        keyframe: idr,
        config_version: 1,
        payload: vec![0, 0, 0, 1, if idr { 0x65 } else { 0x41 }].into(),
    }
}

#[test]
fn wait_for_idr_and_preserve_previous_file_on_interruption() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    for index in 0..3 {
        sink.write(&packet(Track::Video, index * 24000, 24000, index == 0))
            .unwrap();
        sink.write(&packet(Track::Audio, index * 24000, 24000, false))
            .unwrap();
    }
    assert_eq!(sink.completed_segments(), 0);
    assert!(!out.join("00001.mp4").exists());
    sink.write(&packet(Track::Video, 72000, 1600, true))
        .unwrap();
    assert_eq!(sink.completed_segments(), 1);
    drop(sink);
    let file = mp4::read_mp4(File::open(out.join("00001.mp4")).unwrap()).unwrap();
    assert_eq!(file.tracks()[&1].sample_count(), 3);
    assert!(!out.join("00001.partial.mp4").exists());
    assert!(out.join("00002.partial.mp4").exists());
    assert!(!out.join("00002.mp4").exists());
}

#[test]
fn reject_invalid_config_and_do_not_overwrite_completed_files() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    assert!(
        Recording::create(
            &out,
            RecordingConfig {
                sps: vec![0x67],
                ..config()
            }
        )
        .is_err()
    );
    assert!(!out.exists());
    let mut sink = Recording::create(&out, config()).unwrap();
    assert!(Recording::create(&out, config()).is_err());
    sink.write(&packet(Track::Video, 0, 1600, true)).unwrap();
    sink.write(&packet(Track::Audio, 0, 1024, false)).unwrap();
    let file = out.join("00001.mp4");
    fs::write(&file, b"existing").unwrap();
    let error = sink.finish().unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::AlreadyExists);
    assert!(error.to_string().contains("No MP4 published."));
    assert!(error.to_string().contains("publishing 00001.mp4"));
    assert!(
        error
            .to_string()
            .contains("00001.partial.mp4 was finalized and synced")
    );
    assert!(!error.to_string().contains("may be unplayable"));
    assert!(!error.to_string().contains("Published MP4:"));
    let pending = mp4::read_mp4(File::open(out.join("00001.partial.mp4")).unwrap()).unwrap();
    assert_eq!(pending.tracks().len(), 2);
    assert_eq!(fs::read(file).unwrap(), b"existing");
}

#[test]
fn replacement_directory_cannot_receive_the_first_packet() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    fs::rename(&out, tmp.path().join("original")).unwrap();
    fs::create_dir(&out).unwrap();
    let error = sink
        .write(&packet(Track::Video, 0, 1600, true))
        .unwrap_err();
    assert!(RecordingProgress::directory_unverified(&error));
    assert!(out.read_dir().unwrap().next().is_none());
    assert_eq!(sink.completed_segments(), 0);
}

#[test]
fn moved_directory_preserves_earlier_files_and_stops_publication() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    for offset in [0, 48000] {
        sink.write(&packet(Track::Video, offset, 48000, true))
            .unwrap();
        sink.write(&packet(Track::Audio, offset, 48000, false))
            .unwrap();
    }
    let first = fs::read(out.join("00001.mp4")).unwrap();
    let moved = tmp.path().join("original");
    // Windows can rename the open partial but refuses to move its parent
    // while the writer still has a child open. Stage it outside both roots.
    let partial = "00002.partial.mp4";
    let staged = tmp.path().join(partial);
    fs::rename(out.join(partial), &staged).unwrap();
    fs::rename(&out, &moved).unwrap();
    fs::create_dir(&out).unwrap();
    fs::rename(&staged, moved.join(partial)).unwrap();
    // The second partial is the very same file. Only the directory differs.
    fs::hard_link(moved.join(partial), out.join(partial)).unwrap();
    assert!(same_file::is_same_file(moved.join(partial), out.join(partial)).unwrap());
    let error = sink.finish().unwrap_err();
    assert!(RecordingProgress::directory_unverified(&error), "{error}");
    assert!(error.to_string().contains("Published MP4: 00001.mp4"));
    assert!(error.to_string().contains("Check the original drive"));
    assert_eq!(fs::read(moved.join("00001.mp4")).unwrap(), first);
    assert!(out.join(partial).exists());
    assert!(!out.join("00002.mp4").exists());
    assert!(!moved.join("00002.mp4").exists());
}

#[test]
fn moved_or_replaced_partial_is_never_published_or_removed() {
    for replace in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let out = tmp.path().join("capture");
        let mut sink = Recording::create(&out, config()).unwrap();
        for offset in [0, 48000] {
            sink.write(&packet(Track::Video, offset, 48000, true))
                .unwrap();
            sink.write(&packet(Track::Audio, offset, 48000, false))
                .unwrap();
        }
        let first = fs::read(out.join("00001.mp4")).unwrap();
        let partial = out.join("00002.partial.mp4");
        let moved = tmp.path().join("moved.mp4");
        fs::rename(&partial, &moved).unwrap();
        if replace {
            fs::write(&partial, b"unrelated").unwrap();
        }
        let error = sink.finish().unwrap_err();
        assert!(!RecordingProgress::directory_unverified(&error));
        let message = error.to_string();
        assert!(message.contains("Published MP4: 00001.mp4"), "{message}");
        assert!(message.contains("Could not verify 00002.partial.mp4"));
        assert!(!message.contains("was finalized and synced"));
        assert_eq!(first, fs::read(out.join("00001.mp4")).unwrap());
        assert!(!out.join("00002.mp4").exists());
        assert_eq!(
            mp4::read_mp4(File::open(moved).unwrap())
                .unwrap()
                .tracks()
                .len(),
            2
        );
        if replace {
            assert_eq!(fs::read(partial).unwrap(), b"unrelated");
        } else {
            assert!(!partial.exists());
        }
    }
}

#[cfg(unix)]
#[test]
fn a_symlink_to_the_original_file_is_not_a_publishable_partial() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    sink.write(&packet(Track::Video, 0, 1600, true)).unwrap();
    sink.write(&packet(Track::Audio, 0, 1024, false)).unwrap();
    let partial = out.join("00001.partial.mp4");
    let moved = tmp.path().join("moved.mp4");
    fs::rename(&partial, &moved).unwrap();
    std::os::unix::fs::symlink(moved, &partial).unwrap();
    assert!(
        sink.finish()
            .unwrap_err()
            .to_string()
            .contains("Could not verify")
    );
    assert!(partial.is_symlink());
    assert!(!out.join("00001.mp4").exists());
}

#[test]
fn invalid_timing_or_codec_change_poison_the_segment() {
    let first = packet(Track::Video, 0, 1600, true);
    let next = packet(Track::Video, 1600, 1600, false);
    for bad in [
        first.clone(),
        EncodedPacket {
            config_version: 2,
            ..next.clone()
        },
        EncodedPacket {
            dts_ticks: 1500,
            ..next.clone()
        },
        EncodedPacket {
            payload: vec![0, 0, 0, 9, 0x41].into(),
            ..next.clone()
        },
        EncodedPacket {
            keyframe: true,
            ..next.clone()
        },
    ] {
        let tmp = tempfile::tempdir().unwrap();
        let out = tmp.path().join("capture");
        let mut sink = Recording::create(&out, config()).unwrap();
        sink.write(&first).unwrap();
        sink.write(&packet(Track::Audio, 0, 1024, false)).unwrap();
        assert!(sink.write(&bad).is_err());
        assert!(sink.finish().is_err());
        assert!(!out.join("00001.mp4").exists());
    }
}

#[test]
fn never_publish_a_missing_audio_track() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    sink.write(&packet(Track::Video, 0, 1600, true)).unwrap();
    let error = sink.finish().unwrap_err();
    assert!(error.to_string().contains("segment 1 incomplete"));
    assert!(!out.join("00001.mp4").exists());
}

#[test]
#[ignore = "requires FFmpeg with libx264 and AAC"]
fn real_packets_route_to_independently_decodable_segments() {
    let tmp = tempfile::tempdir().unwrap();
    let input = tmp.path().join("source.mp4");
    let out = tmp.path().join("segments");
    let status = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-bf",
            "0",
            "-g",
            "30",
            "-sc_threshold",
            "0",
            "-video_track_timescale",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "aac",
        ])
        .arg(&input)
        .status()
        .unwrap();
    assert!(status.success());

    let mut reader = mp4::read_mp4(File::open(&input).unwrap()).unwrap();
    let video = &reader.tracks()[&1];
    let config = RecordingConfig {
        width: 1280,
        height: 720,
        sps: video.sequence_parameter_set().unwrap().to_vec(),
        pps: video.picture_parameter_set().unwrap().to_vec(),
        ..config()
    };
    let diagnostics = tmp.path().join("diagnostics");
    let mut session = RecordingSession::diagnostic(&diagnostics).unwrap();
    for parameter in [&config.sps, &config.pps] {
        session
            .header(&[&[0, 0, 0, 1][..], parameter].concat())
            .unwrap();
    }
    let flv_path = tmp.path().join("shared.flv");
    let mut flv = Flv::new(File::create_new(&flv_path).unwrap(), &config).unwrap();
    let mut sink = Recording::create(&out, config).unwrap();
    let mut packets = Vec::new();
    for (id, track) in [(1, Track::Video), (2, Track::Audio)] {
        assert_eq!(reader.tracks()[&id].timescale(), 48000);
        let mut ticks = 0;
        // The FFmpeg AAC encoder supplies one initial 1024-sample priming packet.
        let first = if track == Track::Audio { 2 } else { 1 };
        for number in first..=reader.tracks()[&id].sample_count() {
            let sample = reader.read_sample(id, number).unwrap().unwrap();
            let mut encoded = packet(track, ticks, sample.duration, sample.is_sync);
            encoded.payload = sample.bytes;
            packets.push(encoded);
            ticks += i64::from(sample.duration);
        }
    }
    packets.sort_by_key(|packet| packet.pts.ticks);
    let budget = std::num::NonZeroUsize::new(1_000_000);
    let mut router = Router::new(budget, budget);
    for encoded in packets {
        // Model the native transforms delivering Annex B and raw AAC.
        let mut data = encoded.payload.to_vec();
        if encoded.track == Track::Video {
            to_annex_b(&mut data);
        }
        session
            .push(encoded.track, encoded.pts.ticks, data)
            .unwrap();
        let result = router.distribute(&encoded);
        assert_eq!(result.recording, Some(Delivery::Queued));
        assert_eq!(result.stream, Some(Delivery::Queued));
        let stored = router.pop_recording().unwrap();
        let sent = router.pop_stream().unwrap();
        assert_eq!(stored.payload.as_ptr(), sent.payload.as_ptr());
        sink.write(&stored).unwrap();
        flv.write(&sent).unwrap();
    }
    sink.finish().unwrap();
    flv.finish().unwrap();
    assert_eq!(out.read_dir().unwrap().count(), 2);
    assert_eq!(session.finish(60).unwrap(), 1);
    assert_eq!(diagnostics.read_dir().unwrap().count(), 2);
    let stream_packets = decode(&flv_path);
    let expected = decoded_pixels(&input);
    assert_eq!(expected.len(), 60 * 1280 * 720 * 3 / 2);
    assert!(
        decoded_pixels(&flv_path) == expected,
        "FLV changed decoded frames"
    );
    for name in ["00001.mp4", "shared.flv"] {
        let path = diagnostics.join(name);
        assert!(
            decoded_pixels(&path) == expected,
            "{name} altered the video"
        );
        for (track, reference) in decode(&path).iter().zip(&stream_packets) {
            assert_eq!(track.len(), reference.len());
            for (actual, expected) in track.iter().zip(reference) {
                assert_eq!(actual["data_hash"], expected["data_hash"]);
                assert_eq!(actual["flags"], expected["flags"]);
                for field in ["pts_time", "dts_time"] {
                    let a = actual[field].as_str().unwrap().parse::<f64>().unwrap();
                    let b = expected[field].as_str().unwrap().parse::<f64>().unwrap();
                    assert!((a - b).abs() < 0.001);
                }
            }
        }
    }
    let mut frames = Vec::new();
    let mut recorded = [Vec::new(), Vec::new()];
    for name in ["00001.mp4", "00002.mp4"] {
        let path = out.join(name);
        frames.extend(decoded_pixels(&path));
        let segment = mp4::read_mp4(File::open(&path).unwrap()).unwrap();
        assert_eq!(segment.tracks()[&1].sample_count(), 30);
        assert_eq!(segment.tracks()[&2].sample_count(), 47);
        for (target, mut packets) in recorded.iter_mut().zip(decode(&path)) {
            target.append(&mut packets);
        }
    }
    assert!(frames == expected, "segmentation changed decoded frames");
    for (index, (archive, stream)) in recorded.iter().zip(stream_packets).enumerate() {
        assert_eq!(archive.len(), stream.len());
        for (i, (stored, sent)) in archive.iter().zip(stream).enumerate() {
            assert_eq!(stored["data_hash"], sent["data_hash"]);
            assert!(sent["data_hash"].is_string());
            assert_eq!(stored["flags"], sent["flags"]);
            let (ticks, count) = if index == 0 { (1600, 30) } else { (1024, 47) };
            let seconds = ticks as f64 / 48000.0;
            for field in ["pts_time", "dts_time"] {
                let local = stored[field].as_str().unwrap().parse::<f64>().unwrap();
                let global = sent[field].as_str().unwrap().parse::<f64>().unwrap();
                assert!((local - seconds * (i % count) as f64).abs() < 0.000001);
                assert!((global - seconds * i as f64).abs() < 0.001);
            }
        }
    }
}

fn decoded_pixels(path: &std::path::Path) -> Vec<u8> {
    let decoded = Command::new("ffmpeg")
        .args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path)
        .args([
            "-map",
            "0:v",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "rawvideo",
            "-",
        ])
        .output()
        .unwrap();
    assert!(
        decoded.status.success(),
        "{}",
        String::from_utf8_lossy(&decoded.stderr)
    );
    decoded.stdout
}

fn decode(path: &std::path::Path) -> [Vec<serde_json::Value>; 2] {
    let status = Command::new("ffmpeg")
        .args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path)
        .args(["-map", "0:v", "-map", "0:a", "-f", "null", "-"])
        .status()
        .unwrap();
    assert!(status.success());
    let report = Command::new("ffprobe")
        .args([
            "-v",
            "error",
            "-show_packets",
            "-show_data_hash",
            "sha256",
            "-show_entries",
            "packet=stream_index,flags,pts_time,dts_time,data_hash",
            "-of",
            "json",
        ])
        .arg(path)
        .output()
        .unwrap();
    assert!(report.status.success());
    let mut result = [Vec::new(), Vec::new()];
    let json: serde_json::Value = serde_json::from_slice(&report.stdout).unwrap();
    for packet in json["packets"].as_array().unwrap() {
        result[packet["stream_index"].as_u64().unwrap() as usize].push(packet.clone());
    }
    result
}

#[test]
fn flv_requires_both_tracks_and_rejects_discontinuities() {
    let mut flv = Flv::new(Vec::new(), &config()).unwrap();
    let first = packet(Track::Video, 0, 1600, true);
    flv.write(&first).unwrap();
    assert!(flv.finish().is_err());
    let mut flv = Flv::new(Vec::new(), &config()).unwrap();
    flv.write(&first).unwrap();
    flv.write(&packet(Track::Audio, 0, 1024, true)).unwrap();
    assert!(flv.write(&first).is_err());
    assert!(flv.finish().is_err());
}

#[test]
fn preexisting_partial_is_not_reported_as_an_interrupted_recording() {
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("capture");
    let mut sink = Recording::create(&out, config()).unwrap();
    let partial = out.join("00001.partial.mp4");
    fs::write(&partial, b"unrelated").unwrap();
    let error = sink
        .write(&packet(Track::Video, 0, 1600, true))
        .unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::AlreadyExists);
    assert!(
        error
            .to_string()
            .contains("Could not create segment 1 at 00001.partial.mp4")
    );
    assert!(!error.to_string().contains("may be unplayable"));
    assert_eq!(fs::read(partial).unwrap(), b"unrelated");
}

fn to_annex_b(mut nal: &mut [u8]) {
    while !nal.is_empty() {
        let (size, rest) = nal.split_at_mut(4);
        let len = u32::from_be_bytes(size.try_into().unwrap()) as usize;
        size.copy_from_slice(&[0, 0, 0, 1]);
        nal = &mut rest[len..];
    }
}

#[test]
#[ignore = "requires FFmpeg with libx264 and AAC"]
fn single_clip_presents_exact_samples_after_non_aligned_priming() {
    let tmp = tempfile::tempdir().unwrap();
    let source = tmp.path().join("source.mp4");
    // 1024 frames of AAC delay plus 1088 of actual silence model a 2112-frame
    // lead. Compare with a decoder which ignores every edit in the source.
    let status = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=1280x720:r=30:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=997:sample_rate=48000:d=1,adelay=1088S:all=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-bf",
            "0",
            "-video_track_timescale",
            "48000",
            "-c:a",
            "aac",
            "-ac",
            "2",
        ])
        .arg(&source)
        .status()
        .unwrap();
    assert!(status.success());
    let mut reader = mp4::read_mp4(File::open(&source).unwrap()).unwrap();
    let out = tmp.path().join("edited");
    let mut job = RecordingSession::single_clip(&out, Default::default(), 2112).unwrap();
    let video = &reader.tracks()[&1];
    for set in [
        video.sequence_parameter_set().unwrap(),
        video.picture_parameter_set().unwrap(),
    ] {
        job.header(&[&[0, 0, 0, 1][..], set].concat()).unwrap();
    }
    for id in 1..=30 {
        let mut data = reader.read_sample(1, id).unwrap().unwrap().bytes.to_vec();
        to_annex_b(&mut data);
        job.push(Track::Video, i64::from(id - 1) * 1600, data)
            .unwrap();
    }
    assert_eq!(reader.tracks()[&2].sample_count(), 49);
    for id in 1..=49 {
        let data = reader.read_sample(2, id).unwrap().unwrap().bytes.to_vec();
        job.push(Track::Audio, i64::from(id - 1) * 1024 - 2112, data)
            .unwrap();
    }
    assert_eq!(job.finish(30).unwrap(), 1);
    let mp4 = out.join("00001.mp4");
    check_edited_tracks(&mp4, 30, 49);
    let original = pcm(&source, true);
    let edited = pcm(&mp4, false);
    assert_eq!(original.len(), 49 * 1024 * 8);
    // Some decoders expose the last packet's 64 padding samples even though
    // the presentation duration is exact. Check the entire audible window.
    assert!(
        (48000 * 8..=48064 * 8).contains(&edited.len()),
        "{} decoded frames",
        edited.len() / 8
    );
    assert!(edited[..48000 * 8] == original[2112 * 8..(2112 + 48000) * 8]);
    assert_eq!(decoded_pixels(&source), decoded_pixels(&mp4));
}

fn pcm(path: &std::path::Path, ignore: bool) -> Vec<u8> {
    let result = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-ignore_editlist",
            if ignore { "1" } else { "0" },
            "-i",
        ])
        .arg(path)
        .args(["-map", "0:a:0", "-f", "f32le", "pipe:1"])
        .output()
        .unwrap();
    assert!(result.status.success());
    result.stdout
}

fn check_edited_tracks(mp4: &std::path::Path, frames: u32, packets: u32) {
    let probe = Command::new("ffprobe")
        .args([
            "-v",
            "error",
            "-of",
            "json",
            "-show_entries",
            "stream=start_pts,time_base,duration_ts,nb_frames",
        ])
        .arg(mp4)
        .output()
        .unwrap();
    assert!(probe.status.success());
    let meta: serde_json::Value = serde_json::from_slice(&probe.stdout).unwrap();
    let streams = meta["streams"].as_array().unwrap();
    assert_eq!(streams.len(), 2);
    for (stream, count) in streams.iter().zip([frames, packets]) {
        assert_eq!(stream["time_base"], "1/48000");
        assert_eq!(stream["start_pts"], 0);
        assert_eq!(stream["duration_ts"], frames * 1600);
        assert_eq!(stream["nb_frames"], count.to_string());
    }
}

#[test]
#[ignore = "requires FFmpeg with libx264 and AAC, and Python 3 on Linux"]
fn segmented_aac_edits_decode_continuously_and_survive_interruption() {
    let tmp = tempfile::tempdir().unwrap();
    let source = tmp.path().join("source.mp4");
    let status = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=30:d=3.1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=997:sample_rate=48000:d=3.1,adelay=1088S:all=1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-bf",
            "0",
            "-g",
            "30",
            "-sc_threshold",
            "0",
            "-video_track_timescale",
            "48000",
            "-c:a",
            "aac",
            "-ac",
            "2",
        ])
        .arg(&source)
        .status()
        .unwrap();
    assert!(status.success());
    let original = pcm(&source, true);
    let pictures = decoded_pixels(&source);
    const SIZE: usize = 1280 * 720 * 3 / 2;
    assert_eq!(pictures.len(), 93 * SIZE);
    for interrupted in [false, true] {
        let out = tmp
            .path()
            .join(if interrupted { "broken" } else { "complete" });
        let mut reader = mp4::read_mp4(File::open(&source).unwrap()).unwrap();
        let mut job =
            RecordingSession::with_aac_edits(&out, RecordingMode::Hd30, 2112, NonZeroU32::MIN)
                .unwrap();
        let progress = job.progress();
        let video = &reader.tracks()[&1];
        for set in [
            video.sequence_parameter_set().unwrap(),
            video.picture_parameter_set().unwrap(),
        ] {
            job.header(&[&[0, 0, 0, 1][..], set].concat()).unwrap();
        }
        let mut next = 0u32;
        for i in 0..93 {
            let mut bytes = reader
                .read_sample(1, i + 1)
                .unwrap()
                .unwrap()
                .bytes
                .to_vec();
            to_annex_b(&mut bytes);
            job.push(Track::Video, i64::from(i) * 1600, bytes).unwrap();
            while next * 1024 < (i + 1) * 1600 + 2112 {
                let data = reader
                    .read_sample(2, next + 1)
                    .unwrap()
                    .unwrap()
                    .bytes
                    .to_vec();
                job.push(Track::Audio, i64::from(next) * 1024 - 2112, data)
                    .unwrap();
                next += 1;
            }
            if interrupted && progress.completed_segments() == 1 {
                break;
            }
        }
        if interrupted {
            drop(job);
            assert!(out.join("00002.partial.mp4").exists());
            assert!(!out.join("00002.mp4").exists());
            assert_eq!(progress.completed_segments(), 1);
        } else {
            assert_eq!(job.finish(93).unwrap(), 4);
            assert_eq!(out.read_dir().unwrap().count(), 4);
            // Priming and repeated decoder history do not extend the edited track.
            let span = progress.published_audio_span(47_999..48_001).unwrap();
            assert_eq!(
                (span.first.get(), span.last.get(), span.start, span.end),
                (1, 2, 47_999, 1)
            );
        }
        #[cfg(target_os = "linux")]
        {
            let mut check = Command::new("python3");
            check
                .args([
                    "-B",
                    concat!(
                        env!("CARGO_MANIFEST_DIR"),
                        "/../../benches/macos_segments.py"
                    ),
                    "--segment-seconds",
                    "1",
                ])
                .arg(&out);
            if interrupted {
                assert!(!check.output().unwrap().status.success());
                check.arg("--interrupted");
            }
            let result = check.output().unwrap();
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
            let summary: serde_json::Value = serde_json::from_slice(&result.stdout).unwrap();
            assert_eq!(summary["segments"], progress.completed_segments());
            assert_eq!(summary["profile"], "720p30");
            assert_eq!(summary["partial"], interrupted);
            assert_eq!(summary["leading"], 2112);
            assert_eq!(summary["frames"], if interrupted { 30 } else { 93 });
            assert_eq!(summary["packets"], if interrupted { 49 } else { 148 });
            assert_eq!(summary["padding"], if interrupted { 64 } else { 640 });
        }
        for i in 0..progress.completed_segments() {
            let path = out.join(format!("{:05}.mp4", i + 1));
            let frames = if i == 3 { 3 } else { 30 };
            let start = i * 48000 + 2112;
            let end = start + frames * 1600;
            let first = if i == 0 { 0 } else { start.div_ceil(1024) - 3 };
            let count = end.div_ceil(1024) - first;
            check_edited_tracks(&path, frames, count);
            let offset = i as usize * 30 * SIZE;
            assert!(decoded_pixels(&path) == pictures[offset..offset + frames as usize * SIZE]);
            let edited = pcm(&path, false);
            let size = frames as usize * 1600 * 8;
            assert!((size..size + 8192).contains(&edited.len()));
            let reference = &original[start as usize * 8..end as usize * 8];
            assert!(edited[..size] == *reference, "segment {}", i + 1);
        }
    }
}
