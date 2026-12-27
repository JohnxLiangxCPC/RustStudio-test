//! Contracts for configured encoders and sinks. Backends own native sessions.

use crate::frame::{AudioBlock, Timestamp, VideoFrame};
use bytes::Bytes;
use std::num::NonZeroU32;

/// Nominal AAC-LC targets used for storage checks before encoding starts.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum AacBitrate {
    #[default]
    Kbps128,
    Kbps192,
}

impl AacBitrate {
    pub const fn bps(self) -> u32 {
        match self {
            Self::Kbps128 => 128_000,
            Self::Kbps192 => 192_000,
        }
    }
}

/// Fixed 30 fps software recording modes. Both use 48 kHz stereo AAC.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum RecordingProfile {
    #[default]
    Hd30,
    FullHd30,
}

impl RecordingProfile {
    pub const fn mode(self) -> RecordingMode {
        match self {
            Self::Hd30 => RecordingMode::Hd30,
            Self::FullHd30 => RecordingMode::FullHd30,
        }
    }

    pub const fn width(self) -> usize {
        self.mode().width()
    }

    pub const fn height(self) -> usize {
        self.mode().height()
    }

    pub const fn video_bps(self) -> u32 {
        self.mode().video_bps()
    }

    pub const fn nv12_bytes(self) -> usize {
        self.mode().nv12_bytes()
    }

    pub const fn name(self) -> &'static str {
        self.mode().name()
    }
}

/// H.264 modes for rate-aware encoders. Capture paths with a fixed 1600-sample
/// audio block still take the narrower 30 fps RecordingProfile.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum RecordingMode {
    #[default]
    Hd30,
    Hd60,
    FullHd30,
    FullHd60,
}

impl From<RecordingProfile> for RecordingMode {
    fn from(profile: RecordingProfile) -> Self {
        profile.mode()
    }
}

impl RecordingMode {
    pub const ALL: [Self; 4] = [Self::Hd30, Self::Hd60, Self::FullHd30, Self::FullHd60];

    pub const fn fps(self) -> u32 {
        match self {
            Self::Hd30 | Self::FullHd30 => 30,
            Self::Hd60 | Self::FullHd60 => 60,
        }
    }

    pub const fn ticks_per_frame(self) -> u32 {
        crate::SAMPLE_RATE / self.fps()
    }

    pub const fn width(self) -> usize {
        match self {
            Self::Hd30 | Self::Hd60 => 1280,
            Self::FullHd30 | Self::FullHd60 => 1920,
        }
    }

    pub const fn height(self) -> usize {
        match self {
            Self::Hd30 | Self::Hd60 => 720,
            Self::FullHd30 | Self::FullHd60 => 1080,
        }
    }

    pub const fn video_bps(self) -> u32 {
        match self {
            Self::Hd30 => 4_000_000,
            Self::Hd60 => 6_000_000,
            Self::FullHd30 => 8_000_000,
            Self::FullHd60 => 12_000_000,
        }
    }

    pub const fn nv12_bytes(self) -> usize {
        self.width() * self.height() * 3 / 2
    }

    pub const fn name(self) -> &'static str {
        match self {
            Self::Hd30 => "720p30",
            Self::Hd60 => "720p60",
            Self::FullHd30 => "1080p30",
            Self::FullHd60 => "1080p60",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Track {
    Video,
    Audio,
}

/// Clone the metadata when routing to multiple sinks, share compressed bytes.
#[derive(Clone, Debug)]
pub struct EncodedPacket {
    pub stream_id: u32,
    pub track: Track,
    pub pts: Timestamp,
    /// Decode timestamp and duration use the PTS time base.
    pub dts_ticks: i64,
    pub duration: NonZeroU32,
    pub keyframe: bool,
    pub config_version: u32,
    pub payload: Bytes,
}

pub enum EncoderOutput {
    Packet(EncodedPacket),
    Pending,
    Drained,
}

pub trait Encoder {
    type Error;

    /// Stop accepting input. Continue polling until Drained.
    fn begin_drain(&mut self) -> Result<(), Self::Error>;
    fn poll_output(&mut self) -> Result<EncoderOutput, Self::Error>;
}

pub trait VideoEncoder<Lease>: Encoder {
    /// Ownership passes to the encoder until it is safe to reuse the texture.
    fn submit(&mut self, frame: VideoFrame<Lease>) -> Result<(), Self::Error>;
    fn request_keyframe(&mut self) -> Result<(), Self::Error>;
}

pub trait AudioEncoder: Encoder {
    /// Consume or copy the borrowed samples before returning.
    fn submit(&mut self, block: AudioBlock<'_>) -> Result<(), Self::Error>;
}

/// An open output, owned by its own worker. Finish consumes the sink so a
/// successful trailer cannot be reported twice.
pub trait PacketSink {
    type Error;

    fn write(&mut self, packet: &EncodedPacket) -> Result<(), Self::Error>;
    fn finish(self) -> Result<(), Self::Error>;
}
