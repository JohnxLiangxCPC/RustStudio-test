#[cfg(any(test, all(target_os = "macos", feature = "macos-codecs")))]
mod aac_probe;
#[cfg(any(test, all(target_os = "macos", feature = "macos-codecs")))]
mod clip_probe;
#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
mod encoders;
#[cfg(any(test, all(target_os = "macos", feature = "macos-codecs")))]
mod h264_probe;
mod obs_assets;
mod obs_preview;
mod record_macos;
mod repairs;

use std::env;
use std::fs::{self, File};
use std::io::{self, BufWriter, Read, Write};
use std::path::Path;
use std::process::ExitCode;
use studio_core::{AudioSource, VideoSource, timeline};
use studio_platform::mock::TestPattern;
use studio_recorder::{Control, RecordingMode, RecordingProfile, Retry};

fn record(source: &(impl VideoSource + AudioSource), output: &Path) -> io::Result<()> {
    // Refuse existing directories so a retry cannot overwrite a previous capture.
    fs::create_dir(output)?;
    let mut video = File::create_new(output.join("video.rgb"))?;
    let mut audio = BufWriter::new(File::create_new(output.join("audio.f32le"))?);
    let (width, height) = source.dimensions();
    let mut pixels = vec![0; width * height * 3];
    let mut samples = Vec::new();
    for frame in timeline(2, 30.try_into().unwrap()) {
        source.render(frame, &mut pixels);
        video.write_all(&pixels)?;
        samples.resize(frame.sample_count, [0.0; 2]);
        source.render_audio(frame.first_sample, &mut samples);
        for channel in samples.as_flattened() {
            audio.write_all(&channel.to_le_bytes())?;
        }
    }
    audio.flush()?;
    println!("60 RGB24 frames ({width}x{height}, 30 fps), 2 s stereo (48 kHz f32le)");
    Ok(())
}

#[derive(Default, PartialEq)]
enum ObsOutput<'a> {
    #[default]
    Local,
    Repairs,
    RepairsJson,
    SaveRepairs(&'a Path),
    ImageList,
    SceneAudio(usize),
    SceneSwitch(usize, usize),
    SceneVideo(usize),
    ScenePreview(usize),
    SourceUses(usize),
    Summary,
}

#[derive(Default)]
struct ObsOptions<'a> {
    canvas: Option<studio_core::scene::Canvas>,
    asset_root: Option<&'a Path>,
    output: ObsOutput<'a>,
}

fn parse_canvas(value: &std::ffi::OsStr) -> Option<studio_core::scene::Canvas> {
    let (w, h) = value.to_str()?.split_once('x')?;
    studio_core::scene::Canvas::new(w.parse().ok()?, h.parse().ok()?)
}

fn obs_options(args: &[std::ffi::OsString]) -> Option<ObsOptions<'_>> {
    let mut options = ObsOptions::default();
    let mut args = args.iter();
    let valid_path = |value: &&std::ffi::OsString| {
        !value.is_empty() && !value.as_encoded_bytes().starts_with(b"--")
    };
    let index = |value: &std::ffi::OsString| {
        let digits = value.to_str()?;
        if !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        digits.parse::<usize>().ok()
    };
    while let Some(key) = args.next() {
        let key = key.to_str()?;
        match key {
            "--canvas" if options.canvas.is_none() => {
                options.canvas = Some(parse_canvas(args.next()?)?);
            }
            "--asset-root" if options.asset_root.is_none() => {
                options.asset_root = Some(Path::new(args.next().filter(valid_path)?));
            }
            _ if options.output != ObsOutput::Local => return None,
            "--repairs" => options.output = ObsOutput::Repairs,
            "--repairs-json" => options.output = ObsOutput::RepairsJson,
            "--save-repairs" => {
                let file = Path::new(args.next().filter(valid_path)?);
                if !file.extension()?.eq_ignore_ascii_case("json") {
                    return None;
                }
                options.output = ObsOutput::SaveRepairs(file);
            }
            "--summary-json" => options.output = ObsOutput::Summary,
            "--list-images" => options.output = ObsOutput::ImageList,
            "--scene-switch" => {
                options.output = ObsOutput::SceneSwitch(index(args.next()?)?, index(args.next()?)?);
            }
            "--scene-audio" | "--scene-video" | "--scene-preview" | "--source-uses" => {
                let position = index(args.next()?)?;
                options.output = match key {
                    "--source-uses" => ObsOutput::SourceUses(position),
                    "--scene-video" => ObsOutput::SceneVideo(position),
                    "--scene-preview" => ObsOutput::ScenePreview(position),
                    _ => ObsOutput::SceneAudio(position),
                };
            }
            _ => return None,
        }
    }
    match options.output {
        ObsOutput::ImageList if options.asset_root.is_none() => None,
        ObsOutput::SceneAudio(_)
        | ObsOutput::SceneSwitch(_, _)
        | ObsOutput::SceneVideo(_)
        | ObsOutput::ScenePreview(_)
        | ObsOutput::SourceUses(_)
            if options.asset_root.is_some() =>
        {
            None
        }
        _ => Some(options),
    }
}

fn read_collection(
    path: &Path,
    canvas: Option<studio_core::scene::Canvas>,
) -> io::Result<studio_import_obs::ImportDraft> {
    let file = File::open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::other("expected a scene collection file"));
    }
    let mut input = Vec::new();
    file.take(studio_import_obs::MAX_BYTES as u64 + 1)
        .read_to_end(&mut input)?;
    studio_import_obs::draft_with_canvas(&input, canvas)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, format!("OBS: {error:?}")))
}

fn write_audio_input(
    output: &mut impl Write,
    index: usize,
    audio: &studio_core::scene::AudioInput,
) -> io::Result<()> {
    writeln!(
        output,
        "source[{index}] {:?} {:?} gain={} muted={}",
        audio.scope, audio.role, audio.gain, audio.muted
    )
}

fn write_video_input(
    output: &mut impl Write,
    index: usize,
    video: &studio_core::scene::VideoInput,
) -> io::Result<()> {
    write!(output, "source[{index}] {:?}", video.role)?;
    if let Some(cursor) = video.cursor {
        write!(output, " cursor={cursor}")?;
    }
    if video.role == studio_core::scene::VideoRole::DisplayRegion {
        write!(output, " ReviewBeforeOutput")?;
    }
    writeln!(output)
}

// Publish a completed OBS export in the destination directory without replacing other files.
fn save_new(output: &Path, write: impl FnOnce(&mut File) -> io::Result<()>) -> io::Result<()> {
    let parent = output
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut temp = tempfile::NamedTempFile::new_in(parent)?;
    write(temp.as_file_mut())?;
    temp.as_file().sync_all()?;
    temp.persist_noclobber(output).map_err(|err| err.error)?;
    Ok(())
}

#[test]
fn interrupted_obs_export_leaves_the_destination_available_for_retry() {
    let dir = tempfile::tempdir().unwrap();
    let output = dir.path().join("report.json");
    let result = save_new(&output, |file| {
        file.write_all(b"incomplete")?;
        assert!(!output.exists());
        Err(io::Error::other("interrupted"))
    });
    assert!(result.is_err());
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 0);
    save_new(&output, |file| file.write_all(b"{}")).unwrap();
    assert_eq!(fs::read(output).unwrap(), b"{}");
}

