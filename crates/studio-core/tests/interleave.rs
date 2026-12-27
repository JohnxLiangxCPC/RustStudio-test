use studio_core::recording::{
    AacBitrate, RecordingMode, RecordingProfile, RecordingProgress, RecordingSession,
    StorageEstimate, StorageShortfall,
};
use studio_media::codec::Track::{Audio, Video};

const HEADER: &[u8] = &[0, 0, 1, 0x67, 0x42, 0, 31, 0, 0, 1, 0x68, 0x80];

#[test]
fn delayed_picture_and_priming_do_not_move_the_audio_origin() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let mut recorder = RecordingSession::new(&path).unwrap();
    recorder.header(HEADER).unwrap();
    for index in -1..4 {
        recorder.push(Audio, index * 1024, vec![1, 2]).unwrap();
    }
    assert!(!path.exists());
    recorder.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
    recorder.push(Video, 1600, vec![0, 0, 1, 0x41, 1]).unwrap();
    assert_eq!(recorder.finish(2).unwrap(), 1);
    let file = std::fs::File::open(path.join("00001.mp4")).unwrap();
    let reader = mp4::read_mp4(file).unwrap();
    assert_eq!(
        (reader.tracks()[&1].width(), reader.tracks()[&1].height()),
        (1280, 720)
    );
    assert_eq!(reader.tracks()[&1].sample_count(), 2);
    assert_eq!(reader.tracks()[&2].sample_count(), 4);
}

#[test]
fn higher_aac_rate_applies_to_both_preflights_and_the_offline_pair() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let rate = AacBitrate::Kbps192;
    for (profile, hourly) in [
        (RecordingProfile::Hd30, 2_075_040_000),
        (RecordingProfile::FullHd30, 4_423_680_000),
    ] {
        let estimate = StorageEstimate::for_mp4_with_audio(profile, 108_000, rate);
        assert_eq!(estimate.bytes, hourly);
        assert_eq!(
            StorageEstimate::for_mp4_with_audio(profile, 1, rate).bytes,
            hourly.div_ceil(108_000)
        );
        let dual = RecordingSession::diagnostic_for(&path, profile)
            .unwrap()
            .with_audio_bitrate(rate)
            .unwrap();
        assert_eq!(
            dual.preflight(108_000, |_| Ok(2 * hourly - 1))
                .unwrap_err()
                .kind(),
            std::io::ErrorKind::StorageFull
        );
        dual.preflight(108_000, |_| Ok(2 * hourly)).unwrap();
        assert!(dual.with_audio_bitrate(AacBitrate::Kbps128).is_err());
        let mut free = hourly;
        let mut live = RecordingSession::with_profile(&path, std::num::NonZeroU32::MIN, profile)
            .unwrap()
            .with_audio_bitrate(rate)
            .unwrap()
            .prepare_live(108_000, move |_| {
                free -= 1;
                Ok(free + 1)
            })
            .unwrap();
        live.header(HEADER).unwrap();
        live.push(Audio, 0, vec![1, 2]).unwrap();
        let error = live.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::StorageFull);
        assert!(!path.exists());
    }
}

#[test]
fn mp4_estimate_matches_the_preflight_boundary_at_every_duration_scale() {
    let tmp = tempfile::tempdir().unwrap();
    for (profile, per_frame, headroom) in [
        (RecordingProfile::Hd30, 18_920u64, 10),
        (RecordingProfile::FullHd30, 40_640, 20),
    ] {
        let session = RecordingSession::with_profile(
            &tmp.path().join("clip"),
            std::num::NonZeroU32::MIN,
            profile,
        )
        .unwrap();
        for frames in [1, 1800, 1801, 108_000, 864_001, u32::MAX] {
            let estimate = StorageEstimate::for_mp4(profile, frames);
            assert_eq!(estimate.bytes, per_frame * u64::from(frames));
            assert_eq!(estimate.headroom_percent, headroom);
            let err = session
                .preflight(frames, |_| Ok(estimate.bytes - 1))
                .unwrap_err();
            assert_eq!(err.kind(), std::io::ErrorKind::StorageFull);
            session.preflight(frames, |_| Ok(estimate.bytes)).unwrap();
        }
    }
    assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
}

