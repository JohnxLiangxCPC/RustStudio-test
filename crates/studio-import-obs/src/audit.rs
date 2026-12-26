use crate::{Collection, ImportError, Origin, parse};
use serde_json::Value;
use std::collections::HashMap;
use studio_core::scene::{BlendMode, Sampling};

pub(super) fn blend_mode(value: &str) -> Option<BlendMode> {
    if value.eq_ignore_ascii_case("normal") {
        Some(BlendMode::Normal)
    } else if value.eq_ignore_ascii_case("additive") {
        Some(BlendMode::Additive)
    } else if value.eq_ignore_ascii_case("screen") {
        Some(BlendMode::Screen)
    } else if value.eq_ignore_ascii_case("multiply") {
        Some(BlendMode::Multiply)
    } else if value.eq_ignore_ascii_case("lighten") {
        Some(BlendMode::Lighten)
    } else if value.eq_ignore_ascii_case("darken") {
        Some(BlendMode::Darken)
    } else {
        None
    }
}

pub(super) fn sampling(filter: &str) -> Option<Sampling> {
    if filter.eq_ignore_ascii_case("disable") {
        Some(Sampling::Bilinear)
    } else if filter.eq_ignore_ascii_case("point") {
        Some(Sampling::Point)
    } else if filter.eq_ignore_ascii_case("bilinear") {
        Some(Sampling::AdaptiveBilinear)
    } else if filter.eq_ignore_ascii_case("bicubic") {
        Some(Sampling::Bicubic)
    } else if filter.eq_ignore_ascii_case("lanczos") {
        Some(Sampling::Lanczos)
    } else if filter.eq_ignore_ascii_case("area") {
        Some(Sampling::Area)
    } else {
        None
    }
}

pub const MAX_EXPANDED_ITEMS: usize = 50_000;
pub const MAX_NESTED_CONTAINERS: usize = 48;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reference {
    Source(usize),
    Missing,
    Ambiguous,
    Cycle(usize),
    GroupBackup,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Support {
    Container,
    Static,
    CheckAsset,
    Rebind,
    Unsupported,
}

#[derive(Debug)]
pub struct FilterReport {
    /// Original nested indices, in saved array order.
    pub path: Vec<usize>,
    pub name: Option<String>,
    pub kind: String,
    pub enabled: bool,
    /// A disabled parent prevents nested effects from running.
    pub active: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BlendField {
    Method,
    Type,
}

impl BlendField {
    pub fn key(self) -> &'static str {
        match self {
            Self::Method => "blend_method",
            Self::Type => "blend_type",
        }
    }
}

/// Display behavior that the basic text model cannot reproduce on its own.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TextEffect {
    ChatLog,
    Transform,
    Vertical,
    Bounds,
    Background,
    Outline,
    Shadow,
    Gradient,
}

/// A saved visual source with no playback or capture implementation.
/// Only its family is retained, never its target or playlist.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VideoPlaceholder {
    GameCapture,
    Media,
    Playlist,
}

#[derive(Debug)]
pub struct SourceReport {
    pub origin: Origin,
    pub name: Option<String>,
    pub kind: String,
    matching_revision: bool,
    pub support: Support,
    pub video: Option<studio_core::scene::VideoInput>,
    pub video_placeholder: Option<VideoPlaceholder>,
    pub duplicate_uuid: bool,
    pub filters: Vec<FilterReport>,
    pub text_effects: Vec<TextEffect>,
    pub items: Vec<Reference>,
    /// Original indices of items with unsupported scaling filters.
    pub scale_filter_issues: Vec<usize>,
    /// Original item index and the unsupported blend property, never a raw setting.
    pub blend_issues: Vec<(usize, BlendField)>,
    pub transitions: Vec<crate::ItemTransition>,
    /// Number of placements including nested container references and placeholders.
    pub expanded_items: usize,
    pub nesting: usize,
}

impl SourceReport {
    /// Allow a still only for ordinary, unambiguous unknown sources. Unknown
    /// revisions and unrecognized capture modes need separate review.
    pub fn is_unknown_placeholder(&self) -> bool {
        matches!(self.origin, Origin::Source(_))
            && self.support == Support::Unsupported
            && self.matching_revision
            && !self.duplicate_uuid
            && self.video_placeholder.is_none()
            && !self.is_browser_placeholder()
            && !matches!(self.kind.as_str(), "display_capture" | "screen_capture")
    }

    /// Only a regular OBS browser source can be omitted or replaced as a page.
    /// A URL field or a global audio slot never grants this classification.
    pub fn is_browser_placeholder(&self) -> bool {
        matches!(self.origin, Origin::Source(_))
            && self.support == Support::Unsupported
            && self.kind == "browser_source"
    }