fn inspect_obs(path: &Path, options: ObsOptions<'_>) -> io::Result<()> {
    const REPAIR_HINT: &str = "Check unresolved sources and effects with --repairs before binding.";
    let draft = read_collection(path, options.canvas)?;
    let assets = options.asset_root.map(obs_assets::scan).transpose()?;
    let mut output = io::stdout().lock();
    match options.output {
        ObsOutput::SourceUses(index) => {
            let uses = draft
                .source_uses(studio_core::scene::SourceId(index))
                .ok_or_else(|| io::Error::other("Unknown source index. Check --repairs."))?;
            return repairs::source_uses(&mut output, index, &uses);
        }
        ObsOutput::ScenePreview(position) => {
            let inputs = draft
                .scene_preview(position)
                .map_err(|e| io::Error::other(format!("OBS: {e:?}")))?;
            return repairs::preview(&mut output, position, inputs);
        }
        ObsOutput::SceneSwitch(from, to) => {
            use studio_import_obs::{InputChange, SceneInput};
            let inputs = draft
                .scene_switch(from, to)
                .map_err(|e| io::Error::other(format!("OBS: {e:?}")))?;
            writeln!(
                output,
                "scene[{from}] -> scene[{to}] recognized_inputs={} unbound",
                inputs.len()
            )?;
            for entry in inputs {
                let label = match entry.change {
                    InputChange::Shared => "shared",
                    InputChange::Entering => "entering",
                    InputChange::Leaving => "leaving",
                };
                write!(output, "{label} ")?;
                match entry.input {
                    SceneInput::Audio(a) => write_audio_input(&mut output, entry.id.0, a)?,
                    SceneInput::Video(v) => write_video_input(&mut output, entry.id.0, v)?,
                }
            }
            return writeln!(output, "{REPAIR_HINT}");
        }
        ObsOutput::SceneVideo(position) => {
            let inputs = draft
                .scene_video(position)
                .map_err(|e| io::Error::other(format!("OBS: {e:?}")))?;
            writeln!(
                output,
                "scene[{position}] recognized_video={} unbound",
                inputs.len()
            )?;
            for (id, video) in inputs {
                write_video_input(&mut output, id.0, video)?;
            }
            return writeln!(output, "{REPAIR_HINT}");
        }
        ObsOutput::SceneAudio(position) => {
            let inputs = draft
                .scene_audio(position)
                .map_err(|e| io::Error::other(format!("OBS: {e:?}")))?;
            writeln!(
                output,
                "scene[{position}] recognized_audio={} unbound",
                inputs.len()
            )?;
            for (id, audio) in inputs {
                write_audio_input(&mut output, id.0, audio)?;
            }
            return writeln!(output, "{REPAIR_HINT}");
        }
        ObsOutput::ImageList => {
            return obs_assets::list(
                &mut output,
                &draft,
                assets.as_ref().expect("listing requires an asset root"),
            );
        }
        ObsOutput::Repairs => return repairs::print(&mut output, &draft.review(assets.as_ref())),
        ObsOutput::SaveRepairs(file) => {
            let review = draft.review(assets.as_ref());
            return save_new(file, |out| {
                let mut writer = BufWriter::new(out);
                review.write_json(&mut writer)?;
                writer.flush()
            })
            .map_err(|error| {
                let message = if error.kind() == io::ErrorKind::AlreadyExists {
                    "Repair report destination exists. Choose a new .json file."
                } else {
                    "Could not save the repair report. Check the destination folder and free space."
                };
                io::Error::new(error.kind(), message)
            });
        }
        ObsOutput::RepairsJson => return draft.review(assets.as_ref()).write_json(&mut output),
        ObsOutput::Summary => return writeln!(output, "{}", draft.summary(assets.as_ref())),
        ObsOutput::Local => {}
    }
    let project = &draft.project;
    write!(output, "format={:?} ", draft.format)?;
    match project.canvas {
        Some(size) => writeln!(output, "canvas={}x{}", size.width, size.height)?,
        None => writeln!(output, "CanvasRequired (--canvas WIDTHxHEIGHT)")?,
    }
    for (position, scene) in project.order.iter().enumerate() {
        writeln!(
            output,
            "scene[{position}] source[{}]",
            project.scenes[scene.0].source.0
        )?;
        if let Some(effect) = draft
            .transitions
            .overrides
            .get(&project.scenes[scene.0].source)
        {
            writeln!(
                output,
                "scene[{position}].transition {:?} {:?} duration_ms={} ReviewBeforeOutput",
                effect.name, effect.target, effect.duration_ms
            )?;
        }
    }
    for (position, issue) in draft.order_issues {
        writeln!(output, "scene_order[{position}] {issue:?}")?;
    }
    for (index, effect) in draft.transitions.configured.iter().enumerate() {
        let name = effect.name.as_deref().unwrap_or("<unnamed>");
        writeln!(
            output,
            "transitions[{index}] {name:?} {:?} Unsupported",
            effect.kind
        )?;
    }
    if let Some(current) = &draft.transitions.current {
        writeln!(
            output,
            "current_transition {:?} {:?} duration_ms={} ReviewBeforeOutput",
            current.name, current.target, current.duration_ms
        )?;
    }
    for (index, quick) in draft.transitions.quick.iter().enumerate() {
        let effect = &quick.selection;
        writeln!(
            output,
            "quick_transitions[{index}] {:?} {:?} duration_ms={} fade_to_black={} has_id={} Unsupported",
            effect.name, effect.target, effect.duration_ms, quick.fade_to_black, quick.has_id
        )?;
    }
    for (index, source) in draft.reports.iter().enumerate() {
        if let studio_import_obs::Origin::Group(group) = source.origin {
            writeln!(output, "groups[{group}] source[{index}]")?;
        }
        if let studio_core::scene::SourceKind::UnboundVideo(video) = &project.sources[index].kind {
            write!(output, "SceneVideo ")?;
            write_video_input(&mut output, index, video)?;
        }
        if let studio_core::scene::SourceKind::UnboundAudio(audio) = &project.sources[index].kind {
            let scope = match source.origin {
                studio_import_obs::Origin::GlobalAudio(slot) => slot,
                _ => "SceneAudio",
            };
            writeln!(
                output,
                "{scope} source[{index}] {:?} gain={} muted={}",
                audio.role, audio.gain, audio.muted
            )?;
        } else if let studio_import_obs::Origin::GlobalAudio(slot) = source.origin {
            writeln!(output, "{slot} source[{index}] UnresolvedAudio")?;
        }
        let name = source.name.as_deref().unwrap_or("<unnamed>");
        let warning = if source.duplicate_uuid {
            " DuplicateUUID"
        } else {
            ""
        };
        writeln!(
            output,
            "source[{index}] {name:?} {:?} {:?}{warning}",
            source.kind, source.support
        )?;
        for &position in &source.scale_filter_issues {
            writeln!(
                output,
                "  item[{position}].scale_filter Unsupported ReviewBeforeOutput"
            )?;
        }
        for &(position, field) in &source.blend_issues {
            writeln!(
                output,
                "  item[{position}].{} Unsupported ReviewBeforeOutput",
                field.key()
            )?;
        }
        for effect in &source.transitions {
            let name = effect.name.as_deref().unwrap_or("<unnamed>");
            writeln!(
                output,
                "  item[{}].{} {name:?} {:?} duration_ms={} Unsupported ReviewBeforeOutput",
                effect.item,
                effect.visibility.field(),
                effect.kind,
                effect.duration_ms
            )?;
        }
        for filter in &source.filters {
            repairs::filter_path(&mut output, &filter.path)?;
            let name = filter.name.as_deref().unwrap_or("<unnamed>");
            let warning = if filter.active {
                " ReviewBeforeOutput"
            } else {
                ""
            };
            writeln!(
                output,
                " {name:?} {:?} Unsupported enabled={} active={}{warning}",
                filter.kind, filter.enabled, filter.active
            )?;
        }
        use studio_core::scene::SourceKind;
        if let SourceKind::Image { hint, .. } = &project.sources[index].kind {
            use studio_core::scene::ImageHint;
            let action = match hint {
                ImageHint::FileName { .. } => "RelinkImage",
                ImageHint::Missing => "SelectImage",
                ImageHint::BlockedLocation => "SelectLocalImage",
                ImageHint::UnsupportedFormat => "UnsupportedImageFormat",
            };
            writeln!(output, "  {action}")?;
            if let Some(catalog) = &assets
                && matches!(hint, ImageHint::FileName { .. })
            {
                match catalog.candidates(hint) {
                    [] => writeln!(output, "  ImageNotFound")?,
                    [_] => writeln!(output, "  ImageCandidate")?,
                    many => writeln!(output, "  AmbiguousImage candidates={}", many.len())?,
                }
            }
        }
        if let SourceKind::Text(text) = &project.sources[index].kind {
            if text.content == studio_core::scene::TextContent::UnboundFile {
                writeln!(output, "  SelectTextFile")?;
            }
            writeln!(output, "  CheckFontAndWrapping")?;
            if !text.antialiasing {
                writeln!(output, "  TextAntialiasing Approximate")?;
            }
            for &effect in &source.text_effects {
                let issue = studio_import_obs::Finding::text_effect(effect);
                writeln!(output, "  {} Unsupported ReviewBeforeOutput", issue.reason)?;
            }
        }
        let (SourceKind::Scene(id) | SourceKind::Group(id)) = project.sources[index].kind else {
            continue;
        };
        writeln!(
            output,
            "  expanded_items={} nesting={}",
            source.expanded_items, source.nesting
        )?;
        if let Some(size) = project.scenes[id.0].custom_canvas {
            writeln!(output, "  custom_canvas={}x{}", size.width, size.height)?;
        }
        let mut layers = project.scenes[id.0].items.iter();
        for (item, reference) in source.items.iter().enumerate() {
            if *reference == studio_import_obs::Reference::GroupBackup {
                writeln!(output, "  item[{item}] GroupBackup")?;
            } else {
                let layer = layers
                    .next()
                    .expect("one draft item per non-backup reference");
                writeln!(
                    output,
                    "  item[{item}] {reference:?} visible={} locked={} layout={:?}{}",
                    layer.visible,
                    layer.locked,
                    layer.layout,
                    if studio_import_obs::Finding::needs_placement_review(layer) {
                        " ReviewBeforeOutput"
                    } else {
                        ""
                    }
                )?;
                if let Some(notice) = studio_import_obs::Finding::blend(item, layer.blend) {
                    writeln!(
                        output,
                        "  item[{item}].blend_type {:?} {}",
                        notice.status, notice.reason
                    )?;
                }
                if let Some(notice) = studio_import_obs::Finding::scale_filter(item, layer.sampling)
                {
                    writeln!(
                        output,
                        "  item[{item}].scale_filter {:?} {}",
                        notice.status, notice.reason
                    )?;
                }
                match project.local_quad(layer) {
                    Ok(Some(quad)) => writeln!(
                        output,
                        "    local_corners={:?} uv={:?}",
                        quad.corners, quad.uv
                    )?,
                    Err(error) => writeln!(output, "    geometry={error:?} ReviewBeforeOutput")?,
                    Ok(None) => {}
                }
            }
        }
    }
    Ok(())
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_macos_source() -> io::Result<()> {
    eprintln!("Choose one display or window. No image or audio will be captured.");
    match studio_platform::macos::pick_source()? {
        Some(source) => println!(
            "ScreenCaptureKit {:?} {}x{} pixels, scale {}",
            source.kind, source.width, source.height, source.scale
        ),
        None => println!("Selection cancelled. No capture started."),
    }
    Ok(())
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
fn probe_macos_source() -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-macos-source requires macOS 14 or newer and --features macos-capture",
    ))
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_macos_mic_access(request: bool) -> io::Result<()> {
    studio_platform::macos::check_microphone_access(request)?;
    println!("Microphone access is available. No device opened.");
    Ok(())
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
fn probe_macos_mic_access(_: bool) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-macos-mic-access requires macOS 14+ with --features macos-capture.",
    ))
}

#[cfg(target_os = "macos")]
fn probe_macos_access(request: bool) -> io::Result<()> {
    studio_platform::macos::check_screen_access(request)?;
    println!("General screen recording access is available. No capture started.");
    Ok(())
}

#[cfg(not(target_os = "macos"))]
fn probe_macos_access(_: bool) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "screen recording access checks require macOS",
    ))
}

#[cfg(windows)]
fn probe_video(cursor: bool) -> io::Result<()> {
    use studio_platform::windows::Source;
    let Some(mut source) = Source::pick(cursor)? else {
        println!("Selection cancelled. No capture started.");
        return Ok(());
    };
    source.with_frame(std::time::Duration::from_secs(5), |frame, _surface| {
        println!(
            "WGC BGRA8 {}x{}, timestamp {} x 100 ns, cursor={cursor}",
            frame.width, frame.height, frame.ticks
        );
        Ok(())
    })
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn source_time(timing: Option<studio_platform::linux::video::FrameTiming>) -> String {
    let Some(header) = timing else {
        return "no source timing header".into();
    };
    let pts = header
        .pts
        .map_or_else(|| "unavailable".into(), |t| format!("{} ns", t.ticks));
    format!(
        "PTS {pts}, sequence {}, discontinuity={}",
        header.sequence, header.discontinuity
    )
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn probe_video(cursor: bool) -> io::Result<()> {
    use studio_platform::linux::{video, with_selection};
    match with_selection(cursor, video::first_frame)? {
        None => println!("Selection cancelled. No capture started."),
        Some(frame) => println!(
            "PipeWire {:?} {}x{}, stride {} bytes, {}, cursor={cursor}",
            frame.format,
            frame.width,
            frame.height,
            frame.stride,
            source_time(frame.timing)
        ),
    }
    Ok(())
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_macos_microphone(seconds: u32) -> io::Result<()> {
    eprintln!(
        "Checking the default microphone for {seconds} s. No screen, system playback or files."
    );
    let report = studio_platform::macos::probe_microphone(seconds)?;
    println!("{report}");
    Ok(())
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
fn probe_macos_microphone(_: u32) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-audio --microphone requires macOS 14+ with --features macos-capture.",
    ))
}

fn macos_probe_seconds(value: &std::ffi::OsStr) -> Option<u32> {
    value
        .to_str()?
        .parse::<u32>()
        .ok()
        .filter(|n| (1..=28_800).contains(n))
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_macos_av(
    seconds: u32,
    cursor: bool,
    microphone: bool,
    profile: Option<RecordingProfile>,
    pulses: studio_recorder::PulseMode,
) -> io::Result<()> {
    use studio_platform::macos;
    let selection = if microphone {
        eprintln!(
            "Select one display or window for a {seconds} s screen, system audio and default microphone check. Playback may include other apps. Measuring the mix without playback or files."
        );
        let dual = if let Some(mode) = profile {
            eprintln!(
                "Converting screen pixels to {} NV12 and pairing with mixed audio.",
                mode.name()
            );
            studio_recorder::macos_av::capture(seconds, cursor, mode, |interval| {
                std::hint::black_box(interval);
                Ok(())
            })?
            .map(|r| (r.capture, r.mix, Some((r.conversion, r.playout))))
        } else {
            studio_recorder::host_mix::probe_with_pulses(seconds, cursor, pulses)?
                .map(|(capture, mix)| (capture, mix, None))
        };
        dual.map(|(r, mix, sync)| {
            (
                r.source,
                r.video,
                r.playback,
                Some((r.microphone, r.alignment, mix, sync)),
            )
        })
    } else {
        eprintln!(
            "Select one display or window for a {seconds} s screen and system audio check. Playback may include other apps. No microphone or files."
        );
        macos::probe_system_audio(seconds, cursor)?
            .map(|(source, video, audio)| (source, video, audio, None))
    };
    if let Some((source, video, audio, dual)) = selection {
        println!(
            "ScreenCaptureKit {:?} {}x{} BGRA, scale {}, cursor={cursor}, requested {seconds} s\n{video}\n{audio}",
            source.kind, source.width, source.height, source.scale
        );
        if let Some((mic, timing, mix, sync)) = dual {
            println!("{mic}\n{timing}\n{mix}");
            if let Some(counts) = mix.rejected_pulses {
                println!("{counts}");
            }
            if let Some(pulses) = mix.pulses {
                println!("{}", pulses?);
            }
            if let Some((conversion, playout)) = sync {
                println!("{conversion}\n{playout}");
            }
        }
    } else {
        println!("Selection cancelled. No capture started.");
    }
    Ok(())
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
fn probe_macos_av(
    _: u32,
    _: bool,
    _: bool,
    _: Option<RecordingProfile>,
    _: studio_recorder::PulseMode,
) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-av --system-audio requires macOS 14+ with --features macos-capture.",
    ))
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_macos_stream(
    seconds: u32,
    cursor: bool,
    profile: Option<RecordingProfile>,
) -> io::Result<()> {
    eprintln!("Select one display or window for a {seconds} s screen check. No audio or files.");
    if let Some(profile) = profile {
        let selection =
            studio_platform::macos::probe_nv12(seconds, cursor, profile, |_, bytes| {
                // Make the conversion observable without printing any pixel data.
                std::hint::black_box(bytes);
                Ok(())
            })?;
        match selection {
            Some((source, report, stats)) => println!(
                "ScreenCaptureKit {:?} {}x{} BGRA, scale {}, cursor={cursor}, requested {seconds} s, CPU {} Rec.709 limited\n{report}\n{stats}",
                source.kind,
                source.width,
                source.height,
                source.scale,
                profile.name()
            ),
            None => println!("Selection cancelled. No capture started."),
        }
        return Ok(());
    }
    match studio_platform::macos::probe_stream(seconds, cursor)? {
        Some((source, report)) => println!(
            "ScreenCaptureKit {:?} {}x{} BGRA, scale {}, cursor={cursor}, requested {seconds} s\n{report}",
            source.kind, source.width, source.height, source.scale
        ),
        None => println!("Selection cancelled. No capture started."),
    }
    Ok(())
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
fn probe_macos_stream(_: u32, _: bool, _: Option<RecordingProfile>) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-video --seconds requires macOS 14+ with --features macos-capture. On Linux use --software --seconds with linux-pipewire.",
    ))
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
fn probe_video(cursor: bool) -> io::Result<()> {
    eprintln!("Choose one display or window to check one image. No file or audio will be saved.");
    match studio_platform::macos::first_frame(cursor)? {
        Some(source) => println!(
            "ScreenCaptureKit {:?} first image {}x{} pixels, scale {}, cursor={cursor}",
            source.kind, source.width, source.height, source.scale
        ),
        None => println!("Selection cancelled. No capture started."),
    }
    Ok(())
}