#[test]
fn full_hd_space_check_covers_the_native_minute_including_lead_in() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let session = RecordingSession::with_profile(
        &path,
        std::num::NonZeroU32::new(20).unwrap(),
        RecordingProfile::FullHd30,
    )
    .unwrap();
    let actual = 23_695_278 + 23_894_848 + 23_891_774 + 108_857;
    for free in [67_093_254, actual - 1, 73_192_639] {
        let error = session.preflight(1801, |_| Ok(free)).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::StorageFull);
    }
    session.preflight(1801, |_| Ok(73_192_640)).unwrap();
    assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
}

#[test]
fn full_hd_uses_the_selected_bitrate_and_track_dimensions() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let mut session = RecordingSession::with_profile(
        &path,
        std::num::NonZeroU32::MIN,
        RecordingProfile::FullHd30,
    )
    .unwrap();
    assert_eq!(session.mode().nv12_bytes(), 3_110_400);
    assert_eq!(
        session.preflight(60, |_| Ok(2_438_399)).unwrap_err().kind(),
        std::io::ErrorKind::StorageFull
    );
    session.preflight(60, |_| Ok(2_438_400)).unwrap();
    session.header(HEADER).unwrap();
    session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
    session.push(Audio, 0, vec![1]).unwrap();
    session.push(Audio, 1024, vec![2]).unwrap();
    assert_eq!(session.finish(1).unwrap(), 1);
    let file = std::fs::File::open(path.join("00001.mp4")).unwrap();
    let reader = mp4::read_mp4(file).unwrap();
    let track = &reader.tracks()[&1];
    assert_eq!((track.width(), track.height()), (1920, 1080));
}

#[test]
fn delayed_or_stalled_encoder_cannot_exhaust_memory() {
    let tmp = tempfile::tempdir().unwrap();
    let mut session = RecordingSession::new(&tmp.path().join("clip")).unwrap();
    for i in 0..60 {
        session
            .push(Video, i * 1600, vec![0, 0, 1, 0x65, 1])
            .unwrap();
    }
    assert!(session.push(Video, 96000, vec![0, 0, 1, 0x65, 1]).is_err());
    assert!(session.finish(61).is_err());
}

#[test]
fn short_drain_and_discontinuities_never_finalize_a_file() {
    for gap in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("clip");
        let mut session = RecordingSession::new(&path).unwrap();
        session.header(HEADER).unwrap();
        session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        session.push(Audio, 0, vec![1]).unwrap();
        if gap {
            assert!(session.push(Audio, 2048, vec![1]).is_err());
        }
        assert!(session.finish(1).is_err());
        assert!(!path.join("00001.mp4").exists());
    }
}

#[test]
fn diagnostic_never_publishes_partial_flv_on_short_drain() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let mut session = RecordingSession::diagnostic(&path).unwrap();
    session.header(HEADER).unwrap();
    session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
    session.push(Audio, 0, vec![1]).unwrap();
    assert!(session.finish(1).is_err());
    assert!(path.join("shared.partial.flv").exists());
    assert!(!path.join("shared.flv").exists());
    assert!(!path.join("00001.mp4").exists());
}

#[test]
fn diagnostic_rejects_a_replaced_flv_without_losing_or_counting_an_extra_mp4() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let mut session = RecordingSession::diagnostic(&path).unwrap();
    let progress = session.progress();
    session.header(HEADER).unwrap();
    session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
    session.push(Audio, 0, vec![1]).unwrap();
    session.push(Audio, 1024, vec![1]).unwrap();
    let partial = path.join("shared.partial.flv");
    let moved = path.join("original.flv");
    std::fs::rename(&partial, &moved).unwrap();
    std::fs::write(&partial, b"other file").unwrap();
    let error = session.finish(1).unwrap_err();
    assert!(error.to_string().contains("Could not publish shared.flv"));
    assert_eq!(progress.completed_segments(), 1);
    assert!(path.join("00001.mp4").is_file());
    assert!(!path.join("shared.flv").exists());
    assert_eq!(std::fs::read(partial).unwrap(), b"other file");
    assert!(std::fs::read(moved).unwrap().starts_with(b"FLV"));
}

