//! Write a still only after the entire selected graph passes preview checks.
mod images;
use std::{
    ffi::OsString,
    io,
    path::{Path, PathBuf},
    process::ExitCode,
};
use studio_core::scene::{
    Canvas, ImageHint, Placeholder, PlanError, ProjectDraft, ReferenceError, SourceId, SourceKind,
};
use studio_import_obs::{Finding, PreviewError, Reference, VideoPlaceholder};

const MAX_IMAGES: usize = 256;

#[derive(Clone, Copy)]
enum Selection<'a> {
    File(&'a Path),
    Still(Replacement, &'a Path),
    SkipBrowser,
    // None requests a unique match under explicit batch approval.
    Match(Option<&'a Path>),
}

#[derive(Clone, Copy)]
enum Replacement {
    Placeholder,
    Text,
    Video,
    Browser,
    Game,
    Media,
}

pub(super) fn placeholder_flag(kind: VideoPlaceholder) -> &'static str {
    match kind {
        VideoPlaceholder::GameCapture => "--game-image",
        VideoPlaceholder::Media | VideoPlaceholder::Playlist => "--media-image",
    }
}

impl Replacement {
    fn validate(self, draft: &studio_import_obs::ImportDraft, id: SourceId) -> io::Result<()> {
        let kind = draft.project.sources.get(id.0).map(|source| &source.kind);
        let expected = match (self, kind) {
            (Self::Placeholder, Some(SourceKind::Unsupported))
                if draft.reports[id.0].is_unknown_placeholder() =>
            {
                return Ok(());
            }
            (Self::Text, Some(SourceKind::Text(_)))
            | (Self::Video, Some(SourceKind::UnboundVideo(_))) => return Ok(()),
            (Self::Browser, Some(SourceKind::Unsupported))
                if draft.reports[id.0].is_browser_placeholder() =>
            {
                return Ok(());
            }
            (Self::Game, Some(SourceKind::Unsupported))
                if draft.reports[id.0].video_placeholder == Some(VideoPlaceholder::GameCapture) =>
            {
                return Ok(());
            }
            (Self::Media, Some(SourceKind::Unsupported))
                if matches!(
                    draft.reports[id.0].video_placeholder,
                    Some(VideoPlaceholder::Media | VideoPlaceholder::Playlist)
                ) =>
            {
                return Ok(());
            }
            (Self::Placeholder, _) => "an eligible unknown placeholder",
            (Self::Text, _) => "a text source",
            (Self::Video, _) => "an unbound video input",
            (Self::Browser, _) => "a browser source",
            (Self::Game, _) => "a game capture source",
            (Self::Media, _) => "a media source or playlist",
        };
        Err(io::Error::other(format!(
            "source[{}] is not {expected}",
            id.0
        )))
    }

    fn notice(self) -> &'static str {
        match self {
            Self::Placeholder => {
                "an unsupported source. No plugin was loaded. Check masking and visibility."
            }
            Self::Text => "text. Check the visible lines, size and transparency.",
            Self::Video => "live video. No capture device was opened.",
            Self::Browser => "a browser. No page was loaded.",
            Self::Game => "game capture. No game was accessed.",
            Self::Media => "media playback. No media was played.",
        }
    }
}

fn path_arg(value: &OsString) -> Option<&Path> {
    (!value.is_empty() && !value.as_encoded_bytes().starts_with(b"--")).then(|| Path::new(value))
}

#[derive(Default)]
struct Options<'a> {
    canvas: Option<Canvas>,
    use_matches: bool,
    root: Option<&'a Path>,
    images: Vec<(SourceId, Selection<'a>)>,
}