#[cfg(not(any(
    windows,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
)))]
fn probe_video(_: bool) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-video requires Windows Graphics Capture, macOS 14+ with --features macos-capture or Linux with --features linux-pipewire",
    ))
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn probe_software_video(cursor: bool) -> io::Result<()> {
    use studio_platform::linux::{video, with_selection};
    match with_selection(cursor, video::first_software_frame)? {
        None => println!("Selection cancelled. No capture started."),
        Some(frame) => println!(
            "PipeWire {:?} {}x{} to NV12 1280x720, conversion {:.3} ms, {}, cursor={cursor}",
            frame.source.format,
            frame.source.width,
            frame.source.height,
            frame.conversion.as_secs_f64() * 1000.0,
            source_time(frame.source.timing)
        ),
    }
    Ok(())
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn measure_video(cursor: bool, seconds: std::num::NonZeroU32) -> io::Result<()> {
    use studio_platform::linux::{video, with_selection};
    let report = with_selection(cursor, |selection, fd| {
        video::measure_software(selection, fd, seconds)
    })?;
    let Some(stats) = report else {
        println!("Selection cancelled. No capture started.");
        return Ok(());
    };
    let elapsed = stats.elapsed.as_secs_f64();
    println!(
        "PipeWire {:?} {}x{} to NV12 1280x720, cursor={cursor}. {} frames in {:.3} s ({:.2} fps)",
        stats.source.format,
        stats.source.width,
        stats.source.height,
        stats.frames,
        elapsed,
        (stats.frames - 1) as f64 / elapsed
    );
    println!(
        "Conversion mean {:.3} ms, max {:.3} ms. Missing PTS {}, non-increasing PTS {}, discontinuities {}",
        stats.conversion.wall_total.as_secs_f64() * 1000.0 / stats.frames as f64,
        stats.conversion.wall_max.as_secs_f64() * 1000.0,
        stats.missing_pts,
        stats.non_increasing_pts,
        stats.discontinuities
    );
    println!(
        "Thread CPU mean {:.3} ms, max {:.3} ms, CPU at longest conversion {:.3} ms. Over 30 fps budget {}/{}",
        stats.conversion.cpu_total.as_secs_f64() * 1000.0 / stats.frames as f64,
        stats.conversion.cpu_max.as_secs_f64() * 1000.0,
        stats.conversion.cpu_at_wall_max.as_secs_f64() * 1000.0,
        stats.conversion.over_30fps_budget,
        stats.frames
    );
    Ok(())
}

#[cfg(all(target_os = "linux", feature = "linux-portal"))]
fn probe_portal(cursor: bool) -> io::Result<()> {
    let size = studio_platform::linux::with_selection(cursor, |selection, _remote| {
        Ok(selection.logical_size)
    })?;
    match size {
        None => println!("Selection cancelled."),
        Some(logical) => println!(
            "Portal opened a PipeWire remote. Logical size {logical:?}, cursor={cursor}. No frames read."
        ),
    }
    Ok(())
}

#[cfg(not(all(target_os = "linux", feature = "linux-portal")))]
fn probe_portal(_: bool) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "probe-portal requires Linux and --features linux-portal",
    ))
}

fn stop_on_newline(reader: impl io::BufRead, signal: &Control) -> io::Result<()> {
    for byte in reader.bytes() {
        if byte? == b'\n' {
            signal.stop();
            break;
        }
    }
    Ok(())
}

#[test]
fn eof_and_partial_lines_never_trigger_an_early_stop() {
    let control = Control::default();
    for input in ["", "x", "\r"] {
        stop_on_newline(input.as_bytes(), &control).unwrap();
        assert!(!control.stop_requested());
    }
    let mut lines = &b"first\r\nnext\n"[..];
    stop_on_newline(&mut lines, &control).unwrap();
    assert!(control.stop_requested());
    assert_eq!(lines, b"next\n");
}

// Only the Windows CLI emits this line, after the worker has joined.
// Keep the path on the existing human-readable line so that non-ASCII
// destinations and spaces have no effect on the verifier.
fn windows_summary(
    outcome: studio_recorder::Outcome,
    profile: RecordingProfile,
    frames: u32,
    segment_seconds: std::num::NonZeroU32,
    missing: [u64; 2],
    both: u64,
) -> Option<String> {
    let studio_recorder::Outcome::Saved { segments } = outcome else {
        return None;
    };
    let [system, microphone] = missing;
    Some(format!(
        "Windows recording {} frames={frames} segments={segments} segment_seconds={segment_seconds} missing_system={system} missing_microphone={microphone} missing_both={both}",
        profile.name()
    ))
}

#[test]
fn windows_report_uses_submitted_frames_and_excludes_cancelled_runs() {
    use studio_recorder::Outcome;
    let render = |outcome| {
        windows_summary(
            outcome,
            RecordingProfile::FullHd30,
            63,
            std::num::NonZeroU32::MIN,
            [960, 200],
            45,
        )
    };
    assert_eq!(render(Outcome::Cancelled), None);
    assert_eq!(
        render(Outcome::Saved { segments: 3 }).unwrap(),
        "Windows recording 1080p30 frames=63 segments=3 segment_seconds=1 missing_system=960 missing_microphone=200 missing_both=45"
    );
}

// Report only after the interrupted worker has joined. The confirmed
// submission timeline excludes codec lead-in and unfinished segments.
#[cfg(target_os = "linux")]
fn linux_retry_budget(
    mode: RecordingMode,
    submitted: u32,
    published_ticks: Option<u64>,
    seconds: u32,
    remaining: u32,
) -> Option<String> {
    let fps = mode.fps();
    let step = u64::from(mode.ticks_per_frame());
    let ticks = published_ticks?;
    if submitted == 0 || remaining == 0 || !ticks.is_multiple_of(step) {
        return None;
    }
    let saved = u32::try_from(ticks / step).ok()?;
    let unconfirmed = submitted.checked_sub(saved)?;
    let retry = remaining.checked_mul(fps)?;
    let charged = seconds.checked_mul(fps)?.checked_sub(retry)?;
    let rounding = charged.checked_sub(submitted)?;
    (rounding < fps).then(|| {
        format!(
            "Linux retry budget at {fps} fps: {saved} saved, {unconfirmed} unconfirmed, {rounding} unused by whole-second rounding, up to {retry} new frames."
        )
    })
}

#[cfg(target_os = "linux")]
#[test]
fn retry_budget_separates_unconfirmed_pictures_from_whole_second_rounding() {
    for mode in RecordingMode::ALL {
        let fps = mode.fps();
        let saved = fps - fps / 30;
        let ticks = u64::from(saved) * u64::from(mode.ticks_per_frame());
        for submitted in [fps - 1, fps, fps + 1] {
            let remaining = 5 - submitted.div_ceil(fps);
            let report = linux_retry_budget(mode, submitted, Some(ticks), 5, remaining).unwrap();
            assert_eq!(
                report,
                format!(
                    "Linux retry budget at {fps} fps: {saved} saved, {} unconfirmed, {} unused by whole-second rounding, up to {} new frames.",
                    submitted - saved,
                    (fps - submitted % fps) % fps,
                    remaining * fps
                )
            );
        }
        assert!(linux_retry_budget(mode, 1, Some(0), 5, 4).is_some());
        assert!(linux_retry_budget(mode, 1, None, 5, 4).is_none());
        assert!(linux_retry_budget(mode, 1, Some(ticks), 5, 4).is_none());
        assert!(linux_retry_budget(mode, fps, Some(ticks + 1), 5, 4).is_none());
        assert!(linux_retry_budget(mode, fps, Some(ticks), 5, 3).is_none());
        assert!(linux_retry_budget(mode, fps, Some(ticks), 1, 0).is_none());
        assert!(linux_retry_budget(mode, fps, Some(ticks), u32::MAX, 4).is_none());
    }
}

// A retry has its own duration and output directory. Assess each attempt
// before capture, even if the original request spanned several segments.
fn segment_notice(limit: u32, segment: std::num::NonZeroU32) -> String {
    if segment.get() >= limit {
        let mut warning = format!(
            "An interruption could lose this entire {limit} s recording before the first MP4 is saved."
        );
        if limit > 1 {
            warning.push_str(" To save earlier, use a shorter --segment-seconds interval.");
        }
        warning
    } else {
        format!(
            "MP4 split target: {segment} s at the next keyframe. An interruption could lose the current segment."
        )
    }
}

#[test]
fn shorter_retry_can_put_the_whole_new_recording_at_risk() {
    let split = studio_core::recording::RecordingConfig::DEFAULT_SEGMENT_SECONDS;
    assert!(segment_notice(301, split).contains("MP4 split target: 300 s"));
    for limit in [300, 299] {
        let text = segment_notice(limit, split);
        assert!(text.contains(&format!("entire {limit} s recording")));
        assert!(text.contains("--segment-seconds"));
    }
    let shortest = segment_notice(1, std::num::NonZeroU32::MIN);
    assert!(shortest.contains("entire 1 s recording"));
    assert!(!shortest.contains("--segment-seconds"));
}