#[test]
fn preflight_checks_space_for_each_sink_and_leaves_no_files() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("clip");
    let single = RecordingSession::new(&path).unwrap();
    let double = RecordingSession::diagnostic(&path).unwrap();
    let bytes = 1_135_200;
    single
        .preflight(60, |parent| {
            assert_eq!(parent, tmp.path());
            Ok(bytes)
        })
        .unwrap();
    for (session, required) in [(&single, bytes), (&double, 2 * bytes)] {
        let error = session.preflight(60, |_| Ok(required - 1)).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::StorageFull);
        let reading = StorageShortfall::from_error(&error).unwrap();
        assert_eq!(reading.parent, tmp.path());
        assert_eq!(
            (reading.required, reading.available),
            (required, required - 1)
        );
        let wrapped = session.progress().failure(error);
        let reading = StorageShortfall::from_error(&wrapped).unwrap();
        assert_eq!(reading.parent, tmp.path());
        assert_eq!(
            (reading.required, reading.available),
            (required, required - 1)
        );
        session.preflight(60, |_| Ok(required)).unwrap();
    }
    assert!(single.preflight(0, |_| unreachable!()).is_err());
    assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
}

#[test]
fn only_a_capacity_comparison_provides_a_preflight_reading() {
    use std::io;
    let tmp = tempfile::tempdir().unwrap();
    let session = RecordingSession::new(&tmp.path().join("take")).unwrap();
    let failure = session.preflight(60, |_| Ok(0)).unwrap_err();
    let message = failure.to_string();
    assert_eq!(StorageShortfall::from_error(&failure).unwrap().available, 0);
    let query_error = session
        .preflight(60, |_| {
            Err(io::Error::new(io::ErrorKind::StorageFull, message))
        })
        .unwrap_err();
    assert_eq!(query_error.to_string(), failure.to_string());
    assert!(StorageShortfall::from_error(&query_error).is_none());
    assert!(StorageShortfall::from_error(&session.progress().failure(query_error)).is_none());
    assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
}

#[test]
fn preflight_rejects_missing_parent_and_existing_destination() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("missing").join("clip");
    let session = RecordingSession::new(&path).unwrap();
    assert!(session.preflight(60, |_| Ok(u64::MAX)).is_err());
    std::fs::create_dir_all(&path).unwrap();
    assert!(RecordingSession::new(&path).is_err());
}

#[test]
fn moving_the_preflight_parent_during_preview_never_redirects_output() {
    for replace in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let parent = tmp.path().join("selected");
        let original = tmp.path().join("original");
        std::fs::create_dir(&parent).unwrap();
        let mut session = RecordingSession::new(&parent.join("take")).unwrap();
        session.preflight(1, |_| Ok(u64::MAX)).unwrap();
        std::fs::rename(&parent, &original).unwrap();
        if replace {
            std::fs::create_dir(&parent).unwrap();
        }
        session.header(HEADER).unwrap();
        session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        let error = session.push(Audio, 0, vec![1]).unwrap_err();
        assert!(
            error.to_string().contains("choose the folder again"),
            "{error}"
        );
        assert_eq!(session.progress().completed_segments(), 0);
        assert!(original.read_dir().unwrap().next().is_none());
        assert_eq!(parent.exists(), replace);
        assert!(!parent.join("take").exists());
    }
}

#[test]
fn moving_the_parent_while_reading_free_space_aborts_before_the_probe() {
    let tmp = tempfile::tempdir().unwrap();
    let parent = tmp.path().join("selected");
    let original = tmp.path().join("original");
    std::fs::create_dir(&parent).unwrap();
    let session = RecordingSession::new(&parent.join("take")).unwrap();
    let error = session
        .preflight(1, |selected| {
            std::fs::rename(selected, &original)?;
            std::fs::create_dir(selected)?;
            Ok(u64::MAX)
        })
        .unwrap_err();
    assert!(
        error.to_string().contains("folder identity changed"),
        "{error}"
    );
    assert!(parent.read_dir().unwrap().next().is_none());
    assert!(original.read_dir().unwrap().next().is_none());
}