fn options(flags: &[OsString]) -> Option<Options<'_>> {
    let mut args = flags.iter();
    let mut options = Options::default();
    while let Some(key) = args.next() {
        let flag = key.to_str()?;
        match flag {
            "--canvas" if options.canvas.is_none() => {
                options.canvas = Some(super::parse_canvas(args.next()?)?)
            }
            "--use-matches" if !options.use_matches => options.use_matches = true,
            "--asset-root" if options.root.is_none() => {
                options.root = Some(path_arg(args.next()?)?)
            }
            "--image"
            | "--match"
            | "--text-image"
            | "--video-image"
            | "--browser-image"
            | "--skip-browser"
            | "--game-image"
            | "--media-image"
            | "--placeholder-image"
                if options.images.len() < MAX_IMAGES =>
            {
                let id = SourceId(args.next()?.to_str()?.parse().ok()?);
                if options.images.iter().any(|(key, _)| *key == id) {
                    return None;
                }
                if flag == "--skip-browser" {
                    options.images.push((id, Selection::SkipBrowser));
                    continue;
                }
                let path = path_arg(args.next()?)?;
                let selection = match flag {
                    "--match" => Selection::Match(Some(path)),
                    "--placeholder-image" => Selection::Still(Replacement::Placeholder, path),
                    "--text-image" => Selection::Still(Replacement::Text, path),
                    "--video-image" => Selection::Still(Replacement::Video, path),
                    "--browser-image" => Selection::Still(Replacement::Browser, path),
                    "--game-image" => Selection::Still(Replacement::Game, path),
                    "--media-image" => Selection::Still(Replacement::Media, path),
                    _ => Selection::File(path),
                };
                options.images.push((id, selection));
            }
            _ => return None,
        }
    }
    let needs_root = options.use_matches
        || options
            .images
            .iter()
            .any(|(_, s)| matches!(s, Selection::Match(_)));
    (needs_root == options.root.is_some()).then_some(options)
}

fn image_hint(project: &ProjectDraft, id: SourceId) -> io::Result<&ImageHint> {
    match project.sources.get(id.0).map(|source| &source.kind) {
        Some(SourceKind::Image { hint, .. }) => Ok(hint),
        _ => Err(io::Error::other(format!(
            "source[{}] is not an image source",
            id.0
        ))),
    }
}

fn manual_image(id: SourceId, hint: &ImageHint) -> Option<String> {
    let reason = match hint {
        ImageHint::FileName { .. } => return None,
        ImageHint::Missing => "empty location",
        ImageHint::BlockedLocation => "automatic matching blocked",
        ImageHint::UnsupportedFormat => "unsupported file format",
    };
    Some(format!(
        "source[{0}] needs --image {0} FILE ({reason})",
        id.0
    ))
}

// Only return paths from the catalog. Neither the collection hint nor a
// command-line relative path may be joined directly to the selected root.
fn select_candidate<'a>(
    index: usize,
    relative: Option<&Path>,
    candidates: &'a [PathBuf],
) -> Result<&'a Path, String> {
    match (relative, candidates) {
        (Some(path), list) => list
            .binary_search_by(|p| p.as_path().cmp(path))
            .map(|i| list[i].as_path())
            .map_err(|_| format!(
                "source[{index}] has no such candidate. Check --list-images and select --match {index} RELATIVE_PATH or --image {index} FILE."
            )),
        (None, [only]) => Ok(only),
        (None, []) => Err(format!(
            "source[{index}] has no local match. Select --image {index} FILE."
        )),
        (None, many) => Err(format!(
            "source[{index}] has {} candidates. Check --list-images and select --match {index} RELATIVE_PATH.",
            many.len()
        )),
    }
}

