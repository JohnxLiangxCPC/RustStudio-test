use std::num::NonZeroUsize;
use studio_core::router::{Delivery::*, Router};
use studio_media::{
    codec::{EncodedPacket, Track},
    frame::Timestamp,
};

fn video(index: i64, keyframe: bool) -> EncodedPacket {
    EncodedPacket {
        stream_id: 1,
        track: Track::Video,
        pts: Timestamp {
            ticks: index,
            ticks_per_second: 2.try_into().unwrap(),
        },
        dts_ticks: index,
        duration: 1.try_into().unwrap(),
        keyframe,
        config_version: 1,
        payload: vec![0, 1, 2].into(),
    }
}

#[test]
fn stalled_stream_waits_for_video_keyframe_while_recording_continues() {
    let mut router = Router::new(NonZeroUsize::new(128), NonZeroUsize::new(128));
    for i in 0..3 {
        let packet = video(i, i == 0);
        let result = router.distribute(&packet);
        assert_eq!(result.recording, Some(Queued));
        assert_eq!(
            result.stream,
            Some(if i == 2 { WaitingForKeyframe } else { Queued })
        );
        assert_eq!(router.pop_recording().unwrap().pts.ticks, i);
    }
    assert!(router.pop_stream().is_none());
    let audio = EncodedPacket {
        track: Track::Audio,
        ..video(3, true)
    };
    assert_eq!(router.distribute(&audio).stream, Some(WaitingForKeyframe));
    assert_eq!(
        router.distribute(&video(4, false)).stream,
        Some(WaitingForKeyframe)
    );
    assert_eq!(router.distribute(&video(5, true)).stream, Some(StreamReset));
    assert_eq!(router.pop_stream().unwrap().pts.ticks, 5);
}

#[test]
fn recording_overflow_is_terminal_and_preserves_drainable_packets() {
    let mut router = Router::new(NonZeroUsize::new(3), NonZeroUsize::new(128));
    let first = video(0, true);
    assert_eq!(router.distribute(&first).recording, Some(Queued));
    assert_eq!(
        router.pop_stream().unwrap().payload.as_ptr(),
        first.payload.as_ptr()
    );
    let result = router.distribute(&video(1, false));
    assert_eq!(result.recording, Some(RecordingFull));
    assert_eq!(result.stream, Some(Queued));
    assert_eq!(
        router.pop_recording().unwrap().payload.as_ptr(),
        first.payload.as_ptr()
    );
    assert_eq!(
        router.distribute(&video(2, true)).recording,
        Some(RecordingFull)
    );
    assert!(router.pop_recording().is_none());
}

#[test]
fn concurrent_tracks_get_separate_time_budgets_and_share_byte_cap() {
    let mut router = Router::new(NonZeroUsize::new(128), None);
    for i in 0..4 {
        for track in [Track::Video, Track::Audio] {
            let result = router.distribute(&EncodedPacket {
                track,
                ..video(i, true)
            });
            assert_eq!(result.recording, Some(Queued));
            assert_eq!(result.stream, None);
        }
    }
    assert_eq!(
        router.distribute(&video(4, true)).recording,
        Some(RecordingFull)
    );
}

#[test]
fn oversized_keyframe_cannot_bypass_stream_byte_limit() {
    let mut router = Router::new(None, NonZeroUsize::new(2));
    assert_eq!(
        router.distribute(&video(0, true)).stream,
        Some(WaitingForKeyframe)
    );
    assert!(router.pop_stream().is_none());
}

#[test]
fn full_second_at_thirty_fps_fits_stream_queue() {
    let mut router = Router::new(None, NonZeroUsize::new(256));
    for i in 0..31 {
        let mut packet = video(i, i == 0);
        packet.pts.ticks_per_second = 30.try_into().unwrap();
        let delivery = router.distribute(&packet).stream;
        assert_eq!(
            delivery,
            Some(if i < 30 { Queued } else { WaitingForKeyframe })
        );
    }
}