#[test]
fn live_capacity_must_still_cover_the_whole_take_at_the_first_write() {
    for mode in [
        RecordingMode::Hd30,
        RecordingMode::Hd60,
        RecordingMode::FullHd30,
        RecordingMode::FullHd60,
    ] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("clip");
        let frames = 60 * mode.fps() + 2;
        let required = StorageEstimate::for_mp4(mode, frames).bytes;
        let mut readings = [required, required - 1].into_iter();
        let mut session = RecordingSession::with_profile(&path, std::num::NonZeroU32::MIN, mode)
            .unwrap()
            .prepare_live(frames, move |_| Ok(readings.next().unwrap()))
            .unwrap();
        session.header(HEADER).unwrap();
        session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        let error = session.push(Audio, 0, vec![1]).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::StorageFull);
        assert!(RecordingProgress::preflight_failed(&error));
        let reading = StorageShortfall::from_error(&error).unwrap();
        assert_eq!(reading.parent, tmp.path());
        assert_eq!(
            (reading.required, reading.available),
            (required, required - 1)
        );
        assert_eq!(session.progress().completed_segments(), 0);
        assert!(session.push(Audio, 1024, vec![1]).is_err());
        assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
    }
}

#[test]
fn a_failed_lookup_or_a_folder_swap_at_start_never_offers_a_time_limit() {
    use std::io;
    for replace in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let parent = tmp.path().join("selected");
        let original = tmp.path().join("original");
        std::fs::create_dir(&parent).unwrap();
        let mut first = true;
        let mut session = RecordingSession::new(&parent.join("take"))
            .unwrap()
            .prepare_live(30, move |path| {
                if std::mem::take(&mut first) {
                    return Ok(u64::MAX);
                }
                if !replace {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
                std::fs::rename(path, &original)?;
                std::fs::create_dir(path)?;
                Ok(0)
            })
            .unwrap();
        session.header(HEADER).unwrap();
        session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        let error = session.push(Audio, 0, vec![1]).unwrap_err();
        assert!(StorageShortfall::from_error(&error).is_none());
        assert!(RecordingProgress::preflight_failed(&error));
        if replace {
            assert!(
                error.to_string().contains("folder identity changed"),
                "{error}"
            );
            assert_eq!(tmp.path().join("original").read_dir().unwrap().count(), 0);
        } else {
            assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        }
        assert_eq!(parent.read_dir().unwrap().count(), 0);
    }
}

#[test]
fn cancelling_preview_after_encoder_lead_in_skips_the_second_reading() {
    let tmp = tempfile::tempdir().unwrap();
    let mut first = true;
    let mut session = RecordingSession::new(&tmp.path().join("clip"))
        .unwrap()
        .prepare_live(30, move |_| {
            assert!(std::mem::take(&mut first));
            Ok(u64::MAX)
        })
        .unwrap();
    session.header(HEADER).unwrap();
    session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
    drop(session);
    assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
}

