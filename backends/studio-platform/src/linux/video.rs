//! Inspect metadata or explicitly convert a frame while its PipeWire lease is live.
mod feed;
mod measure;
#[cfg(feature = "linux-codecs")]
pub use feed::ENCODER_QUEUE_CAPACITY;
pub use feed::{
    FeedStats, LeaseTiming, ReadyTiming, ReceiptGap, SoftwareFeed, with_layout_feed,
    with_profile_feed, with_software_feed, with_timed_layout_feed,
};
pub use measure::{ConversionStats, VideoReport, measure_software};

use super::Selection;
use crate::{
    Yuv420Layout,
    nv12::{self, Packed},
};
use pipewire as pw;
use pw::{
    properties::properties,
    spa::{
        self,
        buffer::{
            ChunkFlags, Data, DataType,
            meta::{MetaHeader, MetaHeaderFlags, Metadata},
        },
        param::{
            ParamType,
            format::{FormatProperties as Key, MediaSubtype, MediaType},
            video::{VideoFormat as Format, VideoInfoRaw},
        },
        pod::{Pod, Property, Value, object, property, serialize::PodSerializer},
        utils::{Direction, Fraction, Id, Rectangle, SpaTypes},
    },
    stream::{StreamFlags, StreamState},
};
use std::{
    cell::{Cell, OnceCell},
    io::{self, Cursor},
    num::NonZeroU32,
    os::fd::BorrowedFd,
    rc::Rc,
    time::{Duration, Instant},
};
use studio_media::codec::RecordingMode;
use studio_media::frame::Timestamp;

const MAX_EDGE: u32 = 8192;

#[derive(Debug, Clone, Copy)]
pub struct FrameInfo {
    /// Local receipt after layout validation, before software conversion.
    pub received: Instant,
    pub width: u32,
    pub height: u32,
    pub format: Format,
    pub stride: u32,
    pub timing: Option<FrameTiming>,
}

/// Optional SPA header data, copied before returning the buffer to the producer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameTiming {
    pub pts: Option<Timestamp>,
    pub sequence: u64,
    pub discontinuity: bool,
}

fn timing(pts: i64, sequence: u64, flags: MetaHeaderFlags) -> Option<FrameTiming> {
    if flags.intersects(MetaHeaderFlags::GAP | MetaHeaderFlags::CORRUPTED) {
        return None;
    }
    Some(FrameTiming {
        pts: (pts != spa::sys::SPA_TIME_INVALID).then_some(Timestamp {
            ticks: pts,
            ticks_per_second: NonZeroU32::new(1_000_000_000).unwrap(),
        }),
        sequence,
        discontinuity: flags.contains(MetaHeaderFlags::DISCONT),
    })
}

fn header_request() -> io::Result<Vec<u8>> {
    let header = object!(
        SpaTypes::ObjectParamMeta,
        ParamType::Meta,
        Property::new(
            spa::sys::SPA_PARAM_META_type,
            Value::Id(Id(MetaHeader::META_TYPE))
        ),
        Property::new(
            spa::sys::SPA_PARAM_META_size,
            Value::Int(size_of::<MetaHeader>() as i32)
        ),
    );
    PodSerializer::serialize(Cursor::new(Vec::new()), &Value::Object(header))
        .map(|(cursor, _)| cursor.into_inner())
        .map_err(|_| invalid("cannot serialize PipeWire metadata request"))
}

fn pool_preference(mode: RecordingMode, size: Rectangle) -> Option<i32> {
    let (width, height) = (mode.width() as u32, mode.height() as u32);
    // At 30 fps only request extra headroom when scaling up inside the
    // source lease. Otherwise leave the producer's native pool alone.
    match mode.fps() {
        30 if size.width < width && size.height < height => Some(3),
        60 if size.width <= width && size.height <= height => Some(6),
        _ => None,
    }
}

