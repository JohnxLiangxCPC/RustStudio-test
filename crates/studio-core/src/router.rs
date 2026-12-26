//! Single-owner packet distributor. Dispatch removed packets to separate
//! workers, never perform file or network I/O on the distributor.

use std::{collections::VecDeque, num::NonZeroUsize};
use studio_media::codec::{EncodedPacket, Track};

#[derive(Debug, PartialEq, Eq)]
pub enum Delivery {
    Queued,
    /// The recording worker must drain its existing queue and report failure.
    RecordingFull,
    /// Request a new IDR. Audio and dependent frames are skipped until then.
    WaitingForKeyframe,
    /// A new IDR replaced a stalled stream backlog.
    StreamReset,
}

#[derive(Default)]
struct Queue {
    packets: VecDeque<EncodedPacket>,
    bytes: usize,
    // Keep audio and video durations separate. They run concurrently.
    duration_ns: [u64; 2],
}

fn duration_ns(packet: &EncodedPacket) -> u64 {
    let ticks = u64::from(packet.duration.get());
    // Truncate sub-nanoseconds so 30 packets at 30 fps fit a one-second queue.
    (ticks * 1_000_000_000 / u64::from(packet.pts.ticks_per_second.get())).max(1)
}

impl Queue {
    fn push(&mut self, packet: &EncodedPacket, byte_limit: usize, ns_limit: u64) -> bool {
        let total = &mut self.duration_ns[packet.track as usize];
        let duration = duration_ns(packet);
        if packet.payload.is_empty()
            || packet.payload.len() > byte_limit - self.bytes
            || duration > ns_limit - *total
        {
            return false;
        }
        *total += duration;
        self.bytes += packet.payload.len();
        self.packets.push_back(packet.clone());
        true
    }

    fn pop(&mut self) -> Option<EncodedPacket> {
        let packet = self.packets.pop_front()?;
        self.duration_ns[packet.track as usize] -= duration_ns(&packet);
        self.bytes -= packet.payload.len();
        Some(packet)
    }
}

struct Destination {
    queue: Queue,
    max_bytes: NonZeroUsize,
    stalled: bool,
}

impl Destination {
    fn new(max_bytes: NonZeroUsize) -> Self {
        Self {
            queue: Queue::default(),
            max_bytes,
            stalled: false,
        }
    }

    fn record(&mut self, packet: &EncodedPacket) -> Delivery {
        if self.stalled || !self.queue.push(packet, self.max_bytes.get(), 2_000_000_000) {
            self.stalled = true;
            return Delivery::RecordingFull;
        }
        Delivery::Queued
    }

    fn stream(&mut self, packet: &EncodedPacket) -> Delivery {
        let random_access = packet.track == Track::Video && packet.keyframe;
        if self.stalled && !random_access {
            return Delivery::WaitingForKeyframe;
        }
        if !self.stalled && self.queue.push(packet, self.max_bytes.get(), 1_000_000_000) {
            return Delivery::Queued;
        }
        self.queue = Queue::default();
        if random_access && self.queue.push(packet, self.max_bytes.get(), 1_000_000_000) {
            self.stalled = false;
            Delivery::StreamReset
        } else {
            self.stalled = true;
            Delivery::WaitingForKeyframe
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
#[must_use = "handle recording overload and stream recovery independently"]
pub struct Dispatch {
    pub recording: Option<Delivery>,
    pub stream: Option<Delivery>,
}

/// One router per shared encoder group. An absent byte budget disables that output.
pub struct Router {
    recording: Option<Destination>,
    stream: Option<Destination>,
}

impl Router {
    pub fn new(recording_bytes: Option<NonZeroUsize>, stream_bytes: Option<NonZeroUsize>) -> Self {
        Self {
            recording: recording_bytes.map(Destination::new),
            stream: stream_bytes.map(Destination::new),
        }
    }

    pub fn distribute(&mut self, packet: &EncodedPacket) -> Dispatch {
        Dispatch {
            recording: self.recording.as_mut().map(|d| d.record(packet)),
            stream: self.stream.as_mut().map(|d| d.stream(packet)),
        }
    }

    pub fn pop_recording(&mut self) -> Option<EncodedPacket> {
        self.recording.as_mut()?.queue.pop()
    }

    pub fn pop_stream(&mut self) -> Option<EncodedPacket> {
        self.stream.as_mut()?.queue.pop()
    }
}