    pub fn has_unresolved_effects(&self) -> bool {
        !self.text_effects.is_empty() || self.has_unresolved_layer_effects()
    }

    pub(super) fn has_unresolved_layer_effects(&self) -> bool {
        !self.transitions.is_empty()
            || !self.scale_filter_issues.is_empty()
            || !self.blend_issues.is_empty()
            || self.filters.iter().any(|filter| filter.active)
    }
}

pub(super) type Index<'a> = HashMap<&'a str, Reference>;

fn text(value: &Value) -> Option<&str> {
    value.as_str().filter(|s| !s.trim().is_empty())
}

pub(super) fn insert<'a>(index: &mut Index<'a>, value: &'a Value, position: usize) {
    if let Some(key) = text(value) {
        index
            .entry(key)
            .and_modify(|r| *r = Reference::Ambiguous)
            .or_insert(Reference::Source(position));
    }
}

fn resolve(item: &Value, ids: &Index, names: &Index) -> Reference {
    if item["group_item_backup"] == true {
        return Reference::GroupBackup;
    }
    // A stale or malformed UUID must never redirect the user to a namesake.
    let (key, index) = match item.get("source_uuid") {
        Some(id) => (id, ids),
        None => (&item["name"], names),
    };
    text(key)
        .and_then(|key| index.get(key))
        .copied()
        .unwrap_or(Reference::Missing)
}

/// Index sources without expanding nested scenes or reading any asset paths.
/// Report source and item positions in the original arrays, including backups.
pub fn audit(input: &[u8]) -> Result<Vec<SourceReport>, ImportError> {
    audit_sources(&parse(input)?)
}

// parse() already bounded JSON depth and total nodes. Only follow filter
// lists on the source itself, never similarly named fields inside settings.
fn filters(
    index: usize,
    source: &Value,
    path: &mut Vec<usize>,
    parent_active: bool,
    out: &mut Vec<FilterReport>,
) -> Result<(), ImportError> {
    let Some(raw) = source.get("filters") else {
        return Ok(());
    };
    let array = raw
        .as_array()
        .ok_or_else(|| ImportError::InvalidFilter(index, path.clone()))?;
    for (position, item) in array.iter().enumerate() {
        path.push(position);
        let invalid = || ImportError::InvalidFilter(index, path.clone());
        let kind = text(&item["id"]).ok_or_else(invalid)?;
        let enabled = match item.get("enabled") {
            Some(value) => value.as_bool().ok_or_else(invalid)?,
            None => true,
        };
        let active = parent_active && enabled;
        out.push(FilterReport {
            path: path.clone(),
            name: text(&item["name"]).map(str::to_owned),
            kind: kind.to_owned(),
            enabled,
            active,
        });
        filters(index, item, path, active, out)?;
        path.pop();
    }
    Ok(())
}