#[test]
fn configured_interval_waits_for_idr_and_survives_an_interruption() {
    let tmp = tempfile::tempdir().unwrap();
    for close in [false, true] {
        let path = tmp
            .path()
            .join(if close { "closed" } else { "interrupted" });
        let (send, readings) = std::sync::mpsc::channel();
        let mut session = RecordingSession::segmented(&path, std::num::NonZeroU32::MIN)
            .unwrap()
            .prepare_live(36, move |_| {
                send.send(()).unwrap();
                Ok(StorageEstimate::for_mp4(RecordingMode::Hd30, 36).bytes)
            })
            .unwrap();
        session.header(HEADER).unwrap();
        let progress = session.progress();
        let mut audio = 0;
        for frame in 0..36 {
            let nal = if frame == 0 || frame == 32 {
                0x65
            } else {
                0x41
            };
            session
                .push(Video, frame * 1600, vec![0, 0, 1, nal, 1])
                .unwrap();
            while audio < (frame + 1) * 1600 {
                session.push(Audio, audio, vec![1, 2]).unwrap();
                audio += 1024;
            }
            if frame < 32 {
                assert!(!path.join("00001.mp4").exists());
            }
        }
        assert_eq!(readings.try_iter().count(), 2);
        assert!(path.join("00001.mp4").exists());
        if close {
            assert_eq!(session.finish(36).unwrap(), 2);
            assert_eq!(progress.completed_segments(), 2);
        } else {
            drop(session);
            assert_eq!(progress.completed_segments(), 1);
            let error = progress.failure(std::io::Error::other("device disconnected"));
            assert!(!RecordingProgress::preflight_failed(&error));
            let message = error.to_string();
            assert!(message.contains("device disconnected"));
            assert!(message.contains("Published MP4: 00001.mp4"));
            assert!(message.contains("00002.partial.mp4"));
            assert!(message.contains(&path.display().to_string()));
        }
        let file = std::fs::File::open(path.join("00001.mp4")).unwrap();
        let reader = mp4::read_mp4(file).unwrap();
        assert_eq!(reader.tracks()[&1].sample_count(), 32);
        assert_eq!(reader.tracks()[&2].sample_count(), 50);
        assert_eq!(path.join("00002.mp4").exists(), close);
        assert_eq!(path.join("00002.partial.mp4").exists(), !close);
    }
}

#[test]
fn single_clip_preserves_every_aac_packet_and_edits_only_presentation() {
    for leading in [0, 1, 896, 897, 1024, 2112, 8192] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("clip");
        let mut job =
            RecordingSession::single_clip(&path, RecordingProfile::Hd30, leading).unwrap();
        job.header(HEADER).unwrap();
        let packets = (leading + 3200u32).div_ceil(1024);
        for i in 0..packets {
            job.push(
                Audio,
                i64::from(i) * 1024 - i64::from(leading),
                vec![i as u8, 2],
            )
            .unwrap();
        }
        job.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        job.push(Video, 1600, vec![0, 0, 1, 0x41, 1]).unwrap();
        assert_eq!(job.finish(2).unwrap(), 1);
        let mut reader =
            mp4::read_mp4(std::fs::File::open(path.join("00001.mp4")).unwrap()).unwrap();
        assert_eq!(reader.moov.mvhd.duration, 3200);
        let sound = &reader.moov.traks[1];
        assert_eq!(sound.tkhd.duration, 3200);
        assert_eq!(sound.mdia.mdhd.duration, u64::from(packets) * 1024);
        let entries = &sound.edts.as_ref().unwrap().elst.as_ref().unwrap().entries;
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].media_time, u64::from(leading));
        assert_eq!(entries[0].segment_duration, 3200);
        assert_eq!(
            (entries[0].media_rate, entries[0].media_rate_fraction),
            (1, 0)
        );
        for i in 0..packets {
            let packet = reader.read_sample(2, i + 1).unwrap().unwrap();
            assert_eq!(packet.bytes.as_ref(), [i as u8, 2]);
            assert_eq!(packet.duration, 1024);
        }
    }
}

#[test]
fn single_clip_rejects_wrong_origin_gaps_and_incomplete_or_excess_tail() {
    let tmp = tempfile::tempdir().unwrap();
    let hd = RecordingProfile::Hd30;
    assert!(RecordingSession::single_clip(tmp.path(), hd, 8193).is_err());
    for ticks in [-3136, -2111, -1024, 0, i64::MAX] {
        let mut session = RecordingSession::single_clip(&tmp.path().join("bad"), hd, 2112).unwrap();
        assert!(session.push(Audio, ticks, vec![1]).is_err());
    }
    for n in [3, 5] {
        let path = tmp.path().join(format!("bad{n}"));
        let mut session = RecordingSession::single_clip(&path, hd, 2112).unwrap();
        session.header(HEADER).unwrap();
        session.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        for i in 0..n {
            session.push(Audio, i * 1024 - 2112, vec![1]).unwrap();
        }
        assert!(session.finish(1).is_err());
        assert!(!path.join("00001.mp4").exists());
    }
}