fn stop_report(elapsed: std::time::Duration) -> String {
    // Round up so a measurement just over five seconds never passes a
    // check against the printed value. Keep the CLI independent of locale.
    let us = elapsed.as_nanos().div_ceil(1000);
    format!("Stop to final MP4: {}.{:03} ms", us / 1000, us % 1000)
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn capture_worker_report(
    timing: Option<studio_platform::linux::audio::DispatchTiming>,
    interrupted: bool,
) -> Option<String> {
    // These two snapshots span the audio thread, not the saved video.
    // A zero wait counter can also mean kernel accounting is disabled.
    let t = timing?;
    let prefix = if interrupted { "Interrupted " } else { "" };
    let note = if t.runnable_wait_ns == 0 {
        " (kernel wait accounting may be off)"
    } else {
        ""
    };
    Some(format!(
        "{prefix}PipeWire capture worker lifetime: elapsed {} ns, CPU {} ns, runnable wait {} ns, timeslices {}{note}",
        t.elapsed.as_nanos(),
        t.runtime_ns,
        t.runnable_wait_ns,
        t.timeslices,
    ))
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn capture_worker_report_keeps_attempt_scope_and_unknown_wait() {
    use studio_platform::linux::audio::DispatchTiming;

    assert_eq!(capture_worker_report(None, false), None);
    assert_eq!(capture_worker_report(None, true), None);
    let mut t = DispatchTiming {
        elapsed: std::time::Duration::from_secs(2),
        runtime_ns: 5_000_001,
        runnable_wait_ns: 0,
        timeslices: 800,
    };
    let saved = capture_worker_report(Some(t), false).unwrap();
    assert_eq!(
        saved,
        "PipeWire capture worker lifetime: elapsed 2000000000 ns, CPU 5000001 ns, runnable wait 0 ns, timeslices 800 (kernel wait accounting may be off)"
    );
    t.runnable_wait_ns = 500_000;
    assert_eq!(
        capture_worker_report(Some(t), true).unwrap(),
        "Interrupted PipeWire capture worker lifetime: elapsed 2000000000 ns, CPU 5000001 ns, runnable wait 500000 ns, timeslices 800"
    );
}

fn report_saved_stop(control: &Control) {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let Some(line) = capture_worker_report(control.audio_worker_timing(), false) {
        println!("{line}");
    }
    if let Some(elapsed) = control.stop_to_finalization() {
        println!("{}", stop_report(elapsed));
    }
}

#[test]
fn stop_report_preserves_the_five_second_limit() {
    use std::time::Duration;
    for (ns, ms) in [
        (0, "0.000"),
        (1, "0.001"),
        (10_001_000, "10.001"),
        (4_999_999_999, "5000.000"),
        (5_000_000_000, "5000.000"),
        (5_000_000_001, "5000.001"),
    ] {
        assert_eq!(
            stop_report(Duration::from_nanos(ns)),
            format!("Stop to final MP4: {ms} ms")
        );
    }
}

// Inspect each attempt before recovery replaces its control. Keep the
// typed I/O error intact for source-specific advice and retry decisions.
fn report_interruption(control: &Control) {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let Some(line) = capture_worker_report(control.audio_worker_timing(), true) {
        eprintln!("{line}");
    }
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    {
        if let Some(report) = control.linux_aac_edit_report() {
            eprintln!("{report}");
        } else {
            if let Some(advice) = control.linux_aac_tail_advice() {
                eprintln!("{advice}");
            }
            if let Some(advice) = control.linux_aac_restart_advice() {
                eprintln!("{advice}");
            }
        }
    }
    if let Some(pictures) = control.picture_use() {
        eprintln!("{pictures}");
        if let Some(cadence) = pictures.cadence_report(control.mode()) {
            eprintln!("{cadence}");
        }
    }
    if let Some(sync) = control.file_sync_report() {
        eprintln!("{sync}");
    }
    if let Some(timing) = control.slowest_finalization() {
        eprintln!("{}", studio_recorder::finalization_report(timing));
    }
    if let Some(report) = control.published_video_report() {
        eprintln!("{report}");
    }
    if let Some(report) = control.published_mix_report() {
        eprintln!("{report}");
    }
    if let Some(report) = control.interrupted_mix() {
        eprintln!("{report}");
        if let Some(returns) = control.mix_interruption_report() {
            eprintln!("{returns}");
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn audio_restart_advice(error: &io::Error) -> Option<&'static str> {
    use studio_platform::linux::audio::AudioFailure;
    match AudioFailure::from_error(error)? {
        // The error already names the option. Devices and permissions may be fine.
        AudioFailure::ShortSlice(_) => None,
        AudioFailure::FixedMicrophone => Some(
            "Restore microphone access and check the default input. Run record-linux again with a new directory and select a screen or window. A new command does not retain the previous microphone pin.",
        ),
        AudioFailure::MicrophoneRemoved
        | AudioFailure::MicrophoneServerChanged
        | AudioFailure::MicrophoneRouteChanged => Some(
            "Check the default input before starting a new recording. Run record-linux again with a new directory and select a screen or window. A new command does not retain the previous microphone pin.",
        ),
        AudioFailure::Connect(_)
        | AudioFailure::AccessDenied(_)
        | AudioFailure::Service
        | AudioFailure::Stream(_) => Some(
            "After audio is restored, check the default playback device and microphone. Run record-linux again with a new directory and select a screen or window. A new command does not retain the previous microphone pin.",
        ),
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn manual_restart_advice_requires_a_typed_audio_failure() {
    use studio_platform::linux::audio::{AudioFailure, Endpoint};
    let error: io::Error = AudioFailure::ShortSlice(io::ErrorKind::Unsupported.into()).into();
    assert_eq!(error.kind(), io::ErrorKind::Unsupported);
    assert!(error.to_string().contains("retry without --short-audio-slice"));
    assert_eq!(audio_restart_advice(&error), None);
    for failure in [
        AudioFailure::AccessDenied(io::ErrorKind::PermissionDenied.into()),
        AudioFailure::Service,
        AudioFailure::Stream(Endpoint::System),
        AudioFailure::Stream(Endpoint::Microphone),
    ] {
        let error = io::Error::other(failure);
        let hint = audio_restart_advice(&error).unwrap();
        assert!(hint.contains("new directory"));
        assert!(hint.contains("does not retain the previous microphone pin"));
        assert!(audio_restart_advice(&io::Error::other(error.to_string())).is_none());
    }
    let fixed = io::Error::other(AudioFailure::FixedMicrophone);
    let hint = audio_restart_advice(&fixed).unwrap();
    assert!(hint.contains("check the default input"));
    assert!(hint.contains("new directory"));
    assert!(hint.contains("does not retain the previous microphone pin"));
    assert!(audio_restart_advice(&io::Error::other(fixed.to_string())).is_none());
    for failure in [
        AudioFailure::MicrophoneRemoved,
        AudioFailure::MicrophoneRouteChanged,
        AudioFailure::MicrophoneServerChanged,
    ] {
        let error = io::Error::other(failure);
        let hint = audio_restart_advice(&error).unwrap();
        assert!(hint.contains("Check the default input"));
        assert!(hint.contains("new directory"));
        assert!(hint.contains("does not retain the previous microphone pin"));
        assert!(!hint.contains("Restore microphone access"));
        assert!(audio_restart_advice(&io::Error::other(error.to_string())).is_none());
    }
    assert!(
        audio_restart_advice(&io::Error::other(
            studio_platform::DeliveryStall::Microphone
        ))
        .is_none()
    );
}

fn listen_for_enter(enabled: bool, control: Control) -> io::Result<Control> {
    if enabled {
        let signal = control.clone();
        std::thread::Builder::new()
            .name("stop-on-enter".into())
            .spawn(move || {
                if let Err(error) = stop_on_newline(io::stdin().lock(), &signal) {
                    eprintln!("Cannot read stop request: {error}");
                }
            })?;
        eprintln!("Press Enter to finish recording early. Cancel the picker if it is still open.");
    }
    Ok(control)
}

#[test]
fn stop_is_opt_in_and_cannot_be_duplicated() {
    assert!(!recording_options(&[]).unwrap().enter);
    assert!(
        recording_options(&["--stop-on-enter".into(), "--no-cursor".into()])
            .unwrap()
            .enter
    );
    assert!(recording_options(&["--stop-on-enter".into(), "--stop-on-enter".into()]).is_none());
    assert!(
        !listen_for_enter(false, Control::default())
            .unwrap()
            .stop_requested()
    );
}

#[test]
fn profile_is_fixed_before_capture_and_composes_with_stop_and_splits() {
    assert_eq!(recording_options(&[]).unwrap().mode, RecordingMode::Hd30);
    let args = [
        "--software",
        "--system-and-mic",
        "--segment-seconds",
        "15",
        "--profile",
        "1080p30",
        "--no-cursor",
        "--stop-on-enter",
    ];
    let args = args.map(Into::into);
    let (options, control) =
        recording_request(std::ffi::OsStr::new("record-linux"), &args).unwrap();
    assert_eq!(options.mode, RecordingMode::FullHd30);
    assert_eq!(options.segment.get(), 15);
    assert!(options.enter && !options.cursor);
    assert_eq!(
        listen_for_enter(false, control).unwrap().mode(),
        options.mode
    );
    assert_eq!(
        recording_options(&["--profile".into(), "720p30".into()])
            .unwrap()
            .mode,
        RecordingMode::Hd30
    );
}

struct RecordingOptions<'a> {
    aac_edits: bool,
    lock_quantum: bool,
    short_audio_slice: bool,
    slices: Option<u8>,
    encoder_nice: Option<u8>,
    trace_gaps: bool,
    same_microphone: bool,
    retry: Option<Retry<'a>>,
    cursor: bool,
    segment: std::num::NonZeroU32,
    enter: bool,
    mode: RecordingMode,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn linux_probe_options(
    options: &[std::ffi::OsString],
) -> Option<(studio_core::recording::RecordingMode, bool)> {
    use studio_core::recording::RecordingMode;
    let mut selected = None;
    let mut cursor = true;
    let mut options = options.iter();
    while let Some(flag) = options.next() {
        if flag == "--profile" && selected.is_none() {
            let value = options.next()?;
            selected = Some(
                RecordingMode::ALL
                    .into_iter()
                    .find(|mode| value == mode.name())?,
            );
        } else if flag == "--no-cursor" && cursor {
            cursor = false;
        } else {
            return None;
        }
    }
    Some((selected.unwrap_or_default(), cursor))
}

fn recording_profile(value: &std::ffi::OsStr) -> Option<RecordingProfile> {
    [RecordingProfile::Hd30, RecordingProfile::FullHd30]
        .into_iter()
        .find(|p| value == p.name())
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
impl RecordingOptions<'_> {
    fn linux_request(self, control: Control) -> Option<(Self, Control)> {
        let control = if self.short_audio_slice {
            control.with_short_audio_slice()?
        } else {
            control
        };
        let control = if self.lock_quantum {
            control.with_linux_quantum_lock()?
        } else {
            control
        };
        let control = if self.aac_edits {
            control.with_linux_aac_edits()?
        } else {
            control
        };
        Some((self, control))
    }
}

fn recording_options(options: &[std::ffi::OsString]) -> Option<RecordingOptions<'_>> {
    let mut slices = None;
    let mut aac_edits = false;
    let mut lock_quantum = false;
    let mut short_audio_slice = false;
    let mut encoder_nice = None;
    let mut trace_gaps = false;
    let mut profile = None;
    let mut enter = false;
    let mut cursor = true;
    let mut segment = None;
    let mut same_microphone = false;
    let mut retry = None;
    let mut args = options.iter();
    while let Some(flag) = args.next() {
        match flag.to_str()? {
            "--no-cursor" if cursor => cursor = false,
            "--stop-on-enter" if !enter => enter = true,
            "--trace-gaps" if !trace_gaps => trace_gaps = true,
            "--aac-edits" if !aac_edits => aac_edits = true,
            "--lock-quantum" if !lock_quantum => lock_quantum = true,
            "--short-audio-slice" if !short_audio_slice => short_audio_slice = true,
            "--encoder-nice" if encoder_nice.is_none() => {
                encoder_nice = Some(match args.next()?.to_str()? {
                    "0" => 0,
                    "5" => 5,
                    _ => return None,
                });
            }
            "--slices" if slices.is_none() => {
                slices = Some(match args.next()?.to_str()? {
                    "2" => 2,
                    "4" => 4,
                    _ => return None,
                });
            }
            "--same-microphone" if !same_microphone => same_microphone = true,
            "--retry-output" | "--retry-at-30fps" if retry.is_none() => {
                let path = Path::new(args.next()?);
                if path.file_name().is_none()
                    || path.as_os_str().as_encoded_bytes().starts_with(b"--")
                {
                    return None;
                }
                retry = Some(if flag == "--retry-at-30fps" {
                    Retry::At30Fps(path)
                } else {
                    Retry::Input(path)
                });
            }
            "--profile" if profile.is_none() => {
                let value = args.next()?;
                profile = Some(
                    RecordingMode::ALL
                        .into_iter()
                        .find(|mode| value == mode.name())?,
                );
            }
            "--segment-seconds" if segment.is_none() => {
                segment = Some(args.next()?.to_str()?.parse().ok()?);
            }
            _ => return None,
        }
    }
    let mode = profile.unwrap_or_default();
    if (encoder_nice.is_some() && (!trace_gaps || slices.is_some() || retry.is_some()))
        || (encoder_nice.is_some() && (lock_quantum || short_audio_slice))
        || (same_microphone && retry.is_none())
        || (matches!(retry, Some(Retry::At30Fps(_))) && mode.fps() != 60)
    {
        return None;
    }
    Some(RecordingOptions {
        aac_edits,
        lock_quantum,
        short_audio_slice,
        slices,
        encoder_nice,
        trace_gaps,
        same_microphone,
        retry,
        cursor,
        segment: segment
            .unwrap_or(studio_core::recording::RecordingConfig::DEFAULT_SEGMENT_SECONDS),
        enter,
        mode,
    })
}

fn recording_request<'a>(
    command: &std::ffi::OsStr,
    args: &'a [std::ffi::OsString],
) -> Option<(RecordingOptions<'a>, Control)> {
    match args {
        [flag, audio, rest @ ..]
            if (command == "record-linux" || command == "record-windows")
                && flag == "--software"
                && audio == "--system-and-mic" =>
        {
            let options = recording_options(rest)?;
            #[cfg(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))]
            if command == "record-linux" {
                use studio_platform::linux_codecs::{EncoderNice, VideoSlices};
                if let Some(nice) = options.encoder_nice {
                    let value = match nice {
                        0 => EncoderNice::Baseline,
                        5 => EncoderNice::Lower,
                        _ => return None,
                    };
                    let control = Control::linux_priority_trial(options.mode, value);
                    return options.linux_request(control);
                }
                let slices = match options.slices {
                    None => VideoSlices::PluginDefault,
                    Some(2) => VideoSlices::Two,
                    Some(4) => VideoSlices::Four,
                    _ => return None,
                };
                let control = Control::linux_software(
                    options.mode,
                    options.same_microphone.then(Default::default),
                    options.trace_gaps,
                    slices,
                );
                return options.linux_request(control);
            }
            if options.aac_edits
                || options.lock_quantum
                || options.short_audio_slice
                || options.trace_gaps
                || options.slices.is_some()
                || options.encoder_nice.is_some()
            {
                return None;
            }
            let profile = match options.mode {
                RecordingMode::Hd30 => RecordingProfile::Hd30,
                RecordingMode::FullHd30 => RecordingProfile::FullHd30,
                _ => return None,
            };
            if options.same_microphone {
                #[cfg(windows)]
                if command == "record-windows" {
                    return Some((options, Control::with_fixed_microphone(profile)));
                }
                return None;
            }
            let control = Control::with_profile(profile);
            Some((options, control))
        }
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        [flag, name, audio, rest @ ..]
            if command == "record-linux" && flag == "--require" && audio == "--system-and-mic" =>
        {
            use studio_platform::linux_codecs::hardware::Backend;
            let backend = Backend::ALL.into_iter().find(|b| name == b.factory())?;
            let options = recording_options(rest)?;
            if options.slices.is_some()
                || options.encoder_nice.is_some()
                || matches!(options.retry, Some(Retry::At30Fps(_)))
            {
                return None;
            }
            let control = Control::linux_recording_with_trace(
                options.mode,
                Some(backend),
                options.same_microphone.then(Default::default),
                options.trace_gaps,
            );
            options.linux_request(control)
        }
        _ => None,
    }
}

#[test]
fn short_audio_slice_is_explicit_and_linux_only() {
    use std::ffi::{OsStr, OsString};
    let request = |cmd: &str, flags: &[&str]| {
        let args = flags.iter().map(OsString::from).collect::<Vec<_>>();
        recording_request(OsStr::new(cmd), &args).map(|(_, control)| control)
    };
    let flags = ["--software", "--system-and-mic", "--short-audio-slice"];
    assert!(request("record-windows", &flags).is_none());
    assert!(request("record-linux", &[&flags[..], &["--short-audio-slice"]].concat()).is_none());
    let retry = [&flags[..], &["--retry-output", "next"]].concat();
    assert_eq!(
        request("record-linux", &retry).is_some(),
        cfg!(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))
    );
    for args in [
        &flags[..],
        &["--require", "vah264enc", "--system-and-mic", "--short-audio-slice"],
    ] {
        let control = request("record-linux", args);
        assert_eq!(
            control.is_some(),
            cfg!(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))
        );
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        {
            assert!(control.unwrap().short_audio_slice());
            let default = request("record-linux", &args[..args.len() - 1]).unwrap();
            assert!(!default.short_audio_slice());
        }
    }
}

#[test]
fn quantum_lock_is_explicit_and_linux_only() {
    use std::ffi::{OsStr, OsString};
    let request = |cmd: &str, flags: &[&str]| {
        let args = flags.iter().map(OsString::from).collect::<Vec<_>>();
        recording_request(OsStr::new(cmd), &args).map(|(_, control)| control)
    };
    let flags = ["--software", "--system-and-mic", "--lock-quantum"];
    assert!(request("record-windows", &flags).is_none());
    assert!(request("record-linux", &[&flags[..], &["--lock-quantum"]].concat()).is_none());
    for args in [
        &flags[..],
        &["--require", "vah264enc", "--system-and-mic", "--lock-quantum"],
    ] {
        let control = request("record-linux", args);
        assert_eq!(
            control.is_some(),
            cfg!(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))
        );
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        {
            assert!(control.unwrap().linux_quantum_lock());
            let default = request("record-linux", &args[..args.len() - 1]).unwrap();
            assert!(!default.linux_quantum_lock());
        }
    }
}

#[test]
fn linux_aac_edits_are_explicit_and_require_a_linux_recording() {
    use std::ffi::{OsStr, OsString};
    let request = |cmd: &str, flags: &[&str]| {
        let args = flags.iter().map(OsString::from).collect::<Vec<_>>();
        recording_request(OsStr::new(cmd), &args).map(|(_, control)| control)
    };
    let flags = ["--software", "--system-and-mic", "--aac-edits"];
    assert!(request("record-windows", &flags).is_none());
    assert!(request("record-linux", &[&flags[..], &["--aac-edits"]].concat()).is_none());
    for args in [
        &flags[..],
        &["--require", "vah264enc", "--system-and-mic", "--aac-edits"],
    ] {
        let control = request("record-linux", args);
        assert_eq!(
            control.is_some(),
            cfg!(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))
        );
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        assert!(control.unwrap().linux_aac_edits());
    }
}