fn resolve(
    project: &ProjectDraft,
    position: usize,
    mut required: Vec<SourceId>,
    mut options: Options<'_>,
) -> io::Result<Vec<(SourceId, PathBuf)>> {
    // Check every target before scanning. Finish all lookups before decoding.
    let mut manual = Vec::new();
    for &(id, selection) in &options.images {
        let hint = image_hint(project, id)?;
        if matches!(selection, Selection::Match(_))
            && let Some(message) = manual_image(id, hint)
        {
            manual.push(message);
        }
    }
    required.retain(|id| !options.images.iter().any(|(key, _)| key == id));
    if options.images.len() + required.len() > MAX_IMAGES {
        return Err(io::Error::other("at most 256 image sources per preview"));
    }
    let mut eligible = Vec::new();
    for id in required {
        if let Some(message) = manual_image(id, image_hint(project, id)?) {
            manual.push(message);
        } else {
            eligible.push(id);
        }
    }
    if !options.use_matches && !eligible.is_empty() {
        let missing = eligible
            .iter()
            .map(|id| format!("--image {} FILE", id.0))
            .collect::<Vec<_>>()
            .join(" ");
        let batch = if options.root.is_some() {
            "--use-matches"
        } else {
            "--asset-root DIR --use-matches"
        };
        manual.push(format!("Add {missing} or use {batch} for unique matches."));
    }
    if !manual.is_empty() {
        return Err(io::Error::other(format!(
            "scene[{position}] needs local images. {}",
            manual.join("\n")
        )));
    }
    options
        .images
        .extend(eligible.into_iter().map(|id| (id, Selection::Match(None))));
    let assets = options
        .root
        .filter(|_| {
            options
                .images
                .iter()
                .any(|(_, s)| matches!(s, Selection::Match(_)))
        })
        .map(|root| crate::obs_assets::scan(root).map(|catalog| (root, catalog)))
        .transpose()?;
    let mut files = Vec::new();
    let mut issues = Vec::new();
    for (id, selection) in options.images {
        let path = match selection {
            Selection::File(path) | Selection::Still(_, path) => path.to_owned(),
            Selection::SkipBrowser => continue,
            Selection::Match(relative) => {
                let (root, catalog) = assets.as_ref().expect("match requires an asset root");
                let hint = image_hint(project, id)?;
                match select_candidate(id.0, relative, catalog.candidates(hint)) {
                    Ok(entry) => root.join(entry),
                    Err(message) => {
                        issues.push((id.0, message));
                        continue;
                    }
                }
            }
        };
        files.push((id, path));
    }
    if !issues.is_empty() {
        issues.sort_unstable_by_key(|(index, _)| *index);
        let messages = issues
            .into_iter()
            .map(|(_, message)| message)
            .collect::<Vec<_>>();
        return Err(io::Error::other(messages.join("\n")));
    }
    Ok(files)
}

