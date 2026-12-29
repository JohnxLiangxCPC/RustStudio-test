//! Device-free comparison of the recorder mix before and after activity changes.
//! Keep this harness usable with revisions that only have aggregate counters.
use super::Levels;
use std::hint::black_box;
use studio_core::audio::{ClockedInput, FRAMES};
use studio_media::{SAMPLE_RATE, Stereo};

const PACKET: usize = 512;

fn exercise(mode: &str, blocks: u64, verify: bool) -> u64 {
    let enabled = match mode {
        "stereo" => [true, true],
        "left" => [true, false],
        "right" => [false, true],
        "silent" => [false, false],
        _ => panic!("unknown activity mode"),
    };
    let packets: [[Stereo; PACKET]; 2] = std::array::from_fn(|input| {
        std::array::from_fn(|i| {
            let n = ((i * 139 + input * 37) % 509) as f32;
            [
                if enabled[0] { (n - 254.0) / 256.0 } else { 0.0 },
                if enabled[1] { (239.0 - n) / 288.0 } else { 0.0 },
            ]
        })
    });
    let mut buffers = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    levels.control.set_volume([65, 85]);
    let mut next = 0;
    let mut checksum = 1_u64;
    for block in 0..blocks {
        let first = block * FRAMES as u64;
        while next < first + u64::from(SAMPLE_RATE) / 20 {
            for (buffer, packet) in buffers.iter_mut().zip(&packets) {
                buffer.push(next, black_box(packet), false).unwrap();
            }
            next += PACKET as u64;
        }
        let mix = levels.add(&mut buffers, first).unwrap();
        black_box(&mix);
        black_box(&levels.activity);
        if verify {
            for sample in mix.as_flattened() {
                checksum = checksum
                    .wrapping_mul(31)
                    .wrapping_add(u64::from(sample.to_bits()));
            }
        }
    }
    assert_eq!(levels.received, [blocks * FRAMES as u64; 2]);
    for input in levels.activity {
        let silent = if mode == "silent" { blocks } else { 0 };
        assert_eq!(input.silent_blocks, silent);
        assert_eq!(input.signal_blocks, blocks - silent);
        assert_eq!(input.muted_blocks, 0);
    }
    if verify { checksum } else { 0 }
}

#[test]
fn activity_patterns_are_distinct() {
    let checksums = ["stereo", "left", "right", "silent"].map(|mode| exercise(mode, 17, true));
    for (i, value) in checksums.iter().enumerate() {
        assert_ne!(*value, 0);
        assert!(!checksums[..i].contains(value));
    }
}

#[test]
#[ignore = "offline CPU comparison via benches/audio_path.py --activity"]
fn measure() {
    let mode = std::env::var("RUSTSTUDIO_ACTIVITY_CASE").unwrap_or_else(|_| "stereo".into());
    let verify = std::env::var_os("RUSTSTUDIO_ACTIVITY_VERIFY").is_some();
    let checksum = exercise(&mode, 6000, verify);
    println!("activity {mode} 6000 blocks checksum {checksum}");
}