#[test]
fn encoder_nice_requires_an_isolated_software_trace() {
    use std::ffi::{OsStr, OsString};
    let request = |cmd: &str, flags: &[&str]| {
        let args = flags.iter().map(OsString::from).collect::<Vec<_>>();
        recording_request(OsStr::new(cmd), &args).map(|(_, control)| control)
    };
    let linux = "record-linux";
    let prefix = [
        "--software",
        "--system-and-mic",
        "--trace-gaps",
        "--encoder-nice",
    ];
    for value in ["0", "5"] {
        let mut flags = prefix.to_vec();
        flags.push(value);
        let result = request(linux, &flags);
        assert_eq!(
            result.is_some(),
            cfg!(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))
        );
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        assert_eq!(
            result.unwrap().encoder_nice().unwrap().value(),
            value.parse::<i32>().unwrap()
        );
        assert!(request("record-windows", &flags).is_none());
        assert!(request(linux, &[flags.as_slice(), &["--lock-quantum"]].concat()).is_none());
        assert!(request(linux, &[flags.as_slice(), &["--short-audio-slice"]].concat()).is_none());
        for extra in [
            ["--encoder-nice", value],
            ["--slices", "2"],
            ["--retry-output", "another"],
        ] {
            assert!(request(linux, &[flags.as_slice(), &extra].concat()).is_none());
        }
    }
    assert!(request(linux, &prefix).is_none());
    for invalid in ["-5", "05", "1", "19"] {
        assert!(request(linux, &[prefix.as_slice(), &[invalid]].concat()).is_none());
    }
    assert!(
        request(
            linux,
            &["--software", "--system-and-mic", "--encoder-nice", "5"]
        )
        .is_none()
    );
    assert!(
        request(
            linux,
            &[
                "--require",
                "vah264enc",
                "--system-and-mic",
                "--trace-gaps",
                "--encoder-nice",
                "5"
            ]
        )
        .is_none()
    );
}

#[test]
fn slices_are_explicit_and_only_supported_by_linux_software_recording() {
    use std::ffi::{OsStr, OsString};
    let request = |cmd: &str, opts: &[&str]| {
        let args = opts.iter().map(OsString::from).collect::<Vec<_>>();
        recording_request(OsStr::new(cmd), &args).map(|(_, control)| control)
    };
    let linux = "record-linux";
    for n in ["2", "4"] {
        let options = [
            "--software",
            "--system-and-mic",
            "--slices",
            n,
            "--trace-gaps",
        ];
        let control = request(linux, &options);
        assert_eq!(
            control.is_some(),
            cfg!(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))
        );
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        assert_eq!(control.unwrap().software_slices().count(), n.parse().ok());
        assert!(request("record-windows", &options[..4]).is_none());
        assert!(
            request(
                linux,
                &["--require", "vah264enc", "--system-and-mic", "--slices", n]
            )
            .is_none()
        );
        assert!(
            request(
                linux,
                &[
                    "--software",
                    "--system-and-mic",
                    "--slices",
                    n,
                    "--slices",
                    n
                ]
            )
            .is_none()
        );
    }
    for value in ["", "1", "02", "3", "8", "auto"] {
        assert!(
            request(
                linux,
                &["--software", "--system-and-mic", "--slices", value]
            )
            .is_none()
        );
    }
    assert!(request(linux, &["--software", "--system-and-mic", "--slices"]).is_none());
}

#[test]
fn recording_trace_requires_linux_recording_support_and_explicit_audio_consent() {
    use std::ffi::{OsStr, OsString};
    let linux = OsStr::new("record-linux");
    let mut args = ["--software", "--system-and-mic", "--trace-gaps"]
        .map(OsString::from)
        .to_vec();
    assert!(recording_request(OsStr::new("record-windows"), &args).is_none());
    assert!(recording_request(linux, &args[1..]).is_none());
    assert!(recording_request(linux, &[args[0].clone(), args[2].clone()]).is_none());
    let supported = cfg!(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ));
    assert_eq!(recording_request(linux, &args).is_some(), supported);
    args.push("--trace-gaps".into());
    assert!(recording_request(linux, &args).is_none());
    args.pop();
    args.splice(0..1, ["--require".into(), "vah264enc".into()]);
    assert_eq!(recording_request(linux, &args).is_some(), supported);
}