#[test]
fn rotated_edits_preserve_every_audible_sample_across_delayed_idrs() {
    for leading in [0u32, 1, 128, 129, 896, 1024, 2112, 8192] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("out");
        let mut job = RecordingSession::with_aac_edits(
            &path,
            RecordingProfile::Hd30,
            leading,
            std::num::NonZeroU32::MIN,
        )
        .unwrap();
        job.header(HEADER).unwrap();
        let mut next = 0u32;
        // The first cut is late, the second exact. The last file is one frame.
        for frame in 0..63 {
            let idr = matches!(frame, 0 | 32 | 62);
            job.push(
                Video,
                i64::from(frame) * 1600,
                vec![0, 0, 1, if idr { 0x65 } else { 0x41 }, 1],
            )
            .unwrap();
            let end = (frame + 1) * 1600 + leading;
            while next * 1024 < end {
                job.push(
                    Audio,
                    i64::from(next) * 1024 - i64::from(leading),
                    next.to_le_bytes().to_vec(),
                )
                .unwrap();
                next += 1;
            }
        }
        assert_eq!(job.finish(63).unwrap(), 3);
        let mut start = 0;
        for (index, frames) in [32u32, 30, 1].into_iter().enumerate() {
            let mut file = mp4::read_mp4(
                std::fs::File::open(path.join(format!("{:05}.mp4", index + 1))).unwrap(),
            )
            .unwrap();
            let end = start + frames * 1600;
            let first = if index == 0 {
                0
            } else {
                (start + leading).div_ceil(1024) - 3
            };
            let count = (end + leading).div_ceil(1024) - first;
            let duration = u64::from(frames) * 1600;
            assert_eq!(file.moov.mvhd.duration, duration);
            assert_eq!(file.tracks()[&1].sample_count(), frames);
            assert!(file.read_sample(1, 1).unwrap().unwrap().is_sync);
            assert_eq!(file.tracks()[&2].sample_count(), count);
            let audio = &file.moov.traks[1];
            assert_eq!(audio.tkhd.duration, duration);
            let entry = &audio.edts.as_ref().unwrap().elst.as_ref().unwrap().entries[0];
            assert_eq!(entry.segment_duration, duration);
            assert_eq!(entry.media_time, u64::from(start + leading - first * 1024));
            for i in 0..count {
                let packet = file.read_sample(2, i + 1).unwrap().unwrap();
                assert_eq!(packet.bytes.as_ref(), (first + i).to_le_bytes());
            }
            start = end;
        }
    }
}

#[test]
fn keyframe_requests_follow_input_slots_without_period_overflow() {
    let tmp = tempfile::tempdir().unwrap();
    for seconds in [1, 2, 300, u32::MAX / 30, u32::MAX] {
        let session = RecordingSession::segmented(
            &tmp.path().join("segments"),
            std::num::NonZeroU32::new(seconds).unwrap(),
        )
        .unwrap();
        assert!(session.keyframe_due(0));
        assert!(!session.keyframe_due(1));
        if let Some(period) = seconds.checked_mul(30) {
            assert!(!session.keyframe_due(period - 1));
            assert!(session.keyframe_due(period));
            assert!(!session.keyframe_due(period + 1));
            if let Some(next) = period.checked_mul(2) {
                assert!(session.keyframe_due(next));
            }
        } else {
            assert!(!session.keyframe_due(u32::MAX));
            assert!(!session.keyframe_due(seconds.wrapping_mul(30)));
        }
    }
}

