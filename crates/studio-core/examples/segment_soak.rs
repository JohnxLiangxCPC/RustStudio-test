//! Replay short GOPs and AAC blocks on a long offline timeline. Default to a
//! steady tone, or use --sync for sparse flashes and timed stereo pulses.
#[path = "segment_soak/sync.rs"]
mod sync;
use std::{env, io, num::NonZeroU32, path::Path, process::Command};
use studio_core::recording::{RecordingProfile, RecordingSession};
use studio_media::codec::Track;

fn encode(source: &str, args: &str) -> io::Result<Vec<u8>> {
    let output = Command::new("ffmpeg")
        .args([
            "-nostdin", "-v", "error", "-xerror", "-f", "lavfi", "-i", source,
        ])
        .args(args.split_ascii_whitespace())
        .arg("pipe:1")
        .output()?;
    if !output.status.success() {
        return Err(io::Error::other(
            String::from_utf8_lossy(&output.stderr).into_owned(),
        ));
    }
    Ok(output.stdout)
}

fn gop(source: &str) -> io::Result<Vec<Vec<u8>>> {
    let data = encode(
        source,
        "-c:v libx264 -preset ultrafast -g 30 -bf 0 -sc_threshold 0 -x264-params aud=1 -f h264",
    )?;
    let starts: Vec<_> = data
        .windows(5)
        .enumerate()
        .filter_map(|(i, header)| (header == [0, 0, 0, 1, 9]).then_some(i))
        .chain([data.len()])
        .collect();
    if starts.len() != 31 || starts[0] != 0 {
        return Err(io::Error::other("expected 30 AVC access units"));
    }
    Ok(starts
        .windows(2)
        .map(|range| data[range[0]..range[1]].to_vec())
        .collect())
}

fn tone() -> io::Result<Vec<u8>> {
    // Each 1024-sample AAC block covers exactly 16 cycles. Repeat an
    // interior block to avoid the encoder's priming and final padding.
    let data = encode(
        "sine=frequency=750:sample_rate=48000:duration=1",
        "-ac 2 -c:a aac -b:a 128k -f adts",
    )?;
    aac_packets(&data)?
        .get(16)
        .map(|p| p.to_vec())
        .ok_or_else(|| io::Error::other("missing AAC tone"))
}

fn aac_packets(mut rest: &[u8]) -> io::Result<Vec<&[u8]>> {
    let mut packets = Vec::new();
    while !rest.is_empty() {
        if rest.len() < 7 || rest[..2] != [0xff, 0xf1] {
            return Err(io::Error::other("incomplete AAC-LC frame"));
        }
        let size = ((u32::from_be_bytes(rest[3..7].try_into().unwrap()) >> 13) & 0x1fff) as usize;
        if size <= 7 || size > rest.len() {
            return Err(io::Error::other("incomplete AAC-LC frame"));
        }
        packets.push(&rest[7..size]);
        rest = &rest[size..];
    }
    Ok(packets)
}

fn main() -> io::Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let parse = |i: usize| args.get(i)?.to_str()?.parse::<NonZeroU32>().ok();
    let frames = parse(1).and_then(|n| n.get().checked_mul(30));
    let (Some(frames), Some(interval), 3 | 6) = (frames, parse(2), args.len()) else {
        return Err(io::Error::other(
            "usage: segment_soak NEW_DIRECTORY SECONDS SEGMENT_SECONDS [--sync|--sync-edited|--sync-windows|--sync-linux|--sync-linux-edited START_MS END_MS]",
        ));
    };
    // Apple and Windows edits remove coded priming. The Linux black frame and
    // matching silence remain present in the playback timeline.
    let (priming, black_frames) = match &args[3..] {
        [] => (None, 0),
        [flag, ..] if flag == "--sync" => (None, 0),
        [flag, ..] if flag == "--sync-edited" => (Some(2112), 0),
        [flag, ..] if flag == "--sync-windows" => (Some(1024), 0),
        [flag, ..] if flag == "--sync-linux" => (None, 1),
        [flag, ..] if flag == "--sync-linux-edited" => (Some(0), 1),
        _ => return Err(io::Error::other("unknown sync mode")),
    };
    let leading = priming.unwrap_or_default();
    let signal = if args.len() == 6 {
        Some(sync::Signal::new(
            frames / 30,
            &args[4..],
            leading + black_frames * 1600,
        )?)
    } else {
        None
    };
    let pictures = gop(if signal.is_some() {
        "color=c=black:s=1920x1080:r=30:d=1"
    } else {
        "color=c=black:s=1920x1080:r=30:d=1,drawbox=x=40:y=40:w=96:h=96:color=white:t=fill:enable='eq(n,0)'"
    })?;
    let aac = if signal.is_none() {
        tone()?
    } else {
        Vec::new()
    };
    let path = Path::new(&args[0]);
    let profile = RecordingProfile::FullHd30;
    let mut session = match priming {
        Some(ticks) => RecordingSession::with_aac_edits(path, profile, ticks, interval)?,
        None => RecordingSession::with_profile(path, interval, profile)?,
    };
    let mut audio = -i64::from(leading);
    let frames = frames + black_frames;
    for index in 0..frames {
        let source = index.saturating_sub(black_frames);
        let image = &pictures[(source % 30) as usize];
        let video = i64::from(index) * 1600;
        let picture = signal
            .as_ref()
            .map_or(image.as_slice(), |s| s.picture(source, image));
        session.push(Track::Video, video, picture.to_vec())?;
        while audio < video + 1600 {
            let packet = signal
                .as_ref()
                .map_or(aac.as_slice(), |s| s.packet(audio + i64::from(leading)));
            session.push(Track::Audio, audio, packet.to_vec())?;
            audio += 1024;
        }
    }
    let segments = session.finish(frames)?;
    println!(
        "Offline 1080p30 frames={frames} audio_packets={} segments={segments}",
        (audio + i64::from(leading)) / 1024
    );
    Ok(())
}