#[test]
fn same_microphone_requires_native_recording_and_explicit_recovery() {
    use std::ffi::{OsStr, OsString};
    let command = OsStr::new("record-windows");
    let args = [
        "--software",
        "--system-and-mic",
        "--same-microphone",
        "--retry-output",
        "retry",
    ]
    .map(OsString::from);
    assert!(recording_request(command, &args[..3]).is_none());
    let linux = OsStr::new("record-linux");
    assert_eq!(
        recording_request(linux, &args).is_some(),
        cfg!(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))
    );
    assert!(recording_request(linux, &args[..3]).is_none());
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    {
        let mut hardware = args.to_vec();
        hardware.splice(0..1, ["--require".into(), "vah264enc".into()]);
        let (options, control) = recording_request(linux, &hardware).unwrap();
        assert!(options.same_microphone);
        assert_eq!(control.required_backend().unwrap().factory(), "vah264enc");
    }
    assert_eq!(recording_request(command, &args).is_some(), cfg!(windows));
    let mut duplicate = args.to_vec();
    duplicate.push("--same-microphone".into());
    assert!(recording_request(command, &duplicate).is_none());
    assert!(recording_request(linux, &duplicate).is_none());
    let mut missing_consent = args.to_vec();
    missing_consent.remove(1);
    assert!(recording_request(command, &missing_consent).is_none());
}

