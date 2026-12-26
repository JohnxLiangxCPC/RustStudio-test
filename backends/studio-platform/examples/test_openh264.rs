//! Video-only test companion to benches/openh264.py. No device access.
#[cfg(not(target_os = "linux"))]
fn main() {}

#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    use gstreamer::{self as gst, prelude::*};
    use rustix::time::{ClockId, clock_gettime};
    use serde_json::json;
    use std::{
        env,
        fs::File,
        io::{Error, Read, Write},
        path::Path,
        time::{Duration, Instant},
    };
    use studio_media::{avc::AvcStream, codec::RecordingMode};
    use studio_platform::Yuv420Layout;
    use studio_platform::linux_codecs::{Complexity, SoftwareVideo, VideoSlices, VideoUsage};
    use tempfile::NamedTempFile;

    const FRAMES: usize = 90;
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [mode, level, source, destination, extra @ ..] = args.as_slice() else {
        return Err(Error::other(
            "expected PROFILE COMPLEXITY INPUT.nv12 OUTPUT.h264 [camera|screen|slices-2|slices-4|i420]",
        ));
    };
    let slices = match extra {
        [hint] if hint == "slices-2" => VideoSlices::Two,
        [hint] if hint == "slices-4" => VideoSlices::Four,
        _ => VideoSlices::PluginDefault,
    };
    let planar = matches!(extra, [hint] if hint == "i420");
    let layout = if planar {
        Yuv420Layout::I420
    } else {
        Yuv420Layout::Nv12
    };
    let usage = match extra {
        _ if (slices.count().is_some() || planar) && level == "default" => {
            VideoUsage::PluginDefault
        }
        [] => VideoUsage::PluginDefault,
        [hint] if hint == "camera" => VideoUsage::Camera,
        [hint] if hint == "screen" => VideoUsage::Screen,
        _ => {
            return Err(Error::other(
                "invalid comparison setting or non-default comparison complexity",
            ));
        }
    };
    let profile = RecordingMode::ALL
        .into_iter()
        .find(|profile| mode == profile.name())
        .ok_or_else(|| Error::other("invalid recording profile"))?;
    let process_cpu = || -> Duration {
        clock_gettime(ClockId::ProcessCPUTime)
            .try_into()
            .expect("valid process clock")
    };
    let complexity = match level.to_str() {
        Some("default") => Complexity::PluginDefault,
        Some("low") => Complexity::Low,
        Some("medium") => Complexity::Medium,
        Some("high") => Complexity::High,
        _ => return Err(Error::other("invalid complexity")),
    };
    let mut input = File::open(source)?;
    let meta = input.metadata()?;
    if !meta.is_file() || meta.len() != (profile.nv12_bytes() * FRAMES) as u64 {
        return Err(Error::other("expected exactly 90 NV12 frames"));
    }
    let parent = Path::new(destination)
        .parent()
        .ok_or_else(|| Error::other("missing parent"))?;
    let mut output = NamedTempFile::new_in(parent)?;
    let mut encoder = if planar {
        SoftwareVideo::open_with_layout(profile, layout)?
    } else if slices == VideoSlices::PluginDefault {
        SoftwareVideo::open_with_usage(profile, complexity, usage)?
    } else {
        SoftwareVideo::open_with_slices(profile, slices)?
    };
    let plugin = gst::ElementFactory::find("openh264enc")
        .and_then(|factory| factory.plugin())
        .ok_or_else(|| Error::other("missing OpenH264 plugin metadata"))?;
    let mut avc = AvcStream::default();
    let mut frames = Vec::with_capacity(FRAMES);
    let mut chroma = vec![0; profile.width() * profile.height() / 2];
    for index in 0..FRAMES {
        let mut pixels = vec![0; profile.nv12_bytes()];
        // Stage the identical reference in the producer's layout before timing.
        if planar {
            let (y, uv) = pixels.split_at_mut(profile.width() * profile.height());
            input.read_exact(y)?;
            input.read_exact(&mut chroma)?;
            let (u, v) = uv.split_at_mut(uv.len() / 2);
            for ((u, v), &[cb, cr]) in u.iter_mut().zip(v).zip(chroma.as_chunks::<2>().0) {
                *u = cb;
                *v = cr;
            }
        } else {
            input.read_exact(&mut pixels)?;
        }
        let cpu = process_cpu();
        let start = Instant::now();
        let data = encoder.video_with_layout(layout, pixels)?;
        let total = start.elapsed();
        let process = process_cpu()
            .checked_sub(cpu)
            .ok_or_else(|| Error::other("process clock regressed"))?;
        let timing = encoder
            .video_time()
            .ok_or_else(|| Error::other("unpaired AVC timing"))?;
        let unit = avc
            .inspect(&data)?
            .ok_or_else(|| Error::other("missing AVC picture"))?;
        if index == 0 && (!unit.idr || avc.parameters().is_none()) {
            return Err(Error::other("missing initial IDR or configuration"));
        }
        if slices.count().is_some_and(|n| n as usize != unit.slices) {
            return Err(Error::other("encoded slice count differs from the request"));
        }
        output.write_all(&data)?;
        frames.push(json!({
            "call_ns": total.as_nanos(),
            "avc_ns": timing.elapsed.as_nanos(),
            "process_ns": process.as_nanos(),
            "thread_ns": timing.thread_cpu.as_nanos(),
            "bytes": data.len(),
            "slices": unit.slices,
            "idr": unit.idr,
        }));
    }
    let active = encoder.usage();
    if usage != VideoUsage::PluginDefault && active != Some(usage) {
        return Err(Error::other(
            "OpenH264 content setting did not match the request",
        ));
    }
    let setting = match active {
        Some(VideoUsage::Camera) => "camera",
        Some(VideoUsage::Screen) => "screen",
        _ => "unknown",
    };
    encoder.finish()?;
    output.persist_noclobber(destination).map_err(|e| e.error)?;
    println!(
        "{}",
        json!({
            "profile": profile.name(), "complexity": level.to_str().unwrap(),
            "bitrate": profile.video_bps(), "plugin": plugin.version().as_str(),
            "usage": setting, "frames": frames, "layout": if planar { "I420" } else { "NV12" },
        })
    );
    Ok(())
}