fn stream_requests(preferred: Option<RecordingMode>, size: Rectangle) -> io::Result<Vec<Vec<u8>>> {
    let mut params = vec![header_request()?];
    if let Some(default) = preferred.and_then(|mode| pool_preference(mode, size)) {
        use spa::{
            pod::ChoiceValue,
            utils::{Choice, ChoiceEnum, ChoiceFlags},
        };
        // Aim for 100 ms at the requested rate. Keep a flexible second
        // choice for producers that require their own fixed pool size.
        for count in [
            Value::Int(default),
            Value::Choice(ChoiceValue::Int(Choice(
                ChoiceFlags::empty(),
                ChoiceEnum::Range {
                    default,
                    min: 1,
                    max: i32::MAX,
                },
            ))),
        ] {
            let buffers = object!(
                SpaTypes::ObjectParamBuffers,
                ParamType::Buffers,
                Property::new(spa::sys::SPA_PARAM_BUFFERS_buffers, count),
            );
            params.push(
                PodSerializer::serialize(Cursor::new(Vec::new()), &Value::Object(buffers))
                    .map(|(cursor, _)| cursor.into_inner())
                    .map_err(|_| invalid("cannot serialize PipeWire buffer request"))?,
            );
        }
    }
    Ok(params)
}

fn invalid(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

fn offer(preferred: Option<RecordingMode>) -> io::Result<Vec<u8>> {
    let size = match preferred {
        Some(profile) => Property::new(
            Key::VideoSize.as_raw(),
            Value::Rectangle(Rectangle {
                width: profile.width() as u32,
                height: profile.height() as u32,
            }),
        ),
        None => property!(
            Key::VideoSize,
            Choice,
            Range,
            Rectangle,
            Rectangle {
                width: 1280,
                height: 720
            },
            Rectangle {
                width: 1,
                height: 1
            },
            Rectangle {
                width: MAX_EDGE,
                height: MAX_EDGE
            }
        ),
    };
    let rate = match preferred {
        Some(mode) => Property::new(
            Key::VideoFramerate.as_raw(),
            Value::Fraction(Fraction {
                num: mode.fps(),
                denom: 1,
            }),
        ),
        None => property!(
            Key::VideoFramerate,
            Choice,
            Range,
            Fraction,
            Fraction { num: 30, denom: 1 },
            Fraction { num: 0, denom: 1 },
            Fraction { num: 240, denom: 1 }
        ),
    };
    let format = object!(
        SpaTypes::ObjectParamFormat,
        ParamType::EnumFormat,
        property!(Key::MediaType, Id, MediaType::Video),
        property!(Key::MediaSubtype, Id, MediaSubtype::Raw),
        property!(
            Key::VideoFormat,
            Choice,
            Enum,
            Id,
            Format::BGRx,
            Format::BGRx,
            Format::BGRA,
            Format::RGBx,
            Format::RGBA,
            Format::RGB,
        ),
        size,
        rate,
    );
    PodSerializer::serialize(Cursor::new(Vec::new()), &Value::Object(format))
        .map(|(cursor, _)| cursor.into_inner())
        .map_err(|_| invalid("cannot serialize PipeWire video offer"))
}

fn parse(param: &Pod) -> io::Result<VideoInfoRaw> {
    if !matches!(
        spa::param::format_utils::parse_format(param),
        Ok((MediaType::Video, MediaSubtype::Raw))
    ) {
        return Err(invalid("expected raw PipeWire video"));
    }
    let mut info = VideoInfoRaw::default();
    info.parse(param)
        .map_err(|_| invalid("invalid PipeWire video format"))?;
    Ok(info)
}

fn packed(format: Format) -> io::Result<Packed> {
    match format {
        Format::RGB => Ok(Packed::RGB),
        Format::BGRx | Format::BGRA => Ok(Packed::BGRA),
        Format::RGBx | Format::RGBA => Ok(Packed::RGBA),
        _ => Err(invalid("unsupported PipeWire pixel format")),
    }
}

fn layout(
    Rectangle { width, height }: Rectangle,
    format: Format,
    stride: i32,
    offset: u32,
    size: u32,
    capacity: u32,
) -> io::Result<FrameInfo> {
    if !(1..=MAX_EDGE).contains(&width) || !(1..=MAX_EDGE).contains(&height) {
        return Err(invalid("invalid PipeWire frame dimensions"));
    }
    let bytes = packed(format)?.bytes as u32;
    let stride = u32::try_from(stride).map_err(|_| invalid("negative PipeWire stride"))?;
    let row = width * bytes;
    let needed = u64::from(height - 1) * u64::from(stride) + u64::from(row);
    if stride < row
        || needed > u64::from(size)
        || offset.checked_add(size).is_none_or(|end| end > capacity)
    {
        return Err(invalid("truncated or wrapped PipeWire frame"));
    }
    Ok(FrameInfo {
        received: Instant::now(),
        width,
        height,
        format,
        stride,
        timing: None,
    })
}

fn skip_chunk(size: u32, flags: ChunkFlags) -> bool {
    // SPA_CHUNK_FLAG_EMPTY (bit 1) is not named by libspa-rs 0.10.
    let empty = ChunkFlags::from_bits_retain(1 << 1);
    size == 0 || flags.intersects(ChunkFlags::CORRUPTED | empty)
}

struct MappedFrame<'a> {
    info: FrameInfo,
    plane: &'a mut Data,
}