#[test]
fn windows_retry_retains_explicit_capture_options_and_requires_audio_consent() {
    use std::ffi::{OsStr, OsString};
    let command = OsStr::new("record-windows");
    let args = [
        "--software",
        "--system-and-mic",
        "--retry-output",
        "另一段 capture",
        "--profile",
        "1080p30",
        "--segment-seconds",
        "7",
        "--no-cursor",
        "--stop-on-enter",
    ]
    .map(OsString::from);
    let (options, control) = recording_request(command, &args).unwrap();
    assert_eq!(
        options.retry,
        Some(Retry::Input(Path::new("另一段 capture")))
    );
    assert_eq!(control.profile(), RecordingProfile::FullHd30);
    assert!(!options.cursor && options.enter);
    assert_eq!(options.segment.get(), 7);
    assert!(recording_request(command, &args[1..]).is_none());
    let mut missing = args.to_vec();
    missing.remove(1);
    assert!(recording_request(command, &missing).is_none());
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn linux_audio_latency(frames: &str) -> Option<studio_platform::linux::audio::AudioLatency> {
    use studio_platform::linux::audio::AudioLatency;
    match frames {
        "960" => Some(AudioLatency::Frames960),
        "1024" => Some(AudioLatency::Frames1024),
        "2048" => Some(AudioLatency::Frames2048),
        _ => None,
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn fixed_audio_latency(
    extra: &[std::ffi::OsString],
) -> Option<(studio_platform::linux::audio::AudioLatency, bool)> {
    let [pin, flag, frames, rest @ ..] = extra else {
        return None;
    };
    if pin != "--same-microphone"
        || flag != "--audio-frames"
        || !(rest.is_empty() || matches!(rest, [trace] if trace == "--trace-gaps"))
    {
        return None;
    }
    Some((linux_audio_latency(frames.to_str()?)?, !rest.is_empty()))
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn pinned_capture_latency_preserves_the_trace_choice() {
    let parse = |args: &[&str]| {
        fixed_audio_latency(
            &args
                .iter()
                .map(std::ffi::OsString::from)
                .collect::<Vec<_>>(),
        )
    };
    let pin = "--same-microphone";
    let frames = "--audio-frames";
    for size in ["960", "1024", "2048"] {
        let latency = linux_audio_latency(size).unwrap();
        assert_eq!(parse(&[pin, frames, size]), Some((latency, false)));
        assert_eq!(
            parse(&[pin, frames, size, "--trace-gaps"]),
            Some((latency, true))
        );
    }
    for args in [
        &[pin, frames][..],
        &[pin, frames, "480"],
        &[pin, frames, "0960"],
        &[pin, frames, "1024", pin],
        &[pin, frames, "960", "--trace-gaps", "--trace-gaps"],
        &[frames, "2048", pin],
    ] {
        assert_eq!(parse(args), None);
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn fixed_pulse_request(
    extra: &[std::ffi::OsString],
) -> Option<(studio_platform::linux::audio::AudioLatency, bool)> {
    let [pin, rest @ ..] = extra else { return None };
    if pin != "--same-microphone" {
        return None;
    }
    let (latency, rest) = match rest {
        [flag, frames, rest @ ..] if flag == "--audio-frames" => {
            (linux_audio_latency(frames.to_str()?)?, rest)
        }
        _ => (Default::default(), rest),
    };
    match rest {
        [pulses] if pulses == "--trace-pulses" => Some((latency, false)),
        [pulses, gaps] if pulses == "--trace-pulses" && gaps == "--trace-gaps" => {
            Some((latency, true))
        }
        _ => None,
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn fixed_pulse_request_keeps_defaults_and_rejects_conflicting_flags() {
    let parse = |flags: &[&str]| {
        fixed_pulse_request(
            &flags
                .iter()
                .map(std::ffi::OsString::from)
                .collect::<Vec<_>>(),
        )
    };
    let pin = "--same-microphone";
    let frames = "--audio-frames";
    let pulses = "--trace-pulses";
    let gaps = "--trace-gaps";
    assert_eq!(parse(&[pin, pulses]), Some((Default::default(), false)));
    assert_eq!(
        parse(&[pin, pulses, gaps]),
        Some((Default::default(), true))
    );
    for size in ["960", "1024", "2048"] {
        let request = linux_audio_latency(size).unwrap();
        assert_eq!(parse(&[pin, frames, size, pulses]), Some((request, false)));
        assert_eq!(
            parse(&[pin, frames, size, pulses, gaps]),
            Some((request, true))
        );
    }
    for flags in [
        &[pin, frames, "512", pulses][..],
        &[pin, frames, "960", gaps, pulses],
        &[pin, pulses, pulses],
        &[pin, frames, "1024", frames, "2048", pulses],
        &[frames, "2048", pulses],
        &[pin, frames, "960", pulses, gaps, gaps],
    ] {
        assert_eq!(parse(flags), None);
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn short_probe_request(
    extra: &[std::ffi::OsString],
) -> Option<(
    studio_platform::linux::audio::AudioLatency,
    bool,
    bool,
    bool,
)> {
    let (fixed, rest) = match extra {
        [pin, rest @ ..] if pin == "--same-microphone" => (true, rest),
        _ => (false, extra),
    };
    let (latency, rest) = match rest {
        [flag, frames, rest @ ..] if flag == "--audio-frames" => {
            (linux_audio_latency(frames.to_str()?)?, rest)
        }
        _ => (Default::default(), rest),
    };
    let (pulses, gaps) = match rest {
        [] => (false, false),
        [flag] if flag == "--trace-gaps" => (false, true),
        [flag] if flag == "--trace-pulses" => (true, false),
        [pulses, gaps] if pulses == "--trace-pulses" && gaps == "--trace-gaps" => (true, true),
        _ => return None,
    };
    Some((latency, fixed, pulses, gaps))
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn short_audio_slice_probe_options_keep_pin_latency_and_traces() {
    let parse = |args: &[&str]| {
        short_probe_request(
            &args
                .iter()
                .map(std::ffi::OsString::from)
                .collect::<Vec<_>>(),
        )
    };
    let pin = "--same-microphone";
    let frames = "--audio-frames";
    let gaps = "--trace-gaps";
    let pulses = "--trace-pulses";
    assert_eq!(parse(&[]), Some((Default::default(), false, false, false)));
    assert_eq!(
        parse(&[pin, gaps]),
        Some((Default::default(), true, false, true))
    );
    for size in ["960", "1024", "2048"] {
        let latency = linux_audio_latency(size).unwrap();
        assert_eq!(
            parse(&[frames, size, pulses]),
            Some((latency, false, true, false))
        );
        assert_eq!(
            parse(&[pin, frames, size, pulses, gaps]),
            Some((latency, true, true, true))
        );
    }
    for args in [
        &["--short-audio-slice"][..],
        &[pin, pin],
        &[gaps, pulses],
        &[frames],
        &[frames, "128"],
        &[pulses, pulses],
        &[frames, "960", pin],
        &[gaps, gaps],
    ] {
        assert!(parse(args).is_none());
    }
}

fn main() -> ExitCode {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let result = match args.as_slice() {
        [cmd, value, audio, rest @ ..] if cmd == "probe-av" && audio == "--system-audio" => {
            let (options, cursor) = match rest {
                [options @ .., flag] if flag == "--no-cursor" => (options, false),
                _ => (rest, true),
            };
            use studio_recorder::PulseMode;
            let (microphone, profile, pulses) = match options {
                [] => (false, None, PulseMode::Off),
                [mic] if mic == "--microphone" => (true, None, PulseMode::Off),
                [mic, pulse] if mic == "--microphone" && pulse == "--compare-pulses" => {
                    (true, None, PulseMode::Compare)
                }
                [mic, pulse] if mic == "--microphone" && pulse == "--trace-pulses" => {
                    (true, None, PulseMode::Trace)
                }
                [mic, flag, mode]
                    if mic == "--microphone"
                        && flag == "--nv12"
                        && let Some(profile) = recording_profile(mode) =>
                {
                    (true, Some(profile), PulseMode::Off)
                }
                _ => {
                    eprintln!(
                        "Usage: studio-cli probe-av <seconds> --system-audio [--microphone [--nv12 720p30|1080p30 | --compare-pulses | --trace-pulses]] [--no-cursor]"
                    );
                    return ExitCode::from(2);
                }
            };
            let Some(seconds) = macos_probe_seconds(value) else {
                eprintln!("probe-av --system-audio expects an integer from 1 to 28800.");
                return ExitCode::from(2);
            };
            if pulses != PulseMode::Off && seconds < 3 {
                eprintln!("Pulse measurement requires 3 through 28800 whole seconds.");
                return ExitCode::from(2);
            }
            probe_macos_av(seconds, cursor, microphone, profile, pulses)
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, seconds, software, audio, options @ ..]
            if cmd == "probe-av" && software == "--software" && audio == "--system-and-mic" =>
        {
            let Some((mode, cursor)) = linux_probe_options(options) else {
                eprintln!(
                    "Expected optional --profile 720p30|720p60|1080p30|1080p60 and --no-cursor."
                );
                return ExitCode::from(2);
            };
            let Some(frames) = seconds
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .and_then(|s| s.checked_mul(mode.fps()))
                .filter(|&n| n > 0)
            else {
                eprintln!("probe-av requires positive whole seconds");
                return ExitCode::from(2);
            };
            studio_recorder::probe_av_mode(mode, frames, cursor)
        }
        [cmd, args @ ..] if cmd == "record-macos" => {
            let Some(options) = record_macos::parse(args) else {
                eprintln!(
                    "Expected record-macos <new-output-directory> <1..28800 seconds> --system-and-mic [--profile 720p30|1080p30] [--no-cursor] [--require-hardware] [--segment-seconds N] [--stop-on-enter] [--retry-output <new-directory> [--same-microphone]]"
                );
                return ExitCode::from(2);
            };
            record_macos::run(options)
        }
        [cmd, path, seconds, args @ ..] if cmd == "record-linux" || cmd == "record-windows" => {
            let Some(seconds) = seconds
                .to_str()
                .and_then(|s| s.parse::<std::num::NonZeroU32>().ok())
            else {
                eprintln!("recording requires positive whole seconds");
                return ExitCode::from(2);
            };
            let Some((
                RecordingOptions {
                    same_microphone,
                    retry,
                    cursor,
                    segment,
                    enter,
                    ..
                },
                control,
            )) = recording_request(cmd, args)
            else {
                eprintln!(
                    "expected --software --system-and-mic [--no-cursor] [--profile 720p30|1080p30] [--segment-seconds N] [--stop-on-enter] [--retry-output <new-directory>]. On Windows and Linux, --retry-output also accepts --same-microphone. Linux recording builds also accept --short-audio-slice (experimental 500 us CPU slice for the audio worker, requires kernel support), --lock-quantum (hold the shared PipeWire period while capturing, which may increase playback latency), --trace-gaps for the first attempt, 720p60 or 1080p60 and --require vah264enc|vah264lpenc|nvh264enc in place of --software. Linux --software accepts --slices 2|4. Isolated --software --trace-gaps trials also accept --encoder-nice 0|5 without slices or retries. Linux --software at 60 fps accepts --retry-at-30fps <new-directory> instead of --retry-output."
                );
                return ExitCode::from(2);
            };
            if seconds.get().checked_mul(control.mode().fps()).is_none() {
                eprintln!(
                    "recording duration overflow at {} fps",
                    control.mode().fps()
                );
                return ExitCode::from(2);
            }
            if let Some(second) = retry.map(Retry::path)
                && second == Path::new(path)
            {
                eprintln!("Retry requires a separate new directory.");
                return ExitCode::from(2);
            }
            if cmd == "record-windows" && !cfg!(windows) {
                Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "record-windows requires Windows",
                ))
            } else if cmd == "record-linux"
                && !(cfg!(target_os = "linux") && studio_recorder::AVAILABLE)
            {
                Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "record-linux requires Linux with --features linux-pipewire,linux-codecs",
                ))
            } else {
                listen_for_enter(enter, control).and_then(|control| {
                    let output = Path::new(path);
                    if let Some(policy) = retry {
                        match policy {
                            Retry::Input(path) => eprintln!("On a live input timeout, select a source again to retry once in {}.", path.display()),
                            Retry::At30Fps(path) => eprintln!("On a software timing failure, retry once at {} in {}. Source selection is required.", control.profile().name(), path.display()),
                        }
                        if same_microphone {
                            #[cfg(windows)]
                            eprintln!("Retry requires the original microphone. No other microphone will be opened.");
                            #[cfg(target_os = "linux")]
                            eprintln!("Retry requires the original PipeWire microphone. A different source will be rejected.");
                        } else if cmd == "record-windows" {
                            eprintln!("Retry opens the current default microphone, which may have changed.");
                        }
                    }
                    let result = studio_recorder::with_retry_policy(
                        output, retry, seconds.get(), &control,
                        |destination, limit, current| {
                            let duration = std::num::NonZeroU32::new(limit)
                                .ok_or_else(|| io::Error::from(io::ErrorKind::InvalidInput))?;
                            eprintln!("{}", segment_notice(limit, segment));
                            match studio_recorder::record(destination, duration, segment, cursor, current)
                                .inspect_err(|_| report_interruption(current))? {
                                studio_recorder::Outcome::Cancelled => Ok(None),
                                saved => {
                                    // A replacement owns fresh counters. Never use the
                                    // original control to summarize a successful retry.
                                    report_saved_stop(current);
                                    #[cfg(all(target_os = "linux", feature = "linux-codecs", feature = "linux-pipewire"))]
                                    if let Some(report) = current.linux_aac_edit_report() {
                                        println!("{report}");
                                    } else if let Some(advice) = current.linux_aac_restart_advice() {
                                        eprintln!("{advice}");
                                    }
                                    #[cfg(windows)]
                                    if let Some(notice) = current.playback_notice() {
                                        println!("{notice}");
                                    }
                                    if let Some(pictures) = current.picture_use() {
                                        println!("{pictures}");
                                        if let Some(cadence) = pictures.cadence_report(current.mode()) {
                                            println!("{cadence}");
                                        }
                                    }
                                    if let Some(sync) = current.file_sync_report() {
                                        println!("{sync}");
                                    }
                                    if let Some(timing) = current.slowest_finalization() {
                                        println!("{}", studio_recorder::finalization_report(timing));
                                    }
                                    if cmd == "record-windows"
                                        && let Some(summary)=windows_summary(saved, current.profile(), current.frames(), segment,
                                            current.missing_audio_frames(), current.both_missing_frames()) {
                                        println!("{summary}");
                                    }
                                    Ok(Some(()))
                                }
                            }
                        },
                        |error, remaining| {
                            eprintln!("Recording interrupted: {error}");
                            if let Some(Retry::At30Fps(path)) = retry {
                                let microphone = if same_microphone { "pinned or first selected" } else { "default" };
                                eprintln!("Retrying at {} after {} submitted frames, up to {remaining} s in {}. Select a source to record system audio and the {microphone} microphone, or cancel.", control.profile().name(), control.frames(), path.display());
                                return;
                            }
                            #[cfg(target_os = "linux")]
                            if let Some(report) = linux_retry_budget(
                                control.mode(), control.frames(), control.published_submission_frames(),
                                seconds.get(), remaining,
                            ) {
                                eprintln!("{report}");
                            }
                            #[cfg(windows)]
                            if let Some(report) = control.windows_recovery_report(
                                error, seconds.get(), segment, remaining, same_microphone,
                            ) {
                                eprintln!("{report}");
                            }
                            let (hint, microphone) = if same_microphone {
                                ("Check the selected source and ensure the original microphone is connected.", "original")
                            } else {
                                (studio_recorder::input_retry_hint(error).unwrap_or("Check the inputs."), "default")
                            };
                            eprintln!("Retry after {} submitted frames, up to {remaining} s. {hint} Select a source again to record system audio and the {microphone} microphone, or cancel.", control.frames());
                        },
                    )?;
                    match result {
                        Some((path, _)) if matches!(retry, Some(Retry::At30Fps(_))) && path != output => eprintln!("Recovery saved separately at {} in {}.", control.profile().name(), path.display()),
                        // The Windows backend already reported which operation stopped.
                        None if cmd == "record-windows" => {}
                        None if control.stop_requested() => println!("Stopped before the first frame. No MP4 published."),
                        None => println!("Selection cancelled. No audio or recording started."),
                        Some((path, _)) if path != output => eprintln!("Recovery completed separately. Counts cover only the new recording."),
                        Some(_) => {}
                    }
                    Ok(())
                })
            }
        }
        #[cfg(all(target_os = "linux", feature = "linux-codecs"))]
        [cmd, options @ ..] if cmd == "probe-encoders" => return encoders::run(options),
        #[cfg(not(all(target_os = "linux", feature = "linux-codecs")))]
        [cmd, ..] if cmd == "probe-encoders" => Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "requires Linux and --features linux-codecs",
        )),
        [cmd, mode, path, options @ ..]
            if cmd == "test-h264-macos"
                || cmd == "test-encode-macos"
                || cmd == "test-segments-macos" =>
        {
            let clip = cmd != "test-h264-macos";
            let path = Path::new(path);
            let Some(profile) = recording_profile(mode) else {
                eprintln!("Expected 720p30 or 1080p30 for the macOS encoder trial.");
                return ExitCode::from(2);
            };
            if path.file_name().is_none()
                || path.as_os_str().as_encoded_bytes().starts_with(b"--")
                || (!clip
                    && path
                        .extension()
                        .is_none_or(|ext| !ext.eq_ignore_ascii_case("h264")))
                || !(options.is_empty()
                    || matches!(options, [flag] if flag == "--require-hardware"))
            {
                eprintln!(
                    "Expected a new .h264 file for test-h264-macos or a new directory for test-encode-macos or test-segments-macos, optionally followed by --require-hardware."
                );
                return ExitCode::from(2);
            }
            if cmd == "test-segments-macos" {
                record_macos::trial(path, profile, !options.is_empty())
            } else {
                #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
                {
                    if clip {
                        clip_probe::run(path, profile, !options.is_empty())
                    } else {
                        h264_probe::run(path, profile, !options.is_empty())
                    }
                }
                #[cfg(not(all(target_os = "macos", feature = "macos-codecs")))]
                {
                    let _ = profile;
                    Err(io::Error::new(
                        io::ErrorKind::Unsupported,
                        "This encoder test requires macOS with --features macos-codecs.",
                    ))
                }
            }
        }
        [cmd, path] if cmd == "test-aac-macos" => {
            let path = Path::new(path);
            if path
                .extension()
                .is_none_or(|ext| !ext.eq_ignore_ascii_case("aac"))
            {
                eprintln!("test-aac-macos expects a new .aac file.");
                return ExitCode::from(2);
            }
            #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
            {
                aac_probe::run(path)
            }
            #[cfg(not(all(target_os = "macos", feature = "macos-codecs")))]
            {
                Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "test-aac-macos requires macOS with --features macos-codecs.",
                ))
            }
        }
        #[cfg(all(target_os = "linux", feature = "linux-codecs"))]
        [cmd, options @ ..] if cmd == "check-encode-linux" => {
            let Some((mode, hardware)) = encoders::trial_options(options) else {
                eprintln!(
                    "Expected check-encode-linux [--profile 720p30|720p60|1080p30|1080p60] [--require vah264enc|vah264lpenc|nvh264enc]"
                );
                return ExitCode::from(2);
            };
            studio_recorder::check_linux_encoder(mode, hardware)
        }
        #[cfg(all(target_os = "linux", feature = "linux-codecs"))]
        [cmd, path, options @ ..] if cmd == "test-encode-linux" => {
            let path = Path::new(path);
            let Some(trial) = encoders::diagnostic_options(options).filter(|_| {
                path.file_name().is_some()
                    && !path.as_os_str().as_encoded_bytes().starts_with(b"--")
            }) else {
                eprintln!(
                    "Expected a new directory, optional --seconds 1..=60, optional --segment-seconds N, optional --profile 720p30|720p60|1080p30|1080p60 and optional --trace-scheduler or --require vah264enc|vah264lpenc|nvh264enc."
                );
                return ExitCode::from(2);
            };
            studio_recorder::test_linux_segments(
                path,
                trial.profile,
                trial.hardware,
                trial.scheduler,
                trial.seconds.unwrap_or(2),
                trial.segment_seconds,
            )
        }
        [cmd, mode, path] if cmd == "test-segments-windows" => {
            let Some(profile) = recording_profile(mode) else {
                eprintln!("Expected 720p30 or 1080p30 for the Windows segment trial.");
                return ExitCode::from(2);
            };
            let path = Path::new(path);
            if path.file_name().is_none() || path.as_os_str().as_encoded_bytes().starts_with(b"--")
            {
                eprintln!("Expected a new output directory for the Windows segment trial.");
                return ExitCode::from(2);
            }
            #[cfg(windows)]
            {
                studio_recorder::test_windows_segments(path, profile)
            }
            #[cfg(not(windows))]
            {
                let _ = profile;
                Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "test-segments-windows requires Windows Media Foundation.",
                ))
            }
        }
        #[cfg(windows)]
        [cmd, path] if cmd == "test-encode-windows" => {
            studio_recorder::test_windows(Path::new(path))
        }
        #[cfg(windows)]
        [cmd, path, lead] if cmd == "test-encode-windows" && lead == "--with-lead" => {
            studio_recorder::test_windows_with_lead(Path::new(path))
        }
        [cmd, path] if cmd == "mock" => record(&TestPattern, Path::new(path)),
        [cmd, args @ ..] if cmd == "preview-obs" => return obs_preview::run(args),
        [cmd, path, options @ ..] if cmd == "inspect-obs" => {
            let Some(options) = obs_options(options) else {
                eprintln!(
                    "expected [--canvas WIDTHxHEIGHT] [--asset-root DIRECTORY] [--repairs | --repairs-json | --save-repairs NEW.json | --summary-json | --list-images | --scene-audio INDEX | --scene-video INDEX | --scene-switch FROM TO | --scene-preview INDEX | --source-uses ID]"
                );
                return ExitCode::from(2);
            };
            inspect_obs(Path::new(path), options)
        }
        [cmd] if cmd == "probe-macos-source" => probe_macos_source(),
        [cmd] if cmd == "probe-macos-mic-access" => probe_macos_mic_access(false),
        [cmd, flag] if cmd == "probe-macos-mic-access" && flag == "--request" => {
            probe_macos_mic_access(true)
        }
        [cmd] if cmd == "probe-macos-access" => probe_macos_access(false),
        [cmd, flag] if cmd == "probe-macos-access" && flag == "--request" => {
            probe_macos_access(true)
        }
        [cmd] if cmd == "probe-portal" => probe_portal(true),
        [cmd, flag] if cmd == "probe-portal" && flag == "--no-cursor" => probe_portal(false),
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag] if cmd == "probe-video" && flag == "--software" => probe_software_video(true),
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag, cursor]
            if cmd == "probe-video" && flag == "--software" && cursor == "--no-cursor" =>
        {
            probe_software_video(false)
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag, option, value, rest @ ..]
            if cmd == "probe-video"
                && flag == "--software"
                && option == "--seconds"
                && (rest.is_empty() || matches!(rest, [cursor] if cursor == "--no-cursor")) =>
        {
            let Some(seconds) = value.to_str().and_then(|v| v.parse().ok()) else {
                eprintln!("probe-video requires positive whole seconds");
                return ExitCode::from(2);
            };
            measure_video(rest.is_empty(), seconds)
        }
        [cmd, option, value, rest @ ..] if cmd == "probe-video" && option == "--seconds" => {
            let Some(seconds) = macos_probe_seconds(value) else {
                eprintln!("probe-video --seconds expects an integer from 1 to 28800.");
                return ExitCode::from(2);
            };
            let (options, cursor) = match rest {
                [options @ .., flag] if flag == "--no-cursor" => (options, false),
                _ => (rest, true),
            };
            let profile = match options {
                [] => None,
                [flag, mode]
                    if flag == "--nv12"
                        && let Some(profile) = recording_profile(mode) =>
                {
                    Some(profile)
                }
                _ => {
                    eprintln!(
                        "Expected probe-video --seconds N [--nv12 720p30|1080p30] [--no-cursor]."
                    );
                    return ExitCode::from(2);
                }
            };
            probe_macos_stream(seconds, cursor, profile)
        }
        [cmd] if cmd == "probe-video" => probe_video(true),
        [cmd, flag] if cmd == "probe-video" && flag == "--no-cursor" => probe_video(false),
        [cmd, flag] if cmd == "probe-audio" && flag == "--microphone" => probe_macos_microphone(1),
        [cmd, flag, option, value]
            if cmd == "probe-audio" && flag == "--microphone" && option == "--seconds" =>
        {
            let Some(seconds) = macos_probe_seconds(value) else {
                eprintln!("probe-audio --microphone --seconds expects an integer from 1 to 28800.");
                return ExitCode::from(2);
            };
            probe_macos_microphone(seconds)
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag, option, value, slice, extra @ ..]
            if cmd == "probe-audio"
                && flag == "--system-and-mic"
                && option == "--seconds"
                && slice == "--short-audio-slice" =>
        {
            let Some((latency, fixed, pulses, gaps)) = short_probe_request(extra) else {
                eprintln!(
                    "Expected --short-audio-slice [--same-microphone] [--audio-frames 960|1024|2048] [--trace-pulses] [--trace-gaps]."
                );
                return ExitCode::from(2);
            };
            let min = if pulses { 3 } else { 1 };
            let Some(seconds) = value
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|s| (min..=28_800).contains(s))
            else {
                eprintln!("This audio probe requires {min} through 28800 whole seconds.");
                return ExitCode::from(2);
            };
            studio_recorder::probe_audio_short_slice(seconds, latency, fixed, pulses, gaps)
        }
        [cmd, flag] if cmd == "probe-audio" && flag == "--system-and-mic" => {
            studio_recorder::probe_audio(1)
        }
        [cmd, flag, option, value, comparison]
            if cmd == "probe-audio"
                && flag == "--system-and-mic"
                && option == "--seconds"
                && (comparison == "--compare-delays"
                    || comparison == "--compare-pulses"
                    || comparison == "--trace-pulses") =>
        {
            let pulses = comparison == "--compare-pulses";
            let trace = comparison == "--trace-pulses";
            let range = if pulses || trace { 3..=28800 } else { 1..=60 };
            let Some(seconds) = value
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|s| range.contains(s))
            else {
                eprintln!(
                    "{} requires {} through {} whole seconds.",
                    comparison.to_string_lossy(),
                    range.start(),
                    range.end()
                );
                return ExitCode::from(2);
            };
            if pulses || trace {
                #[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
                {
                    if trace {
                        studio_recorder::trace_audio_pulses(seconds)
                    } else {
                        studio_recorder::compare_audio_pulses(seconds)
                    }
                }
                #[cfg(not(any(windows, all(target_os = "linux", feature = "linux-pipewire"))))]
                {
                    let _ = seconds;
                    Err(io::Error::new(
                        io::ErrorKind::Unsupported,
                        format!(
                            "{} requires Windows or Linux with --features linux-pipewire",
                            comparison.to_string_lossy()
                        ),
                    ))
                }
            } else {
                #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                {
                    studio_recorder::compare_audio_delays(seconds)
                }
                #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
                {
                    let _ = seconds;
                    Err(io::Error::new(
                        io::ErrorKind::Unsupported,
                        format!(
                            "{} requires Linux with --features linux-pipewire",
                            comparison.to_string_lossy()
                        ),
                    ))
                }
            }
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag, option, value, extra @ ..]
            if cmd == "probe-audio"
                && flag == "--system-and-mic"
                && option == "--seconds"
                && let Some((latency, trace)) = fixed_audio_latency(extra) =>
        {
            let Some(seconds) = value
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|s| *s > 0)
            else {
                return ExitCode::from(2);
            };
            studio_recorder::probe_audio_fixed_with_latency(seconds, latency, trace)
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        [cmd, flag, option, value, extra @ ..]
            if cmd == "probe-audio"
                && flag == "--system-and-mic"
                && option == "--seconds"
                && let Some((latency, gaps)) = fixed_pulse_request(extra) =>
        {
            let Some(seconds) = value
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|s| (3..=28800).contains(s))
            else {
                eprintln!("Pulse probes require 3 through 28800 whole seconds.");
                return ExitCode::from(2);
            };
            studio_recorder::trace_audio_fixed_pulses_with_latency(seconds, latency, gaps)
        }
        [cmd, flag, option, value, extra @ ..]
            if cmd == "probe-audio"
                && flag == "--system-and-mic"
                && option == "--seconds"
                && (extra.is_empty()
                    || matches!(extra, [trace] if trace == "--trace-gaps" || trace == "--same-microphone")
                    || matches!(extra, [pin, trace] if pin == "--same-microphone" && trace == "--trace-gaps")) =>
        {
            let Some(seconds) = value
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .filter(|s| *s > 0)
            else {
                eprintln!("probe-audio requires positive whole seconds");
                return ExitCode::from(2);
            };
            if extra.is_empty() {
                studio_recorder::probe_audio(seconds)
            } else {
                #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                {
                    if extra.len() == 2 {
                        studio_recorder::trace_audio_fixed_microphone(seconds)
                    } else if extra[0] == "--same-microphone" {
                        studio_recorder::probe_audio_fixed_microphone(seconds)
                    } else {
                        studio_recorder::probe_audio_traced(seconds)
                    }
                }
                #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
                {
                    Err(io::Error::new(
                        io::ErrorKind::Unsupported,
                        "This probe option requires Linux with --features linux-pipewire",
                    ))
                }
            }
        }
        _ => {
            eprintln!(
                "Usage: studio-cli mock <new-output-directory> | preview-obs <collection.json> <scene-index> <new.png> [--canvas WIDTHxHEIGHT] [--image SOURCE FILE]... [--text-image SOURCE FILE]... [--video-image SOURCE FILE]... [--placeholder-image SOURCE FILE]... [--game-image SOURCE FILE]... [--media-image SOURCE FILE]... [--browser-image SOURCE FILE]... [--skip-browser SOURCE]... [--asset-root DIR [--use-matches] [--match SOURCE RELATIVE_PATH]...] | inspect-obs <collection.json> [--canvas WIDTHxHEIGHT] [--asset-root DIRECTORY] [--repairs | --repairs-json | --save-repairs NEW.json | --summary-json | --list-images | --scene-audio INDEX | --scene-video INDEX | --scene-switch FROM TO | --scene-preview INDEX | --source-uses ID] | probe-macos-access [--request] | probe-macos-mic-access [--request] | probe-macos-source | probe-portal [--no-cursor] | probe-video [--no-cursor] | probe-video --seconds N [--nv12 720p30|1080p30] [--no-cursor] | probe-video --software [--seconds N] [--no-cursor] | probe-av <seconds> --system-audio [--microphone [--nv12 720p30|1080p30 | --compare-pulses | --trace-pulses]] [--no-cursor] | probe-av <seconds> --software --system-and-mic [--no-cursor] [--profile 720p30|720p60|1080p30|1080p60] | probe-audio --microphone [--seconds N] | probe-audio --system-and-mic --seconds N --short-audio-slice [--same-microphone] [--audio-frames 960|1024|2048] [--trace-pulses] [--trace-gaps] | probe-audio --system-and-mic --seconds N --same-microphone [--trace-pulses] [--trace-gaps] | probe-audio --system-and-mic [--seconds N [--trace-gaps | --compare-delays | --compare-pulses | --trace-pulses]] | probe-encoders [--require <encoder> <profile> [--seconds 1..=60] [--sample <new-file.h264>]] | test-h264-macos <720p30|1080p30> <new-file.h264> [--require-hardware] | test-aac-macos <new-file.aac> | test-encode-macos <720p30|1080p30> <new-output-directory> [--require-hardware] | test-segments-macos <720p30|1080p30> <new-output-directory> [--require-hardware] | check-encode-linux [--profile 720p30|720p60|1080p30|1080p60] [--require vah264enc|vah264lpenc|nvh264enc] | test-encode-linux <new-output-directory> [--seconds 1..=60] [--segment-seconds N] [--profile 720p30|720p60|1080p30|1080p60] [--trace-scheduler | --require vah264enc|vah264lpenc|nvh264enc] | test-encode-windows <new-output-directory> [--with-lead] | test-segments-windows <720p30|1080p30> <new-output-directory> | record-macos <new-output-directory> <seconds> --system-and-mic [--profile 720p30|1080p30] [--no-cursor] [--require-hardware] [--segment-seconds N] [--stop-on-enter] [--retry-output <new-directory> [--same-microphone]] | record-linux <new-output-directory> <seconds> (--software | --require vah264enc|vah264lpenc|nvh264enc) --system-and-mic [--slices 2|4] [--trace-gaps [--encoder-nice 0|5]] [--no-cursor] [--profile 720p30|720p60|1080p30|1080p60] [--segment-seconds N] [--stop-on-enter] [(--retry-output <new-directory> | --retry-at-30fps <new-directory>) [--same-microphone]] | record-windows <new-output-directory> <seconds> --software --system-and-mic [--no-cursor] [--profile 720p30|1080p30] [--segment-seconds N] [--stop-on-enter] [--retry-output <new-directory> [--same-microphone]]"
            );
            return ExitCode::from(2);
        }
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{}: {error}", args[0].to_string_lossy());
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if args[0] == "record-linux"
                && let Some(hint) = audio_restart_advice(&error)
            {
                eprintln!("{hint}");
            }
            ExitCode::FAILURE
        }
    }
}
