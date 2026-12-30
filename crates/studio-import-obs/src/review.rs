//! A passive compatibility review. No labels or actions contain collection data.
use crate::{ImageCatalog, ImportDraft, OrderIssue, Origin, Reference, SceneImpact};
use studio_core::scene::{
    AudioRole, BlendMode, GeometryError, ImageHint, LayerLayout, Sampling, SceneItem, SourceId,
    SourceKind, TextContent,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    Converted,
    Reassign,
    Approximate,
    Unsupported,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Part {
    Canvas,
    SceneOrder(usize),
    Source,
    /// Original settings.items position, including any preceding backups.
    Item(usize),
    Filter(Vec<usize>),
    Transition(usize),
    QuickTransition(usize),
    SceneOverride(usize),
    CurrentTransition,
    ScaleFilter(usize),
    Blend(usize, crate::BlendField),
    ItemTransition(usize, crate::Visibility),
}

#[derive(Debug, serde::Serialize)]
pub struct Finding {
    pub part: Part,
    pub status: Status,
    pub reason: &'static str,
    pub action: &'static str,
}

pub(super) fn blend_notice(mode: BlendMode) -> Option<(&'static str, &'static str)> {
    let bright = "Compare bright overlaps and translucent edges with OBS.";
    Some(match mode {
        BlendMode::Normal => return None,
        BlendMode::Additive => ("AdditiveBlending", bright),
        BlendMode::Screen => ("ScreenBlending", bright),
        BlendMode::Multiply => (
            "MultiplyBlending",
            "Compare dark colors and backdrop opacity with OBS.",
        ),
        BlendMode::Lighten => ("LightenBlending", bright),
        BlendMode::Darken => (
            "DarkenBlending",
            "Check transparent gaps that can clear the background.",
        ),
    })
}

impl Finding {
    /// A missing visible layer or an unknown fit can reveal what lies beneath.
    /// Check the saved visibility within its immediate scene or group.
    pub fn needs_placement_review(layer: &SceneItem) -> bool {
        layer.visible
            && (layer.source.is_none() || matches!(layer.layout, LayerLayout::UnsupportedBounds(_)))
    }

    pub fn text_effect(effect: crate::TextEffect) -> Self {
        use crate::TextEffect::*;
        let (reason, action) = match effect {
            ChatLog => (
                "TextChatLog",
                "Restore the visible line limit before sharing to avoid exposing older messages.",
            ),
            Transform => (
                "TextCase",
                "Check capitalization against the displayed text in OBS.",
            ),
            Vertical => (
                "VerticalText",
                "Restore vertical layout and check reading order.",
            ),
            Bounds => (
                "TextBounds",
                "Recreate the text box and check wrapping and clipping.",
            ),
            Background => (
                "TextBackground",
                "Restore the background color and opacity.",
            ),
            Outline => (
                "TextOutline",
                "Restore the outline and check the outer edges.",
            ),
            Shadow => (
                "TextShadow",
                "Restore the shadow and check the outer edges.",
            ),
            Gradient => (
                "TextGradient",
                "Check the gradient direction and both endpoint colors.",
            ),
        };
        Self::new(Part::Source, Status::Unsupported, reason, action)
    }

    pub fn blend(index: usize, mode: BlendMode) -> Option<Self> {
        let (reason, action) = blend_notice(mode)?;
        Some(Self::new(
            Part::Blend(index, crate::BlendField::Type),
            Status::Approximate,
            reason,
            action,
        ))
    }

    /// Use the original, non-compacted item index for both inspection and repair.
    pub fn scale_filter(index: usize, sampling: Sampling) -> Option<Self> {
        let (reason, action) = match sampling {
            Sampling::Point => (
                "PointSampling",
                "Check sharp edges. Exact pixel boundaries may select a different neighbor on the GPU.",
            ),
            Sampling::AdaptiveBilinear => (
                "BilinearSampling",
                "Check fine details on mirrored layers and images scaled below half size.",
            ),
            Sampling::Bicubic => (
                "BicubicSampling",
                "Compare sharp edges with OBS. Mirrored layers and reductions below half size use eight bilinear samples.",
            ),
            Sampling::Lanczos => (
                "LanczosSampling",
                "Compare fine lines and halos with OBS. Mirrored layers and reductions below half size use eight bilinear samples.",
            ),
            Sampling::Area => (
                "AreaSampling",
                "Check partial pixels at cropped edges. Mirrored layers and reductions below half size use eight bilinear samples.",
            ),
            Sampling::Bilinear | Sampling::Bilinear8 => return None,
        };
        Some(Self::new(
            Part::ScaleFilter(index),
            Status::Approximate,
            reason,
            action,
        ))
    }

    fn new(part: Part, status: Status, reason: &'static str, action: &'static str) -> Self {
        Self {
            part,
            status,
            reason,
            action,
        }
    }
}

#[derive(Debug, serde::Serialize)]
pub struct SourceReview {
    #[serde(rename = "source", serialize_with = "crate::report::source_id")]
    pub id: SourceId,
    #[serde(rename = "scene_ranges")]
    pub affected: SceneImpact,
    pub review_before_output: bool,
    pub candidates: Option<usize>,
    pub findings: Vec<Finding>,
}

#[derive(Debug)]
pub struct Review {
    pub collection: Vec<Finding>,
    pub sources: Vec<SourceReview>,
}

fn source_finding(
    kind: &SourceKind,
    report: &crate::SourceReport,
    candidates: Option<usize>,
    bound: bool,
) -> Finding {
    use Status::*;
    let (status, reason, action) = match kind {
        SourceKind::Color(_) => (Converted, "SolidColor", "Keep the color and dimensions."),
        SourceKind::Scene(_) => (
            Converted,
            "SceneStructure",
            "Check individual layers below.",
        ),
        SourceKind::Group(_) => (
            Approximate,
            "NestedGroup",
            "Review group placement before flattening.",
        ),
        SourceKind::UnboundVideo(input) => {
            use studio_core::scene::VideoRole::*;
            let action = match input.role {
                Camera => "Select and authorize a local camera or video capture device.",
                Display => "Select and authorize the intended display. Check the shared area.",
                DisplayRegion => {
                    "Recreate and verify the capture region before sharing any display."
                }
                Window => "Select and authorize the intended window. Check its content.",
                Application => {
                    "Select the intended application and verify which windows it shares."
                }
                DisplayOrWindow => "Choose a display or window again in the local picker.",
            };
            (Reassign, "LocalDevice", action)
        }
        SourceKind::UnboundAudio(input) => (
            Reassign,
            "LocalDevice",
            match input.role {
                AudioRole::Microphone => {
                    "Select and authorize a local microphone. Check gain and mute."
                }
                AudioRole::System => {
                    "Select and authorize local playback audio. Check gain and mute."
                }
            },
        ),
        SourceKind::UnboundDevice => (
            Reassign,
            "LocalDevice",
            "Select and authorize a local device.",
        ),
        SourceKind::RemovedScene => (
            Unsupported,
            "RemovedScene",
            "This scene was deleted from the draft.",
        ),
        SourceKind::Unsupported if report.is_browser_placeholder() => (
            Unsupported,
            "BrowserSource",
            if report.has_unresolved_layer_effects() {
                "Resolve active effects before replacing or omitting the browser in a preview."
            } else {
                "For visible layers, use --browser-image SOURCE FILE or --skip-browser SOURCE. Check what appears behind the page."
            },
        ),
        SourceKind::Unsupported => match report.video_placeholder {
            Some(crate::VideoPlaceholder::GameCapture) => (
                Unsupported,
                "GameCapture",
                if report.has_unresolved_layer_effects() {
                    "Resolve active effects before replacing game capture."
                } else {
                    "Use --game-image SOURCE FILE for a preview. Verify the visible area."
                },
            ),
            Some(crate::VideoPlaceholder::Media) => (
                Unsupported,
                "MediaSource",
                if report.has_unresolved_layer_effects() {
                    "Resolve active effects before replacing media playback."
                } else {
                    "Use --media-image SOURCE FILE for a preview. Check timing and audio separately."
                },
            ),
            Some(crate::VideoPlaceholder::Playlist) => (
                Unsupported,
                "MediaPlaylist",
                if report.has_unresolved_layer_effects() {
                    "Resolve active effects before replacing the playlist."
                } else {
                    "Use --media-image SOURCE FILE for a preview. Check order, looping and audio separately."
                },
            ),
            None if report.is_unknown_placeholder() => (
                Unsupported,
                "UnknownSource",
                if report.has_unresolved_layer_effects() {
                    "Resolve active effects before replacing the placeholder."
                } else {
                    "Use --placeholder-image SOURCE FILE for a static preview. Check masking and visibility."
                },
            ),
            None => (
                Unsupported,
                "UnknownSource",
                "Replace this placeholder in a copy of the collection.",
            ),
        },
        SourceKind::Text(text) if text.content == TextContent::UnboundFile => (
            Reassign,
            "ExternalText",
            "Select a local text file and check its font and wrapping.",
        ),
        SourceKind::Text(_) => (
            Approximate,
            "TextLayout",
            "Check font availability and line wrapping.",
        ),
        SourceKind::Image {
            linear_alpha: true, ..
        } if bound => (
            Approximate,
            "LinearAlpha",
            "Check the edges of the bound image. Linear-light preview uses per-layer sampling and 8-bit rounding.",
        ),
        SourceKind::Image { .. } if bound => (
            Converted,
            "BoundImage",
            "Check placement of the selected image.",
        ),
        SourceKind::Image { hint, .. } => match hint {
            ImageHint::BlockedLocation => {
                (Reassign, "NonlocalImage", "Choose a local PNG or JPEG.")
            }
            ImageHint::UnsupportedFormat => {
                (Unsupported, "ImageFormat", "Replace with a PNG or JPEG.")
            }
            ImageHint::Missing => (Reassign, "EmptyImage", "Select an image file."),
            ImageHint::FileName { .. } => match candidates {
                None => (
                    Reassign,
                    "UncheckedImage",
                    "Choose an asset directory or select an image.",
                ),
                Some(0) => (Reassign, "MissingImage", "Try another asset directory."),
                Some(1) => (
                    Reassign,
                    "UnconfirmedImage",
                    "Verify and confirm the candidate.",
                ),
                Some(_) => (
                    Reassign,
                    "DuplicateImageName",
                    "Choose among the matching images.",
                ),
            },
        },
    };
    Finding::new(Part::Source, status, reason, action)
}

fn selection_finding(part: Part, target: crate::TransitionTarget) -> Finding {
    use crate::TransitionTarget::*;
    let (reason, action) = match target {
        Configured(_) => (
            "SelectedTransition",
            "Review the selected effect before output.",
        ),
        Unlisted => (
            "UnlistedTransition",
            "Check for a built-in or missing effect before output.",
        ),
        Ambiguous => (
            "AmbiguousTransition",
            "Choose among duplicate effect names before output.",
        ),
    };
    Finding::new(part, Status::Reassign, reason, action)
}

impl Finding {
    pub fn geometry(index: usize, error: GeometryError) -> Finding {
        let (reason, action) = match error {
            GeometryError::EmptyCrop => (
                "EmptyCrop",
                "Reduce cropping or adjust the bounds to retain visible pixels.",
            ),
            GeometryError::Degenerate => (
                "DegenerateLayer",
                "Check the scale and visible area of the layer.",
            ),
            GeometryError::NonFinite => (
                "GeometryOverflow",
                "Reduce the position or scale to a representable value.",
            ),
            GeometryError::InvalidBounds => ("InvalidBounds", "Set positive, finite bounds."),
        };
        Finding::new(Part::Item(index), Status::Reassign, reason, action)
    }
}

impl ImportDraft {
    /// Assess the imported structure with current session image bindings. A converted container can
    /// still have child findings that require attention.
    pub fn review(&self, assets: Option<&ImageCatalog>) -> Review {
        use Status::*;
        let mut collection = Vec::new();
        if self.project.canvas.is_none() {
            collection.push(Finding::new(
                Part::Canvas,
                Reassign,
                "UnknownCanvas",
                "Confirm the original canvas with --canvas WIDTHxHEIGHT.",
            ));
        }
        for (index, issue) in &self.order_issues {
            let reason = match issue {
                OrderIssue::Missing => "MissingScene",
                OrderIssue::Duplicate => "RepeatedScene",
                OrderIssue::Ambiguous => "AmbiguousScene",
            };
            collection.push(Finding::new(
                Part::SceneOrder(*index),
                Reassign,
                reason,
                "Confirm the scene order.",
            ));
        }
        for index in 0..self.transitions.configured.len() {
            collection.push(Finding::new(
                Part::Transition(index),
                Unsupported,
                "ConfiguredTransition",
                "Recreate this transition or skip it.",
            ));
        }
        if let Some(current) = &self.transitions.current {
            collection.push(selection_finding(Part::CurrentTransition, current.target));
        }
        for (index, quick) in self.transitions.quick.iter().enumerate() {
            let part = || Part::QuickTransition(index);
            collection.push(selection_finding(part(), quick.selection.target));
            if !quick.has_id {
                collection.push(Finding::new(
                    part(),
                    Reassign,
                    "MissingShortcutId",
                    "Recreate this shortcut or remove the unused entry.",
                ));
            }
            if quick.fade_to_black {
                collection.push(Finding::new(
                    part(),
                    Unsupported,
                    "FadeToBlack",
                    "Confirm black output and replace the shortcut before use.",
                ));
            }
        }
        for (position, scene) in self.project.order.iter().enumerate() {
            let source = self.project.scenes[scene.0].source;
            if let Some(effect) = self.transitions.overrides.get(&source) {
                collection.push(selection_finding(
                    Part::SceneOverride(position),
                    effect.target,
                ));
            }
        }
        let sources = self
            .scene_impacts()
            .into_iter()
            .enumerate()
            .map(|(i, affected)| {
                let id = SourceId(i);
                let report = &self.reports[i];
                let kind = &self.project.sources[i].kind;
                let bound = self.project.images.get(id).is_some();
                let candidates = match kind {
                    SourceKind::Image {
                        hint: hint @ ImageHint::FileName { .. },
                        ..
                    } if !bound => assets.map(|a| a.candidates(hint).len()),
                    _ => None,
                };
                let mut findings = vec![source_finding(kind, report, candidates, bound)];
                if matches!(kind, SourceKind::Text(text) if !text.antialiasing) {
                    findings.push(Finding::new(
                        Part::Source,
                        Approximate,
                        "TextAntialiasing",
                        "Check that glyph edges remain sharp with antialiasing disabled.",
                    ));
                }
                findings.extend(report.text_effects.iter().copied().map(Finding::text_effect));
                for filter in &report.filters {
                    let (reason, action) = if filter.active {
                        ("ActiveFilter", "Recreate or explicitly approve omission before output. Check masking and visibility.")
                    } else {
                        ("InactiveFilter", "Keep disabled or replace before enabling.")
                    };
                    findings.push(Finding::new(Part::Filter(filter.path.clone()), Unsupported, reason, action));
                }
                for &item in &report.scale_filter_issues {
                    findings.push(Finding::new(
                        Part::ScaleFilter(item),
                        Unsupported,
                        "ScaleFilter",
                        "Check whether default scaling is acceptable in a copy of the collection.",
                    ));
                }
                for &(item, field) in &report.blend_issues {
                    findings.push(Finding::new(
                        Part::Blend(item, field),
                        Unsupported,
                        "LayerBlending",
                        "Recreate the blending settings before preview or output.",
                    ));
                }
                for transition in &report.transitions {
                    findings.push(Finding::new(
                        Part::ItemTransition(transition.item, transition.visibility),
                        Unsupported,
                        "VisibilityTransition",
                        "Recreate the effect or confirm the visibility change before output.",
                    ));
                }
                if report.duplicate_uuid {
                    findings.push(Finding::new(
                        Part::Source,
                        Reassign,
                        "DuplicateUUID",
                        "Disambiguate the source references.",
                    ));
                }
                if matches!(report.origin, Origin::GlobalAudio(_))
                    && !matches!(kind, SourceKind::UnboundAudio(_))
                {
                    findings.push(Finding::new(
                        Part::Source,
                        Reassign,
                        "UnresolvedAudio",
                        "Select the intended global audio input.",
                    ));
                }
                let mut review_before_output = report.has_unresolved_effects()
                    || matches!(kind, SourceKind::UnboundVideo(input)
                        if input.role == studio_core::scene::VideoRole::DisplayRegion);
                if let SourceKind::Scene(scene) | SourceKind::Group(scene) = kind {
                    let mut layers = self.project.scenes[scene.0].items.iter();
                    for (index, edge) in report.items.iter().enumerate() {
                        match edge {
                            Reference::GroupBackup => continue,
                            Reference::Missing => findings.push(Finding::new(
                                Part::Item(index),
                                Reassign,
                                "MissingReference",
                                "Choose a replacement source.",
                            )),
                            Reference::Ambiguous => findings.push(Finding::new(
                                Part::Item(index),
                                Reassign,
                                "AmbiguousReference",
                                "Select the intended source.",
                            )),
                            Reference::Cycle(_) => findings.push(Finding::new(
                                Part::Item(index),
                                Unsupported,
                                "Cycle",
                                "Remove or replace the cyclic reference.",
                            )),
                            Reference::Source(_) => (),
                        }
                        let layer = layers.next().expect("one layer per original non-backup item");
                        review_before_output |= Finding::needs_placement_review(layer);
                        findings.extend(Finding::blend(index, layer.blend));
                        findings.extend(Finding::scale_filter(index, layer.sampling));
                        match layer.layout {
                            LayerLayout::NeedsCanvas => findings.push(Finding::new(
                                Part::Item(index),
                                Reassign,
                                "RelativeLayout",
                                "Confirm the original canvas to position this layer.",
                            )),
                            LayerLayout::UnsupportedBounds(_) => findings.push(Finding::new(
                                Part::Item(index),
                                Unsupported,
                                "Bounds",
                                "Recreate the layer bounds manually.",
                            )),
                            LayerLayout::Placed(_) => {
                                if let Err(error) = self.project.local_quad(layer) {
                                    review_before_output = true;
                                    findings.push(Finding::geometry(index, error));
                                }
                            }
                        }
                    }
                }
                SourceReview {
                    id,
                    affected,
                    review_before_output,
                    candidates,
                    findings,
                }
            })
            .collect();
        Review {
            collection,
            sources,
        }
    }
}
