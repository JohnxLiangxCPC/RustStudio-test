use std::{cell::Cell, num::NonZeroU32, rc::Rc};
use studio_media::{codec::*, frame::*};

fn rate(value: u32) -> NonZeroU32 {
    NonZeroU32::new(value).unwrap()
}

fn time(ticks: i64, hz: u32) -> Timestamp {
    Timestamp {
        ticks,
        ticks_per_second: rate(hz),
    }
}

#[test]
fn signed_clock_conversion_uses_absolute_ticks_and_checks_overflow() {
    assert_eq!(
        time(-1024, 48000).rescale(rate(1000)),
        Some(time(-22, 1000))
    );
    assert_eq!(
        time(60 * 60 * 8 * 60, 60).rescale(rate(48000)),
        Some(time(1_382_400_000, 48000))
    );
    assert_eq!(time(i64::MAX, 1).rescale(rate(2)), None);
}

#[test]
fn device_and_generation_guard_a_thread_local_lease() {
    struct LocalLease(Rc<Cell<u32>>);
    impl Drop for LocalLease {
        fn drop(&mut self) {
            self.0.set(self.0.get() + 1);
        }
    }
    let returned = Rc::new(Cell::new(0));
    let pool = PoolId {
        device: 3,
        generation: 1,
    };
    let format = VideoFormat {
        width: rate(1920),
        height: rate(1080),
        pixels: PixelFormat::Nv12,
        color: ColorSpace::Rec709Limited,
    };
    let frame = VideoFrame::new(
        pool,
        LocalLease(returned.clone()),
        format,
        time(0, 30),
        rate(1),
    );
    assert!(frame.lease_for(pool).is_some());
    assert!(frame.lease_for(PoolId { device: 4, ..pool }).is_none());
    assert!(
        frame
            .lease_for(PoolId {
                generation: 2,
                ..pool
            })
            .is_none()
    );
    assert_eq!(returned.get(), 0);
    drop(frame);
    assert_eq!(returned.get(), 1);
}

#[test]
fn borrowed_pcm_contains_complete_frames() {
    let pcm = [1.0, -1.0, 0.0, 0.0];
    let block = AudioBlock::new(0, time(0, 48000), rate(48000), Layout::Stereo, &pcm).unwrap();
    assert_eq!(block.frames(), 2);
    assert!(std::ptr::eq(block.samples(), &pcm[..]));
    assert!(AudioBlock::new(0, time(0, 48000), rate(48000), Layout::Stereo, &pcm[..3]).is_none());
}

#[test]
fn surround_requires_complete_interleaved_frames() {
    let data = [0.0; 16];
    for (layout, channels) in [(Layout::Surround51, 6), (Layout::Surround71, 8)] {
        assert_eq!(layout.channels(), channels);
        for length in 0..=data.len() {
            let samples = &data[..length];
            let input = AudioBlock::new(17, time(17, 44100), rate(44100), layout, samples);
            if length > 0 && length.is_multiple_of(channels) {
                let input = input.unwrap();
                assert_eq!(input.layout(), layout);
                assert_eq!(input.frames(), length / channels);
                assert!(std::ptr::eq(input.samples(), samples));
            } else {
                assert!(input.is_none());
            }
        }
    }
}

#[test]
fn packet_fan_out_does_not_copy_media_bytes() {
    let data = vec![1, 2, 3];
    let original = data.as_ptr();
    let packet = EncodedPacket {
        stream_id: 1,
        track: Track::Video,
        pts: time(3, 30),
        dts_ticks: 2,
        duration: rate(1),
        keyframe: true,
        config_version: 4,
        payload: data.into(),
    };
    let second = packet.clone();
    assert_eq!(packet.payload.as_ptr(), original);
    assert_eq!(second.payload.as_ptr(), original);
    drop(packet);
    assert_eq!(&*second.payload, &[1, 2, 3]);
}
