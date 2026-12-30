//! Read-only OBS collection diagnostics. No media or URLs are opened.

mod assets;
pub use assets::ImageCatalog;
mod audit;
mod draft;
mod impact;
pub use impact::{
    InputChange, PreviewInputs, PreviewNeed, SceneImpact, SceneInput, SourcePlacement, SourceUses,
    SwitchInput,
};
mod layout;
mod preview;
pub use preview::{PreviewError, StaticPreview};
mod report;
mod review;
mod settings;
mod summary;
mod transitions;
pub use audit::*;
pub use draft::*;
pub use review::{Finding, Part, Review, SourceReview, Status};
use serde_json::Value;
pub use transitions::*;

pub const MAX_BYTES: usize = 1024 * 1024;
use studio_core::{SceneDraft, scene::Canvas};

#[derive(Debug, PartialEq)]
pub struct SceneIndex {
    pub scenes: Vec<SceneDraft>,
    /// Indices into the original sources array.
    pub unnamed_scenes: Vec<usize>,
}

#[derive(Debug, PartialEq, Eq)]
pub enum ImportError {
    TooLarge,
    InvalidJson,
    InvalidVersion,
    UnsupportedVersion(u64),
    InvalidCanvas,
    InvalidSceneCanvas(usize),
    MissingSources,
    InvalidSource(usize),
    InvalidFilter(usize, Vec<usize>),
    InvalidSetting(usize, &'static str),
    InvalidItems(usize),
    InvalidItem(usize, usize),
    InvalidTransitions,
    InvalidTransition(usize),
    InvalidQuickTransitions,
    InvalidQuickTransition(usize),
    InvalidTransitionOverride(usize),
    InvalidCurrentTransition,
    InvalidItemTransition(usize, usize, Visibility),
    InvalidTransform(usize, usize, &'static str),
    InvalidSceneOrder,
    InvalidGroups,
    InvalidAudio(&'static str),
    InvalidGroup(usize),
    ExpansionLimit(usize),
    LimitExceeded,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Origin {
    Source(usize),
    Group(usize),
    GlobalAudio(&'static str),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    Legacy,
    Absolute,
    Relative,
}

fn dimensions(x: &Value, y: &Value) -> Option<Canvas> {
    Canvas::new(x.as_u64()?.try_into().ok()?, y.as_u64()?.try_into().ok()?)
}

struct Collection {
    format: Format,
    canvas: Option<Canvas>,
    origins: Vec<Origin>,
    sources: Vec<Value>,
    transitions: SceneTransitions,
    order: Vec<Value>,
}

fn parse(input: &[u8]) -> Result<Collection, ImportError> {
    if input.len() > MAX_BYTES {
        return Err(ImportError::TooLarge);
    }
    let mut document: Value =
        serde_json::from_slice(input).map_err(|_| ImportError::InvalidJson)?;
    let mut stack = vec![(&document, 0)];
    let mut count = 0;
    while let Some((value, depth)) = stack.pop() {
        count += 1;
        if count > 50_000 || depth > 48 {
            return Err(ImportError::LimitExceeded);
        }
        match value {
            Value::String(text) if text.len() > 65536 => return Err(ImportError::LimitExceeded),
            Value::Array(items) => stack.extend(items.iter().map(|v| (v, depth + 1))),
            Value::Object(map) => {
                if map.keys().any(|k| k.len() > 65536) {
                    return Err(ImportError::LimitExceeded);
                }
                stack.extend(map.values().map(|v| (v, depth + 1)));
            }
            _ => {}
        }
    }
    let format = match document.get("version") {
        None => Format::Legacy,
        Some(v) => match v.as_u64().ok_or(ImportError::InvalidVersion)? {
            1 => Format::Absolute,
            2 => Format::Relative,
            n => return Err(ImportError::UnsupportedVersion(n)),
        },
    };
    let canvas = document
        .get("resolution")
        .map(|res| dimensions(&res["x"], &res["y"]).ok_or(ImportError::InvalidCanvas))
        .transpose()?;
    let Some(Value::Array(mut sources)) = document.get_mut("sources").map(Value::take) else {
        return Err(ImportError::MissingSources);
    };
    let order = match document.get_mut("scene_order").map(Value::take) {
        Some(Value::Array(order)) => order,
        None => Vec::new(),
        _ => return Err(ImportError::InvalidSceneOrder),
    };
    let mut origins: Vec<_> = (0..sources.len()).map(Origin::Source).collect();
    if let Some(groups) = document.get_mut("groups").map(Value::take) {
        let Value::Array(groups) = groups else {
            return Err(ImportError::InvalidGroups);
        };
        for (i, group) in groups.into_iter().enumerate() {
            if group["id"] != "group" {
                return Err(ImportError::InvalidGroup(i));
            }
            origins.push(Origin::Group(i));
            sources.push(group);
        }
    }
    for slot in [
        "DesktopAudioDevice1",
        "DesktopAudioDevice2",
        "AuxAudioDevice1",
        "AuxAudioDevice2",
        "AuxAudioDevice3",
        "AuxAudioDevice4",
    ] {
        if let Some(device) = document.get_mut(slot).map(Value::take) {
            if !device.is_object()
                || matches!(device["id"].as_str(), None | Some("scene" | "group"))
            {
                return Err(ImportError::InvalidAudio(slot));
            }
            origins.push(Origin::GlobalAudio(slot));
            sources.push(device);
        }
    }
    Ok(Collection {
        transitions: transitions::read_collection(&document, &sources)?,
        format,
        canvas,
        sources,
        order,
        origins,
    })
}

pub fn index_scenes(input: &[u8]) -> Result<SceneIndex, ImportError> {
    let import = draft(input)?;
    let mut scenes = import
        .project
        .scenes
        .into_iter()
        .map(Some)
        .collect::<Vec<_>>();
    let mut index = SceneIndex {
        scenes: Vec::new(),
        unnamed_scenes: Vec::new(),
    };
    for id in import.project.order {
        let scene = scenes[id.0].take().unwrap();
        if scene.name.is_empty() {
            index.unnamed_scenes.push(scene.source.0);
        } else {
            index.scenes.push(scene);
        }
    }
    Ok(index)
}