pub(super) fn audit_sources(collection: &Collection) -> Result<Vec<SourceReport>, ImportError> {
    let sources = &collection.sources;
    let mut ids = Index::new();
    let mut names = Index::new();
    for (i, source) in sources.iter().enumerate() {
        insert(&mut ids, &source["uuid"], i);
        insert(&mut names, &source["name"], i);
    }
    let mut reports = Vec::with_capacity(sources.len());
    for (i, source) in sources.iter().enumerate() {
        let kind = text(&source["id"]).ok_or(ImportError::InvalidSource(i))?;
        let video = if matches!(collection.origins[i], Origin::Source(_)) {
            crate::settings::video(source, kind)
                .map_err(|key| ImportError::InvalidSetting(i, key))?
        } else {
            None
        };
        let mut text_effects = Vec::new();
        let support = match kind {
            "scene" | "group" => Support::Container,
            "color_source" if crate::settings::color_defaults(source).is_none() => {
                Support::Unsupported
            }
            "color_source" => Support::Static,
            "text_gdiplus" | "text_ft2_source" => match crate::settings::text_defaults(source) {
                None => Support::Unsupported,
                Some((key, _)) => {
                    let file = source["settings"][key] == true;
                    text_effects = crate::settings::text_effects(source, file)
                        .map_err(|key| ImportError::InvalidSetting(i, key))?;
                    if file {
                        Support::CheckAsset
                    } else {
                        Support::Static
                    }
                }
            },
            "image_source" if crate::settings::revision(source) == Some(kind) => {
                Support::CheckAsset
            }
            "image_source" => Support::Unsupported,
            _ if video.is_some() => Support::Rebind,
            _ if crate::settings::audio_role(kind).is_some()
                && crate::settings::revision(source) == Some(kind) =>
            {
                Support::Rebind
            }
            _ => Support::Unsupported,
        };
        let mut items = Vec::new();
        let mut scale_filter_issues = Vec::new();
        let mut blend_issues = Vec::new();
        let mut transitions = Vec::new();
        if support == Support::Container
            && let Some(value) = source["settings"].get("items")
        {
            let array = value.as_array().ok_or(ImportError::InvalidItems(i))?;
            for (position, item) in array.iter().enumerate() {
                let reference = resolve(item, &ids, &names);
                if reference != Reference::GroupBackup {
                    if let Some(raw) = item.get("scale_filter") {
                        let filter = raw.as_str().ok_or(ImportError::InvalidTransform(
                            i,
                            position,
                            "scale_filter",
                        ))?;
                        if sampling(filter).is_none() {
                            scale_filter_issues.push(position);
                        }
                    }
                    for field in [BlendField::Method, BlendField::Type] {
                        if let Some(raw) = item.get(field.key()) {
                            let value = raw.as_str().ok_or(ImportError::InvalidTransform(
                                i,
                                position,
                                field.key(),
                            ))?;
                            let supported = match field {
                                BlendField::Method => value.eq_ignore_ascii_case("default"),
                                BlendField::Type => blend_mode(value).is_some(),
                            };
                            if !supported {
                                blend_issues.push((position, field));
                            }
                        }
                    }
                    crate::transitions::read_item(i, position, item, &mut transitions)?;
                }
                items.push(reference);
            }
        }
        let mut effects = Vec::new();
        filters(i, source, &mut Vec::new(), true, &mut effects)?;
        let matching_revision = crate::settings::revision(source) == Some(kind);
        let video_placeholder = if matches!(collection.origins[i], Origin::Source(_))
            && support == Support::Unsupported
            && matching_revision
        {
            match kind {
                "game_capture" => Some(VideoPlaceholder::GameCapture),
                "ffmpeg_source" => Some(VideoPlaceholder::Media),
                "vlc_source" => Some(VideoPlaceholder::Playlist),
                _ => None,
            }
        } else {
            None
        };
        reports.push(SourceReport {
            matching_revision,
            video,
            video_placeholder,
            text_effects,
            filters: effects,
            origin: collection.origins[i],
            name: text(&source["name"]).map(str::to_owned),
            kind: kind.to_owned(),
            support,
            duplicate_uuid: text(&source["uuid"]).is_some_and(|id| ids[id] == Reference::Ambiguous),
            items,
            scale_filter_issues,
            blend_issues,
            transitions,
            expanded_items: 0,
            nesting: 0,
        });
    }
    check_graph(&mut reports)?;
    Ok(reports)
}

// Postorder makes each child cost available before its parents. Reuse the
// computed cost for every incoming edge instead of materializing the tree.
fn measure(reports: &mut [SourceReport], index: usize) -> Result<(), ImportError> {
    let source = &reports[index];
    if source.support != Support::Container {
        return Ok(());
    }
    let mut count = 0;
    let mut depth = 1;
    for edge in &source.items {
        if matches!(edge, Reference::GroupBackup) {
            continue;
        }
        count += 1;
        if let Reference::Source(child) = *edge {
            count += reports[child].expanded_items;
            depth = depth.max(1 + reports[child].nesting);
        }
        // A child was already checked, so each sum is at most twice the
        // configured limit plus one, even for exponentially shared graphs.
        if count > MAX_EXPANDED_ITEMS || depth > MAX_NESTED_CONTAINERS {
            return Err(ImportError::ExpansionLimit(index));
        }
    }
    reports[index].expanded_items = count;
    reports[index].nesting = depth;
    Ok(())
}

fn check_graph(reports: &mut [SourceReport]) -> Result<(), ImportError> {
    #[derive(Clone, Copy, PartialEq)]
    enum Visit {
        New,
        Active,
        Done,
    }
    let mut states = vec![Visit::New; reports.len()];
    let mut stack = Vec::new();
    for root in 0..reports.len() {
        if states[root] != Visit::New {
            continue;
        }
        states[root] = Visit::Active;
        stack.push((root, 0));
        while let Some((source, item)) = stack.pop() {
            let Some(edge) = reports[source].items.get_mut(item) else {
                measure(reports, source)?;
                states[source] = Visit::Done;
                continue;
            };
            stack.push((source, item + 1));
            if let Reference::Source(target) = *edge {
                match states[target] {
                    Visit::New => {
                        states[target] = Visit::Active;
                        stack.push((target, 0));
                    }
                    Visit::Active => *edge = Reference::Cycle(target),
                    Visit::Done => {}
                }
            }
        }
    }
    Ok(())
}