/// An owned 4:2:0 image in limited-range Rec.709.
pub struct SoftwareFrame {
    pub source: FrameInfo,
    layout: Yuv420Layout,
    pixels: Vec<u8>,
    pub conversion: Duration,
}

impl SoftwareFrame {
    /// Keep the captured frame in its pool for subsequent playout slots.
    pub fn with_overlay(&self, mode: RecordingMode, overlay: &crate::overlay::Overlay) -> io::Result<Self> {
        Ok(Self {
            source: self.source,
            layout: self.layout,
            pixels: overlay.compose(mode, self.layout, self.pixels())?,
            conversion: self.conversion,
        })
    }

    pub fn layout(&self) -> Yuv420Layout {
        self.layout
    }

    pub fn pixels(&self) -> &[u8] {
        &self.pixels
    }

    pub fn nv12(&self) -> Option<&[u8]> {
        (self.layout == Yuv420Layout::Nv12).then_some(&self.pixels)
    }
}

impl MappedFrame<'_> {
    fn convert_into(
        self,
        profile: RecordingMode,
        layout: Yuv420Layout,
        output: &mut [u8],
    ) -> io::Result<Duration> {
        let format = packed(self.info.format)?;
        let width = self.info.width as usize;
        let height = self.info.height as usize;
        let stride = self.info.stride as usize;
        let offset = self.plane.chunk().offset() as usize;
        if self.plane.as_raw().maxsize as usize > isize::MAX as usize {
            return Err(invalid("oversized video mapping"));
        }
        let pixels = self
            .plane
            .data()
            .ok_or_else(|| invalid("unmapped PipeWire frame"))?;
        let start = Instant::now();
        // layout() checked the final visible row against both chunk and mapping.
        let row = |y: usize| {
            let begin = offset + y * stride;
            &pixels[begin..begin + width * format.bytes]
        };
        match layout {
            Yuv420Layout::Nv12 => nv12::convert(profile, format, width, height, row, output),
            Yuv420Layout::I420 => {
                nv12::convert_420::<true>(profile, format, width, height, row, output)
            }
        }
        Ok(start.elapsed())
    }
}

fn inspect<'a>(info: &VideoInfoRaw, planes: &'a mut [Data]) -> io::Result<Option<MappedFrame<'a>>> {
    let [plane] = planes else {
        return Err(invalid("expected a single packed video plane"));
    };
    if plane.as_raw().chunk.is_null() {
        return Err(invalid("missing PipeWire chunk"));
    }
    let chunk = plane.chunk();
    if skip_chunk(chunk.size(), chunk.flags()) {
        return Ok(None);
    }
    if !matches!(plane.type_(), DataType::MemFd | DataType::MemPtr) || plane.as_raw().data.is_null()
    {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "PipeWire probe requires mapped shared memory",
        ));
    }
    let info = layout(
        info.size(),
        info.format(),
        chunk.stride(),
        chunk.offset(),
        chunk.size(),
        plane.as_raw().maxsize,
    )?;
    Ok(Some(MappedFrame { info, plane }))
}

/// Run on the portal worker, using only a duplicate of the authorized socket.
pub fn first_frame(selection: &Selection, remote: BorrowedFd<'_>) -> io::Result<FrameInfo> {
    receive(selection, remote, |frame| Ok(Some(frame.info)))
}

/// Request CPU conversion explicitly. The default probe never reads pixels.
pub fn first_software_frame(
    selection: &Selection,
    remote: BorrowedFd<'_>,
) -> io::Result<SoftwareFrame> {
    receive(selection, remote, |frame| {
        let mut nv12 = vec![0; RecordingMode::Hd30.nv12_bytes()];
        let source = frame.info;
        let conversion = frame.convert_into(RecordingMode::Hd30, Yuv420Layout::Nv12, &mut nv12)?;
        Ok(Some(SoftwareFrame {
            source,
            layout: Yuv420Layout::Nv12,
            pixels: nv12,
            conversion,
        }))
    })
}