fn preview_error(
    position: usize,
    err: PreviewError,
    reports: &[studio_import_obs::SourceReport],
) -> io::Error {
    match err {
        PreviewError::Plan(PlanError::CanvasRequired) => {
            io::Error::other("confirm the original canvas with --canvas WIDTHxHEIGHT")
        }
        PreviewError::Plan(PlanError::InvalidPosition(_)) => {
            io::Error::other("unknown scene index, check inspect-obs for scene order")
        }
        PreviewError::Plan(PlanError::LayerLimit | PlanError::DepthLimit) => io::Error::other(
            "preview exceeds the scene complexity limit. Reduce nesting or repeated layers in a copy.",
        ),
        PreviewError::Layer {
            container,
            item,
            source,
            reason,
        } => {
            let still;
            let repair = match reason {
                Placeholder::Geometry(error) => Finding::geometry(item, error).action,
                Placeholder::UnsupportedBounds(_) => "Recreate the unsupported bounds in a copy.",
                Placeholder::UnsupportedSource
                    if reports
                        .get(source.0)
                        .is_some_and(|r| r.is_unknown_placeholder()) =>
                {
                    still = format!(
                        "Static preview does not support this source. Use --placeholder-image {} FILE to preview a still.",
                        source.0
                    );
                    &still
                }
                Placeholder::UnsupportedSource => {
                    "Static preview does not support this source. Replace it with an image in a copy."
                }
                Placeholder::UnknownSize => {
                    "Cannot determine layer size. Check source dimensions and all group members, including hidden layers."
                }
                Placeholder::MissingSource => "Select a replacement source in a copy.",
                Placeholder::GroupOverflow { .. } => "Fit the layer inside its group in a copy.",
            };
            io::Error::other(format!(
                "scene[{position}] source[{}] item[{item}] uses source[{}]. {repair} Run inspect-obs with --repairs",
                container.0, source.0
            ))
        }
        PreviewError::Render(ReferenceError::PixelLimit) => io::Error::other(
            "preview exceeds the canvas pixel budget. Try a smaller canvas or fewer nested scenes in a copy of the collection.",
        ),
        PreviewError::Render(ReferenceError::SampleLimit) => io::Error::other(
            "preview exceeds the layer sampling budget. Hide overlapping layers or disable explicit bilinear scaling on mirrored or reduced layers in a copy of the collection.",
        ),
        PreviewError::BrokenReference {
            container,
            item,
            reference,
        } => {
            let repair = match reference {
                Reference::Cycle(target) => format!(
                    "forms a cycle with source[{target}]. Remove or replace this reference in a copy."
                ),
                Reference::Ambiguous => {
                    "matches multiple sources. Select a unique source in a copy.".into()
                }
                _ => "has no matching source. Choose a replacement in a copy.".into(),
            };
            io::Error::other(format!(
                "scene[{position}] source[{}] item[{item}] {repair} Run inspect-obs with --repairs",
                container.0
            ))
        }
        PreviewError::VideoPlaceholder {
            container,
            item,
            source,
            kind,
        } => io::Error::other(format!(
            "scene[{position}] source[{}] item[{item}] uses unsupported {kind:?} source[{id}]. Use {} {id} FILE for a static preview.",
            container.0,
            placeholder_flag(kind),
            id = source.0
        )),
        PreviewError::Browser {
            container,
            item,
            source,
        } => io::Error::other(format!(
            "scene[{position}] source[{}] item[{item}] uses browser source[{id}]. Use --browser-image {id} FILE or --skip-browser {id}. Check what appears behind the page.",
            container.0,
            id = source.0
        )),
        PreviewError::UnboundVideo {
            container,
            item,
            source,
            role,
        } => io::Error::other(format!(
            "scene[{position}] source[{}] item[{item}] uses unbound {role:?} source[{id}]. Run inspect-obs with --scene-video {position} to list inputs. Use --video-image {id} FILE for a static preview.",
            container.0,
            id = source.0
        )),
        PreviewError::GroupOverflow { source, item } => io::Error::other(format!(
            "source[{}] item[{item}] extends outside the group. In a copy, fit this layer inside its bounds or enable crop to bounds before previewing.",
            source.0
        )),
        PreviewError::TextSources(ids) => {
            if ids.len() > MAX_IMAGES {
                return io::Error::other(
                    "too many visible text sources. Simplify the scene in a copy.",
                );
            }
            let missing = ids
                .iter()
                .map(|id| format!("--text-image {} FILE", id.0))
                .collect::<Vec<_>>()
                .join(" ");
            io::Error::other(format!(
                "scene[{position}] needs stills for text. Check the visible lines and effects with inspect-obs --repairs, then add {missing}."
            ))
        }
        PreviewError::ReviewRequired(id) => io::Error::other(format!(
            "source[{}] requires review of missing effects. Run inspect-obs with --repairs",
            id.0
        )),
        PreviewError::Plan(_) | PreviewError::Render(_) => io::Error::other(format!(
            "scene[{position}] could not be rendered. Check scene references and layer placement with inspect-obs --repairs"
        )),
    }
}

