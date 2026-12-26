//! Only synthesize the short AAC neighborhoods containing a pulse. Between
//! markers repeat a silent block and a black IDR-led one-second GOP.
use super::{aac_packets, encode, gop};
use std::{collections::BTreeMap, ffi::OsString, io};

pub(super) struct Signal {
    flashes: Vec<u32>,
    pictures: Vec<Vec<u8>>,
    audio: BTreeMap<i64, Vec<u8>>,
    silence: Vec<u8>,
}

fn schedule(seconds: u32, initial_ms: i64, final_ms: i64) -> io::Result<Vec<(u32, i64)>> {
    if !(12..=28800).contains(&seconds)
        || !(-200..=200).contains(&initial_ms)
        || !(-200..=200).contains(&final_ms)
    {
        return Err(io::Error::other(
            "expected 12..28800 seconds and offsets within ±200 ms",
        ));
    }
    let end = seconds - 5;
    let mut events = Vec::new();
    for second in (5..end).step_by(300).chain([end]) {
        let delta = (final_ms - initial_ms) * 48 * i64::from(second - 5);
        let offset = initial_ms * 48 + delta / i64::from(end - 5);
        events.push((second, i64::from(second) * 48000 + offset));
    }
    Ok(events)
}

impl Signal {
    pub(super) fn new(seconds: u32, args: &[OsString], leading: u32) -> io::Result<Self> {
        let offset = |i: usize| args.get(i)?.to_str()?.parse::<i64>().ok();
        let (Some(start), Some(end)) = (offset(0), offset(1)) else {
            return Err(io::Error::other("expected initial and final offsets in ms"));
        };
        let events = schedule(seconds, start, end)?;
        let mut audio = BTreeMap::new();
        let mut silence = Vec::new();
        for &(_, presentation) in &events {
            let tick = presentation + i64::from(leading);
            let phase = tick % 1024;
            let onset = 3 * 1024 + phase;
            let source = format!(
                "aevalsrc='if(between(n,{onset},{}),if(lt(mod(n-{onset},48),24),0.25,-0.25),0)':s=48000:d=1",
                onset + 479
            );
            let data = encode(
                &source,
                "-af pan=stereo|c0=c0|c1=c0 -c:a aac -b:a 128k -f adts",
            )?;
            let packets = aac_packets(&data)?;
            if packets.len() < 17 {
                return Err(io::Error::other("short AAC signal"));
            }
            // FFmpeg AAC adds one 1024-sample priming packet. The pulse
            // begins in packet four. Preserve overlap on both sides.
            for (i, packet) in packets[2..8].iter().enumerate() {
                audio.insert(tick - phase + (i as i64 - 2) * 1024, packet.to_vec());
            }
            silence = packets[16].to_vec();
        }
        Ok(Self {
            flashes: events.into_iter().map(|(second, _)| second).collect(),
            pictures: gop(
                "color=c=black:s=1920x1080:r=30:d=1,drawbox=color=white:t=fill:enable='lt(n,2)'",
            )?,
            audio,
            silence,
        })
    }

    pub(super) fn picture<'a>(&'a self, index: u32, black: &'a [u8]) -> &'a [u8] {
        if self.flashes.binary_search(&(index / 30)).is_ok() {
            &self.pictures[(index % 30) as usize]
        } else {
            black
        }
    }

    pub(super) fn packet(&self, pts: i64) -> &[u8] {
        self.audio.get(&pts).unwrap_or(&self.silence)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn schedule_uses_signed_ticks_and_a_final_partial_interval() {
        let events = schedule(7200, -80, 50).unwrap();
        assert_eq!(events.len(), 25);
        assert_eq!(events[0], (5, 5 * 48000 - 3840));
        assert_eq!(events[24], (7195, 7195 * 48000 + 2400));
        assert_eq!(schedule(310, 0, 0).unwrap().len(), 2);
        assert_eq!(schedule(311, 0, 0).unwrap().len(), 3);
        assert!(schedule(11, 0, 0).is_err());
        assert!(schedule(12, -201, 0).is_err());
        assert!(schedule(12, 0, 201).is_err());
    }
}