#[test]
fn sixty_fps_preflight_rounds_up_after_counting_all_frames_and_both_containers() {
    let tmp = tempfile::tempdir().unwrap();
    for (mode, second, first) in [
        (RecordingMode::Hd60, 842600, 14044),
        (RecordingMode::FullHd60, 1819200, 30320),
    ] {
        assert_eq!(StorageEstimate::for_mp4(mode, 1).bytes, first);
        assert_eq!(StorageEstimate::for_mp4(mode, 60).bytes, second);
        let job = RecordingSession::diagnostic_for(&tmp.path().join(mode.name()), mode).unwrap();
        assert!(job.profile_30().is_err());
        let required = (second * 122).div_ceil(60) * 2;
        assert_eq!(
            job.preflight(122, |_| Ok(required - 1)).unwrap_err().kind(),
            std::io::ErrorKind::StorageFull
        );
        job.preflight(122, |_| Ok(required)).unwrap();
        assert!(StorageEstimate::for_mp4(mode, u32::MAX).bytes > required);
    }
}

#[test]
fn sixty_fps_rotates_at_one_second_and_rejects_a_thirty_fps_gap() {
    let tmp = tempfile::tempdir().unwrap();
    for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
        let path = tmp.path().join(mode.name());
        let mut job =
            RecordingSession::with_profile(&path, std::num::NonZeroU32::MIN, mode).unwrap();
        job.header(HEADER).unwrap();
        let mut audio = 0;
        for index in 0..120 {
            let idr = index % 60 == 0;
            assert_eq!(job.keyframe_due(index), idr);
            let pts = i64::from(index) * 800;
            job.push(Video, pts, vec![0, 0, 1, if idr { 0x65 } else { 0x41 }, 1])
                .unwrap();
            while audio < pts + 800 {
                job.push(Audio, audio, vec![1]).unwrap();
                audio += 1024;
            }
        }
        assert_eq!(job.finish(120).unwrap(), 2);
        for n in 1..=2 {
            let file = std::fs::File::open(path.join(format!("{n:05}.mp4"))).unwrap();
            let mp4 = mp4::read_mp4(file).unwrap();
            let track = &mp4.tracks()[&1];
            assert_eq!(track.sample_count(), 60);
            assert_eq!(track.duration(), std::time::Duration::from_secs(1));
            assert_eq!(usize::from(track.width()), mode.width());
        }
        let mut gap = RecordingSession::diagnostic_for(&path.join("gap"), mode).unwrap();
        gap.header(HEADER).unwrap();
        gap.push(Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        assert!(gap.push(Video, 1600, vec![0, 0, 1, 0x41, 1]).is_err());
        assert!(gap.finish(2).is_err());
    }
}

#[test]
fn final_idr_rotates_only_if_the_new_segment_has_audio() {
    // At 7 seconds the preceding AAC packet spans the entire next
    // 800-tick picture. A late IDR at 63 frames can end exactly on it.
    for (cut, tail, split) in [
        (60, 1, true),
        (63, 1, false),
        (63, 2, true),
        (420, 1, false),
        (420, 2, true),
    ] {
        for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            let tmp = tempfile::tempdir().unwrap();
            let path = tmp.path().join(mode.name());
            let mut job =
                RecordingSession::with_profile(&path, std::num::NonZeroU32::MIN, mode).unwrap();
            job.header(HEADER).unwrap();
            let mut audio = 0;
            let frames = cut + tail;
            for index in 0..frames {
                let idr = index == 0 || index == cut;
                let pts = i64::from(index) * 800;
                job.push(Video, pts, vec![0, 0, 1, if idr { 0x65 } else { 0x41 }, 1])
                    .unwrap();
                while audio < pts + 800 {
                    job.push(Audio, audio, vec![1]).unwrap();
                    audio += 1024;
                }
            }
            let count = 1 + u32::from(split);
            assert_eq!(job.finish(frames).unwrap(), count);
            assert_eq!(path.read_dir().unwrap().count(), count as usize);
            let mut totals = [0, 0];
            for n in 1..=count {
                let file = std::fs::File::open(path.join(format!("{n:05}.mp4"))).unwrap();
                let mp4 = mp4::read_mp4(file).unwrap();
                for (index, track) in [1, 2].into_iter().enumerate() {
                    let samples = mp4.tracks()[&track].sample_count();
                    assert!(samples > 0);
                    totals[index] += samples;
                }
            }
            assert_eq!(totals, [frames, (frames * 800).div_ceil(1024)]);
        }
    }
}
