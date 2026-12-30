//! Inert editing data. Draft-local IDs are independent of scene order,
//! display names, device identifiers and the order of items within a scene.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Canvas {
    pub width: std::num::NonZeroU32,
    pub height: std::num::NonZeroU32,
}

impl Canvas {
    pub fn new(width: u32, height: u32) -> Option<Self> {
        Some(Self {
            width: width.try_into().ok()?,
            height: height.try_into().ok()?,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct SourceId(pub usize);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct SceneId(pub usize);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct SceneItemId(pub usize);

/// A solid source has its own size, independent of the scene canvas.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SolidColor {
    pub size: Canvas,
    /// Straight (unpremultiplied) red, green, blue and alpha bytes.
    pub rgba: [u8; 4],
}

#[derive(Debug, PartialEq, Eq)]
pub enum TextContent {
    Inline(String),
    /// No file was opened. Requires a new, explicit local selection.
    UnboundFile,
}

#[derive(Debug, PartialEq, Eq)]
pub struct BasicText {
    pub content: TextContent,
    /// Absent if the original family depended on the source platform.
    pub family: Option<String>,
    pub style: String,
    pub size: std::num::NonZeroU32,
    /// Whether the source requests smoothed glyph edges.
    pub antialiasing: bool,
    pub bold: bool,
    pub italic: bool,
    pub underline: bool,
    pub strikeout: bool,
    /// Straight foreground RGBA, with an optional second gradient endpoint.
    pub rgba: [u8; 4],
    pub end_rgba: Option<[u8; 4]>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ImageFormat {
    Png,
    Jpeg,
}

/// Asset hints are inert. Never resolve the filename against the working directory.
#[derive(Debug, PartialEq, Eq)]
pub enum ImageHint {
    FileName { name: String, format: ImageFormat },
    Missing,
    BlockedLocation,
    UnsupportedFormat,
}

#[derive(Debug, PartialEq)]
pub enum SourceKind {
    Scene(SceneId),
    Group(SceneId),
    /// Reserved ID of a deleted scene. Cannot be placed again.
    RemovedScene,
    UnboundDevice,
    UnboundVideo(VideoInput),
    /// Audio-only endpoint. No platform handle or saved device identity.
    UnboundAudio(AudioInput),
    Image {
        hint: ImageHint,
        linear_alpha: bool,
    },
    Color(SolidColor),
    Text(Box<BasicText>),
    Unsupported,
}

#[derive(Debug, PartialEq)]
pub struct DraftSource {
    pub name: Option<String>,
    pub kind: SourceKind,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Alignment {
    Start,
    Center,
    End,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Crop {
    pub left: u32,
    pub top: u32,
    pub right: u32,
    pub bottom: u32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BoundsMode {
    Stretch,
    Fit,
    Fill,
    Width,
    Height,
    ShrinkOnly,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Bounds {
    pub mode: BoundsMode,
    pub size: [f32; 2],
    pub alignment: [Alignment; 2],
    pub clip: bool,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Transform {
    pub bounds: Option<Bounds>,
    /// Anchor position in local canvas pixels, increasing right and down.
    pub position: [f32; 2],
    pub scale: [f32; 2],
    pub rotation_degrees: f32,
    pub anchor: [Alignment; 2],
    pub crop: Crop,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum LayerLayout {
    Placed(Transform),
    NeedsCanvas,
    UnsupportedBounds(u32),
}

/// Sampling for this placement of an image or child scene.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Sampling {
    #[default]
    Bilinear,
    /// Resolve to Bilinear8 below half scale on either signed axis.
    AdaptiveBilinear,
    /// Cubic convolution with Bilinear at unit scale and Bilinear8 below half scale on either signed axis.
    Bicubic,
    /// Normalized Lanczos-3, with the same signed scale rules as Bicubic.
    Lanczos,
    /// Average covered texel areas, using the signed scale rules of Bicubic.
    Area,
    /// Average eight bilinear samples over the output pixel footprint.
    Bilinear8,
    Point,
}

/// A placement controls how its premultiplied pixels combine with the
/// background. Reusing a source does not share its blend mode.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum BlendMode {
    #[default]
    Normal,
    Additive,
    Screen,
    Multiply,
    Lighten,
    Darken,
}

#[derive(Clone, Debug, PartialEq)]
pub struct SceneItem {
    /// Placement strength from 0 (no effect) to 255 (full blend).
    /// Independent of the source's own alpha and other uses of it.
    pub opacity: u8,
    pub blend: BlendMode,
    pub sampling: Sampling,
    pub layout: LayerLayout,
    pub id: SceneItemId,
    /// An unresolved or cyclic reference remains an inert placeholder.
    pub source: Option<SourceId>,
    pub visible: bool,
    pub locked: bool,
}

#[derive(Debug, PartialEq)]
pub struct SceneDraft {
    pub custom_canvas: Option<Canvas>,
    pub name: String,
    pub source: SourceId,
    pub items: Vec<SceneItem>,
}

/// Intended selection only. No display, window, camera or portal identifier.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VideoRole {
    Camera,
    Display,
    DisplayRegion,
    Window,
    Application,
    /// A unified picker did not record which kind was selected.
    DisplayOrWindow,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VideoInput {
    pub role: VideoRole,
    /// None if the collection did not specify cursor visibility.
    pub cursor: Option<bool>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AudioRole {
    System,
    Microphone,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AudioScope {
    Global,
    Scene,
}

/// Stored once on the source, even when a global input is also a scene item.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct AudioInput {
    pub scope: AudioScope,
    pub role: AudioRole,
    pub gain: f32,
    pub muted: bool,
}

#[derive(Debug, Default, PartialEq)]
pub struct ProjectDraft {
    /// Missing dimensions require confirmation before rendering.
    pub canvas: Option<Canvas>,
    /// Explicit session bindings. Original image hints remain unchanged.
    pub images: ImageBindings,
    /// Indexed by SourceId, shared across scenes.
    pub sources: Vec<DraftSource>,
    /// Indexed by SceneId, including nested groups.
    pub scenes: Vec<SceneDraft>,
    /// User-facing scene list. Groups have no entry here.
    pub order: Vec<SceneId>,
}

impl ProjectDraft {
    /// Global inputs are independent of scene switches. No device is bound.
    pub fn global_audio(&self) -> impl Iterator<Item = (SourceId, &AudioInput)> {
        self.sources
            .iter()
            .enumerate()
            .filter_map(|(i, source)| match &source.kind {
                SourceKind::UnboundAudio(audio) if audio.scope == AudioScope::Global => {
                    Some((SourceId(i), audio))
                }
                _ => None,
            })
    }
}

mod editor;
pub use editor::{EditError, LayerEdit, SceneCreationError, SceneEditor, SceneRemovalError};

mod images;
pub use images::{BindingError, ImageBindings, MAX_BOUND_PIXELS, StaticImage};

mod geometry;
pub use geometry::{GeometryError, LayerQuad};

mod plan;
pub use plan::{
    DrawCommand, DrawKind, MAX_PLAN_DEPTH, MAX_PLAN_LAYERS, Placeholder, PlanError, RenderPass,
    RenderPlan,
};

mod reference;
pub use reference::{ReferenceError, ReferenceFrame};