fn receive<T: 'static>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    consume: impl FnMut(MappedFrame<'_>) -> io::Result<Option<T>> + 'static,
) -> io::Result<T> {
    receive_until(
        selection,
        remote,
        None,
        || None,
        consume,
        |result, _| Ok(result),
    )
}

/// Observed on the local PipeWire loop after the lease has been requeued.
/// The count is the stream's pool size on receipt, not the producer's free list.
#[derive(Clone, Copy)]
struct ReturnedLease {
    buffers: u32,
    held: Duration,
}

fn receive_until<T: 'static, Owned: 'static>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    preferred: Option<RecordingMode>,
    stop: impl Fn() -> Option<T>,
    mut convert: impl FnMut(MappedFrame<'_>) -> io::Result<Owned> + 'static,
    mut publish: impl FnMut(Owned, ReturnedLease) -> io::Result<Option<T>> + 'static,
) -> io::Result<T> {
    if selection.node == u32::MAX {
        return Err(invalid("unspecified PipeWire target"));
    }
    let main = pw::main_loop::MainLoopRc::new(None).map_err(io::Error::other)?;
    let context = pw::context::ContextRc::new(&main, None).map_err(io::Error::other)?;
    let core = context
        .connect_fd_rc(remote.try_clone_to_owned()?, None)
        .map_err(io::Error::other)?;
    let result = Rc::new(OnceCell::new());
    let last = Rc::new(Cell::new(None));
    let arrival = last.clone();
    let errors = result.clone();
    let _core_listener = core
        .add_listener_local()
        .error(move |_, _, _, msg| {
            let _ = errors.set(Err(io::Error::other(format!("PipeWire: {msg}"))));
        })
        .register();
    let mut props = properties! {
        *pw::keys::MEDIA_TYPE => "Video",
        *pw::keys::MEDIA_CATEGORY => "Capture",
        *pw::keys::MEDIA_ROLE => "Screen",
        *pw::keys::NODE_NAME => "ruststudio-probe",
        "node.dont-fallback" => "true",
    };
    let node = match selection.serial {
        Some(serial) => {
            props.insert(*pw::keys::TARGET_OBJECT, serial.to_string());
            None
        }
        None => Some(selection.node),
    };
    let stream =
        pw::stream::StreamBox::new(&core, "RustStudio", props).map_err(io::Error::other)?;
    let _listener = stream
        .add_local_listener_with_user_data((result.clone(), None, 0_u32))
        .add_buffer(|_, (_, _, count), _| *count += 1)
        .remove_buffer(|_, (_, _, count), _| *count = count.saturating_sub(1))
        .state_changed(|_, (result, _, _), _, state| match state {
            StreamState::Error(msg) => {
                let _ = result.set(Err(io::Error::other(msg)));
            }
            StreamState::Unconnected => {
                let _ = result.set(Err(io::Error::new(
                    io::ErrorKind::BrokenPipe,
                    "PipeWire stream disconnected",
                )));
            }
            _ => {}
        })
        .param_changed(move |stream, (result, info, _), id, param| {
            if id == ParamType::Format.as_raw() {
                match param.map(parse).transpose() {
                    Ok(None) => *info = None,
                    Ok(Some(format)) => {
                        *info = Some(format);
                        let request = stream_requests(preferred, format.size()).and_then(|bytes| {
                            let mut params = bytes
                                .iter()
                                .map(|param| {
                                    Pod::from_bytes(param)
                                        .ok_or_else(|| invalid("invalid PipeWire stream request"))
                                })
                                .collect::<io::Result<Vec<_>>>()?;
                            stream.update_params(&mut params).map_err(io::Error::other)
                        });
                        if let Err(error) = request {
                            let _ = result.set(Err(error));
                        }
                    }
                    Err(error) => {
                        let _ = result.set(Err(error));
                    }
                }
            }
        })
        .process(move |stream, (result, info, count)| {
            // Dropping the lease requeues even an empty or rejected frame.
            if let Some(mut buffer) = stream.dequeue_buffer()
                && result.get().is_none()
                && let Some(info) = info
            {
                let header = match buffer.find_meta::<MetaHeader>() {
                    None => None,
                    Some(h) => {
                        let Some(stamp) = timing(h.pts(), h.seq(), h.flags()) else {
                            return;
                        };
                        Some(stamp)
                    }
                };
                match inspect(info, buffer.datas_mut()) {
                    Ok(None) => {}
                    Ok(Some(mut frame)) => {
                        frame.info.timing = header;
                        let received = frame.info.received;
                        arrival.set(Some(received));
                        // Only owned data can cross this point. Release the mapped
                        // plane before taking the ready queue lock, even on error.
                        let converted = convert(frame);
                        drop(buffer);
                        let returned = ReturnedLease {
                            buffers: *count,
                            held: received.elapsed(),
                        };
                        let outcome = converted.and_then(|image| publish(image, returned));
                        if let Some(outcome) = outcome.transpose() {
                            let _ = result.set(outcome);
                        }
                    }
                    Err(error) => {
                        let _ = result.set(Err(error));
                    }
                }
            }
        })
        .register()
        .map_err(io::Error::other)?;

    // Offer an exact mode ahead of the flexible range. A fixed-size
    // compositor surface must still be accepted at its native dimensions.
    // 720p30 keeps the source's native size and rate. Its output dimensions
    // still bound the buffer request once PipeWire selects the format.
    let exact = preferred
        .filter(|mode| *mode != RecordingMode::Hd30)
        .map(|profile| offer(Some(profile)))
        .transpose()?;
    let flexible = offer(None)?;
    let mut formats = exact
        .iter()
        .chain([&flexible])
        .map(|bytes| Pod::from_bytes(bytes).ok_or_else(|| invalid("invalid video offer")))
        .collect::<io::Result<Vec<_>>>()?;
    stream
        .connect(
            Direction::Input,
            node,
            StreamFlags::AUTOCONNECT
                | StreamFlags::MAP_BUFFERS
                | StreamFlags::DONT_RECONNECT
                | StreamFlags::NO_CONVERT,
            &mut formats,
        )
        .map_err(io::Error::other)?;
    let start = Instant::now();
    while result.get().is_none() {
        if let Some(value) = stop() {
            return Ok(value);
        }
        if let Some(previous) = last.get() {
            if previous.elapsed() >= Duration::from_secs(1) {
                return Err(crate::DeliveryStall::Screen.pipewire());
            }
        } else if start.elapsed() >= Duration::from_secs(5) {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "no PipeWire video frame within five seconds",
            ));
        }
        let code = main
            .loop_()
            .iterate(pw::loop_::Timeout::Finite(Duration::from_millis(50)));
        if code < 0 {
            let error = io::Error::from_raw_os_error(-code);
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
    }
    drop(_listener);
    drop(_core_listener);
    Rc::into_inner(result)
        .and_then(OnceCell::into_inner)
        .ok_or_else(|| io::Error::other("missing PipeWire probe result"))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pool_preference_preserves_headers_and_fixed_source_fallbacks() {
        use spa::{
            pod::{ChoiceValue, deserialize::PodDeserializer},
            utils::{Choice, ChoiceEnum},
        };
        for mode in RecordingMode::ALL {
            let size = Rectangle {
                width: mode.width() as u32,
                height: mode.height() as u32,
            };
            let header = header_request().unwrap();
            for (preferred, surface) in [
                (None, size),
                (
                    Some(mode),
                    Rectangle {
                        width: size.width + 1,
                        ..size
                    },
                ),
                (
                    Some(mode),
                    Rectangle {
                        height: size.height + 1,
                        ..size
                    },
                ),
            ] {
                assert_eq!(
                    stream_requests(preferred, surface).unwrap(),
                    std::slice::from_ref(&header)
                );
            }
            let smaller = Rectangle {
                width: 320,
                height: 240,
            };
            let params = stream_requests(Some(mode), smaller).unwrap();
            assert_eq!(params[0], header);
            assert_eq!(params.len(), 3);
            let expected = if mode.fps() == 30 {
                for native in [
                    size,
                    Rectangle {
                        width: size.width,
                        ..smaller
                    },
                    Rectangle {
                        height: size.height,
                        ..smaller
                    },
                ] {
                    assert_eq!(
                        stream_requests(Some(mode), native).unwrap(),
                        std::slice::from_ref(&header)
                    );
                }
                3
            } else {
                assert_eq!(stream_requests(Some(mode), size).unwrap(), params);
                6
            };
            let count = |bytes: &[u8]| {
                let (_, Value::Object(mut obj)) =
                    PodDeserializer::deserialize_any_from(bytes).unwrap()
                else {
                    panic!("expected PipeWire buffers object")
                };
                assert_eq!(obj.type_, SpaTypes::ObjectParamBuffers.as_raw());
                assert_eq!(obj.id, ParamType::Buffers.as_raw());
                assert_eq!(obj.properties.len(), 1);
                let property = obj.properties.pop().unwrap();
                assert_eq!(property.key, spa::sys::SPA_PARAM_BUFFERS_buffers);
                property.value
            };
            assert_eq!(count(&params[1]), Value::Int(expected));
            assert!(matches!(
                count(&params[2]),
                Value::Choice(ChoiceValue::Int(Choice(
                    _,
                    ChoiceEnum::Range {
                        default,
                        min: 1,
                        max: i32::MAX
                    }
                ))) if default == expected
            ));
        }
    }

    #[test]
    fn source_timestamps_keep_sign_and_distinguish_absent_time_from_zero() {
        let flags = MetaHeaderFlags::DISCONT;
        let header = timing(-1_000_000, 88, flags).unwrap();
        assert!(header.discontinuity);
        assert_eq!(header.sequence, 88);
        assert_eq!(
            header
                .pts
                .unwrap()
                .rescale(NonZeroU32::new(48_000).unwrap())
                .unwrap()
                .ticks,
            -48
        );
        assert_eq!(timing(0, 0, flags).unwrap().pts.unwrap().ticks, 0);
        assert_eq!(
            timing(spa::sys::SPA_TIME_INVALID, 0, flags).unwrap().pts,
            None
        );
        assert!(timing(42, 1, MetaHeaderFlags::CORRUPTED).is_none());
        assert!(timing(42, 1, MetaHeaderFlags::GAP).is_none());
    }

    #[test]
    fn empty_or_corrupt_chunks_are_skipped() {
        assert!(skip_chunk(0, ChunkFlags::empty()));
        assert!(skip_chunk(32, ChunkFlags::CORRUPTED));
        assert!(skip_chunk(32, ChunkFlags::from_bits_retain(2)));
        assert!(!skip_chunk(32, ChunkFlags::empty()));
    }

    #[test]
    fn packed_rows_may_have_padding_and_a_nonzero_offset() {
        let size = Rectangle {
            width: 2,
            height: 2,
        };
        let frame = layout(size, Format::RGB, 8, 3, 14, 17).unwrap();
        assert_eq!(frame.stride, 8);
        assert!(layout(size, Format::BGRA, 8, 3, 14, 17).is_err());
        assert!(layout(size, Format::BGRA, 8, 3, 16, 19).is_ok());
    }

    #[test]
    fn malformed_or_unsupported_layouts_fail_closed() {
        let size = Rectangle {
            width: 2,
            height: 2,
        };
        for (stride, offset, len) in [
            (7, 0, 16),
            (-8, 0, 16),
            (8, 0, 15),
            (8, 1, 16),
            (8, u32::MAX, 16),
        ] {
            assert!(layout(size, Format::RGBA, stride, offset, len, 16).is_err());
        }
        assert!(layout(size, Format::NV12, 8, 0, 16, 16).is_err());
        for height in [0, MAX_EDGE + 1, u32::MAX] {
            assert!(layout(Rectangle { width: 2, height }, Format::RGBA, 8, 0, 16, 16).is_err());
        }
    }
}

#[test]
fn preferred_pipewire_offer_carries_the_requested_size_and_rate() {
    use spa::pod::deserialize::PodDeserializer;
    for mode in RecordingMode::ALL {
        let bytes = offer(Some(mode)).unwrap();
        let (_, Value::Object(format)) = PodDeserializer::deserialize_any_from(&bytes).unwrap()
        else {
            panic!("expected a format object");
        };
        let field = |key: Key| {
            &format
                .properties
                .iter()
                .find(|p| p.key == key.as_raw())
                .unwrap()
                .value
        };
        assert_eq!(
            field(Key::VideoFramerate),
            &Value::Fraction(Fraction {
                num: mode.fps(),
                denom: 1
            })
        );
        assert_eq!(
            field(Key::VideoSize),
            &Value::Rectangle(Rectangle {
                width: mode.width() as u32,
                height: mode.height() as u32
            })
        );
    }
}