fn save(input: &Path, position: usize, output: &Path, options: Options<'_>) -> io::Result<()> {
    if !output
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("png"))
    {
        return Err(io::Error::other("expected a new .png file"));
    }
    let mut draft = super::read_collection(input, options.canvas)?;
    // Mark replacements as missing images in this disposable draft. The
    // visible graph must pass effect checks before we can hide any browser.
    let mut substitutions = Vec::new();
    let mut skipped = Vec::new();
    for &(id, selection) in &options.images {
        match selection {
            Selection::Still(replacement, _) => {
                replacement.validate(&draft, id)?;
                substitutions.push((id, replacement));
            }
            Selection::SkipBrowser => {
                Replacement::Browser.validate(&draft, id)?;
                skipped.push(id);
            }
            _ => continue,
        }
        draft.project.sources[id.0].kind = SourceKind::Image {
            hint: ImageHint::Missing,
            linear_alpha: false,
        };
    }
    let preview_error = |err| preview_error(position, err, &draft.reports);
    let required = draft.preview_images(position).map_err(preview_error)?;
    for id in substitutions.iter().map(|(id, _)| id).chain(&skipped) {
        if !required.contains(id) {
            return Err(io::Error::other(format!(
                "source[{}] is not visible in scene[{position}]",
                id.0
            )));
        }
    }
    let files = resolve(&draft.project, position, required, options)?;
    if !skipped.is_empty() {
        // Keep the original item indices for diagnostics. An unsized hidden
        // group member still prevents us from inventing a group extent.
        let hidden: std::collections::HashSet<_> = skipped.iter().copied().collect();
        for scene in &mut draft.project.scenes {
            for item in &mut scene.items {
                if item.source.is_some_and(|id| hidden.contains(&id)) {
                    item.visible = false;
                }
            }
        }
    }
    images::bind(&mut draft.project, files)?;
    let preview = draft
        .static_preview_with_notes(position)
        .map_err(preview_error)?;
    let frame = &preview.frame;
    let width = frame.canvas.width.get();
    let height = frame.canvas.height.get();
    super::save_new(output, |file| {
        let mut encoder = png::Encoder::new(file, width, height);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        let mut writer = encoder.write_header()?;
        writer.write_image_data(frame.pixels.as_flattened())?;
        writer.finish()?;
        Ok(())
    })?;
    for id in skipped {
        eprintln!(
            "source[{}] browser omitted from this preview. No page was loaded.",
            id.0
        );
    }
    for (id, replacement) in substitutions {
        eprintln!(
            "source[{}] uses a still image in place of {}",
            id.0,
            replacement.notice()
        );
    }
    for (reason, hint) in preview.blend_notices() {
        eprintln!("scene[{position}] {reason} approximates OBS blending. {hint}");
    }
    if preview.uses_area {
        eprintln!(
            "scene[{position}]: AreaSampling approximates OBS scaling. Check partially covered pixels at image edges."
        );
    }
    if preview.uses_lanczos {
        eprintln!(
            "scene[{position}]: LanczosSampling approximates OBS scaling. Check fine lines and halos near sharp edges."
        );
    }
    if preview.uses_bicubic {
        eprintln!(
            "scene[{position}]: BicubicSampling approximates OBS scaling. Check sharp edges and transparent details."
        );
    }
    if preview.uses_bilinear8 {
        eprintln!(
            "scene[{position}]: BilinearSampling uses eight samples per pixel. Check fine detail on mirrored or reduced layers against OBS."
        );
    }
    if preview.uses_point_sampling {
        eprintln!(
            "scene[{position}]: PointSampling may select a different neighbor at exact pixel boundaries. Check sharp edges against OBS."
        );
    }
    println!(
        "scene[{position}] {width}x{height} RGBA PNG, static preview without scene transitions"
    );
    Ok(())
}

pub fn run(args: &[OsString]) -> ExitCode {
    let usage = || {
        eprintln!(
            "expected preview-obs <collection.json> <scene-index> <new.png> [--canvas WIDTHxHEIGHT] [--image SOURCE FILE]... [--text-image SOURCE FILE]... [--video-image SOURCE FILE]... [--placeholder-image SOURCE FILE]... [--game-image SOURCE FILE]... [--media-image SOURCE FILE]... [--browser-image SOURCE FILE]... [--skip-browser SOURCE]... [--asset-root DIR [--use-matches] [--match SOURCE RELATIVE_PATH]...]"
        );
        ExitCode::from(2)
    };
    let [input, index, output, flags @ ..] = args else {
        return usage();
    };
    let Some(position) = index.to_str().and_then(|n| n.parse::<usize>().ok()) else {
        return usage();
    };
    let Some(options) = options(flags) else {
        return usage();
    };
    match save(Path::new(input), position, Path::new(output), options) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("preview-obs: {error}");
            ExitCode::FAILURE
        }
    }
}
