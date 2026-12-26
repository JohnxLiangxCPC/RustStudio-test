//! Inspect only metadata. Transition settings may contain private media paths.
use crate::ImportError;
use serde_json::Value;
use std::collections::HashMap;
use studio_core::scene::SourceId;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Visibility {
    Show,
    Hide,
}

impl Visibility {
    pub fn field(self) -> &'static str {
        match self {
            Self::Show => "show_transition",
            Self::Hide => "hide_transition",
        }
    }
}

#[derive(Debug)]
pub struct ItemTransition {
    /// Original settings.items position, before dropping backup entries.
    pub item: usize,
    pub visibility: Visibility,
    pub kind: String,
    pub name: Option<String>,
    pub duration_ms: u32,
}

pub(super) fn read_item(
    source: usize,
    item: usize,
    value: &Value,
    effects: &mut Vec<ItemTransition>,
) -> Result<(), ImportError> {
    for visibility in [Visibility::Show, Visibility::Hide] {
        let Some(raw) = value.get(visibility.field()) else {
            continue;
        };
        let invalid = || ImportError::InvalidItemTransition(source, item, visibility);
        let data = raw.as_object().ok_or_else(invalid)?;
        // OBS writes a duration-only object even when no effect is assigned.
        let kind = match data.get("id") {
            None => continue,
            Some(id) => id.as_str().ok_or_else(invalid)?,
        };
        if kind.is_empty() {
            continue;
        }
        let duration_ms = duration(data.get("duration"), 0).ok_or_else(invalid)?;
        effects.push(ItemTransition {
            item,
            visibility,
            kind: kind.to_owned(),
            name: data.get("name").and_then(Value::as_str).map(str::to_owned),
            duration_ms,
        });
    }
    Ok(())
}

#[derive(Debug)]
pub struct ConfiguredTransition {
    pub name: Option<String>,
    pub kind: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TransitionTarget {
    Configured(usize),
    Ambiguous,
    /// Built-in effects may be absent from the saved configurable effects.
    Unlisted,
}

#[derive(Debug)]
pub struct TransitionSelection {
    pub name: String,
    pub duration_ms: u32,
    pub target: TransitionTarget,
}

#[derive(Debug)]
pub struct QuickTransition {
    pub selection: TransitionSelection,
    pub fade_to_black: bool,
    /// A missing or zero shortcut ID prevents OBS from loading this entry.
    pub has_id: bool,
}

#[derive(Debug)]
pub struct SceneTransitions {
    pub configured: Vec<ConfiguredTransition>,
    pub quick: Vec<QuickTransition>,
    /// Applied on switching to the scene, not when rendering it as a layer.
    pub overrides: HashMap<SourceId, TransitionSelection>,
    pub current: Option<TransitionSelection>,
}

type Names<'a> = HashMap<&'a str, TransitionTarget>;

fn duration(value: Option<&Value>, default: u32) -> Option<u32> {
    match value {
        None => Some(default),
        Some(ms) => ms.as_u64()?.try_into().ok(),
    }
}

fn selection(name: &str, duration_ms: u32, names: &Names<'_>) -> TransitionSelection {
    TransitionSelection {
        name: name.to_owned(),
        duration_ms,
        target: names
            .get(name)
            .copied()
            .unwrap_or(TransitionTarget::Unlisted),
    }
}

fn scene_overrides(
    sources: &[Value],
    names: &Names<'_>,
) -> Result<HashMap<SourceId, TransitionSelection>, ImportError> {
    let mut overrides = HashMap::new();
    for (index, source) in sources.iter().enumerate() {
        if source["id"] != "scene" {
            continue;
        }
        let private = &source["private_settings"];
        let Some(value) = private.get("transition") else {
            continue;
        };
        let invalid = || ImportError::InvalidTransitionOverride(index);
        let name = value.as_str().ok_or_else(invalid)?;
        if !name.is_empty() {
            let ms = duration(private.get("transition_duration"), 300).ok_or_else(invalid)?;
            overrides.insert(SourceId(index), selection(name, ms, names));
        }
    }
    Ok(overrides)
}

pub(super) fn read_collection(
    document: &Value,
    sources: &[Value],
) -> Result<SceneTransitions, ImportError> {
    let mut configured = Vec::new();
    if let Some(items) = document.get("transitions") {
        let items = items.as_array().ok_or(ImportError::InvalidTransitions)?;
        for (index, data) in items.iter().enumerate() {
            let kind = data["id"]
                .as_str()
                .filter(|id| !id.is_empty())
                .ok_or(ImportError::InvalidTransition(index))?;
            let name = data["name"]
                .as_str()
                .filter(|name| !name.is_empty())
                .map(str::to_owned);
            configured.push(ConfiguredTransition {
                name,
                kind: kind.to_owned(),
            });
        }
    }
    let mut names = Names::new();
    for (index, effect) in configured.iter().enumerate() {
        if let Some(name) = &effect.name {
            names
                .entry(name)
                .and_modify(|target| *target = TransitionTarget::Ambiguous)
                .or_insert(TransitionTarget::Configured(index));
        }
    }
    let current = match document.get("current_transition") {
        None => None,
        Some(value) => {
            let name = value
                .as_str()
                .ok_or(ImportError::InvalidCurrentTransition)?;
            let ms = duration(document.get("transition_duration"), 300)
                .ok_or(ImportError::InvalidCurrentTransition)?;
            (!name.is_empty()).then(|| selection(name, if ms == 0 { 300 } else { ms }, &names))
        }
    };
    let mut quick = Vec::new();
    if let Some(raw) = document.get("quick_transitions") {
        let items = raw.as_array().ok_or(ImportError::InvalidQuickTransitions)?;
        for (index, data) in items.iter().enumerate() {
            let invalid = || ImportError::InvalidQuickTransition(index);
            let name = data["name"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(invalid)?;
            let ms = duration(data.get("duration"), 0).ok_or_else(invalid)?;
            let fade_to_black = match data.get("fade_to_black") {
                None => false,
                Some(flag) => flag.as_bool().ok_or_else(invalid)?,
            };
            let has_id = match data.get("id") {
                None => false,
                Some(id) => {
                    id.as_i64()
                        .and_then(|n| i32::try_from(n).ok())
                        .ok_or_else(invalid)?
                        != 0
                }
            };
            quick.push(QuickTransition {
                selection: selection(name, ms, &names),
                fade_to_black,
                has_id,
            });
        }
    }
    Ok(SceneTransitions {
        overrides: scene_overrides(sources, &names)?,
        quick,
        configured,
        current,
    })
}
