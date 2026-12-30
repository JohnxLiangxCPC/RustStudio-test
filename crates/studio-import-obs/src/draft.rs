//! Recover shared identity and independent layer state without activating sources.
use crate::{
    Format, ImportError, Origin, Reference, SourceReport, Support,
    audit::{Index, audit_sources, insert},
    parse,
};
use studio_core::scene::{
    AudioScope, DraftSource, ProjectDraft, SceneDraft, SceneId, SceneItem, SceneItemId, SourceId,
    SourceKind,
};

#[derive(Debug, PartialEq, Eq)]
pub enum OrderIssue {
    Missing,
    Ambiguous,
    Duplicate,
}

#[derive(Debug)]
pub struct ImportDraft {
    pub format: Format,
    pub transitions: crate::SceneTransitions,
    pub project: ProjectDraft,
    pub reports: Vec<SourceReport>,
    /// Indices into the original scene_order array.
    pub order_issues: Vec<(usize, OrderIssue)>,
}

pub fn draft(input: &[u8]) -> Result<ImportDraft, ImportError> {
    draft_with_canvas(input, None)
}

/// Explicitly select the base dimensions for collections with unknown or
/// outdated canvas metadata. Per-scene custom dimensions still take priority.
pub fn draft_with_canvas(
    input: &[u8],
    canvas: Option<studio_core::scene::Canvas>,
) -> Result<ImportDraft, ImportError> {
    let collection = parse(input)?;
    let reports = audit_sources(&collection)?;
    let mut project = ProjectDraft {
        canvas: canvas.or(collection.canvas),
        ..Default::default()
    };
    let mut ids = Index::new();
    let mut names = Index::new();
    let mut fallback = Vec::new();
    let mut next_item = 0;
    for (index, (source, report)) in collection.sources.iter().zip(&reports).enumerate() {
        let kind = match report.support {
            Support::Container => {
                let id = SceneId(project.scenes.len());
                let settings = &source["settings"];
                // A group's saved dimensions describe its contents. Its
                // internal relative coordinates use the project's base size.
                let custom_canvas = if report.kind == "group" {
                    None
                } else {
                    match settings.get("custom_size") {
                        None | Some(serde_json::Value::Bool(false)) => None,
                        Some(serde_json::Value::Bool(true)) => Some(
                            crate::dimensions(&settings["cx"], &settings["cy"])
                                .ok_or(ImportError::InvalidSceneCanvas(index))?,
                        ),
                        _ => return Err(ImportError::InvalidSceneCanvas(index)),
                    }
                };
                let mut items = Vec::new();
                for (i, reference) in report.items.iter().enumerate() {
                    if *reference == Reference::GroupBackup {
                        continue;
                    }
                    let raw = &source["settings"]["items"][i];
                    let invalid = ImportError::InvalidItem(index, i);
                    if !raw.is_object()
                        || raw
                            .get("group_item_backup")
                            .is_some_and(|v| !v.is_boolean())
                    {
                        return Err(invalid);
                    }
                    // Both OBS 30 and 31 load omitted item flags as false.
                    let flag = |key: &str| match raw.get(key) {
                        Some(value) => value.as_bool().ok_or(ImportError::InvalidItem(index, i)),
                        None => Ok(false),
                    };
                    let target = match reference {
                        Reference::Source(target) | Reference::Cycle(target) => {
                            Some(reports[*target].kind.as_str())
                        }
                        _ => None,
                    };
                    let layout = crate::layout::convert(
                        raw,
                        collection.format,
                        custom_canvas.or(project.canvas),
                        report.kind == "group",
                        target,
                    )
                    .map_err(|key| ImportError::InvalidTransform(index, i, key))?;
                    items.push(SceneItem {
                        opacity: 255,
                        // The audit retains unsupported settings as preview blockers.
                        blend: raw["blend_type"]
                            .as_str()
                            .and_then(crate::audit::blend_mode)
                            .unwrap_or_default(),
                        sampling: raw["scale_filter"]
                            .as_str()
                            .and_then(crate::audit::sampling)
                            .unwrap_or_default(),
                        layout,
                        id: SceneItemId(next_item),
                        source: match reference {
                            Reference::Source(target) => Some(SourceId(*target)),
                            _ => None,
                        },
                        visible: flag("visible")?,
                        locked: flag("locked")?,
                    });
                    next_item += 1;
                }
                project.scenes.push(SceneDraft {
                    custom_canvas,
                    source: SourceId(index),
                    name: report.name.clone().unwrap_or_default(),
                    items,
                });
                if report.kind == "scene" {
                    insert(&mut ids, &source["uuid"], id.0);
                    insert(&mut names, &source["name"], id.0);
                    fallback.push(id);
                    SourceKind::Scene(id)
                } else {
                    SourceKind::Group(id)
                }
            }
            Support::CheckAsset if report.kind == "image_source" => crate::settings::image(source)
                .map_err(|key| ImportError::InvalidSetting(index, key))?,
            Support::Rebind if report.duplicate_uuid => SourceKind::UnboundDevice,
            Support::Rebind => {
                if let Some(video) = report.video {
                    SourceKind::UnboundVideo(video)
                } else if let Some(role) = crate::settings::audio_role(&report.kind) {
                    let scope = match report.origin {
                        Origin::GlobalAudio(_) => AudioScope::Global,
                        _ => AudioScope::Scene,
                    };
                    let input =
                        crate::settings::audio(source, role, scope).map_err(|key| match report
                            .origin
                        {
                            Origin::GlobalAudio(slot) => ImportError::InvalidAudio(slot),
                            _ => ImportError::InvalidSetting(index, key),
                        })?;
                    SourceKind::UnboundAudio(input)
                } else {
                    SourceKind::UnboundDevice
                }
            }
            Support::Static if report.kind == "color_source" => SourceKind::Color(
                crate::settings::color(source)
                    .map_err(|key| ImportError::InvalidSetting(index, key))?,
            ),
            Support::Static | Support::CheckAsset => SourceKind::Text(Box::new(
                crate::settings::text(source)
                    .map_err(|key| ImportError::InvalidSetting(index, key))?,
            )),
            Support::Unsupported => SourceKind::Unsupported,
        };
        project.sources.push(DraftSource {
            name: report.name.clone(),
            kind,
        });
    }

    let mut listed = vec![false; project.scenes.len()];
    let mut order_issues = Vec::new();
    for (i, entry) in collection.order.iter().enumerate() {
        let (key, index) = match entry.get("uuid") {
            Some(value) => (value, &ids),
            None => (&entry["name"], &names),
        };
        match key.as_str().and_then(|k| index.get(k)) {
            Some(Reference::Source(id)) if !listed[*id] => {
                project.order.push(SceneId(*id));
                listed[*id] = true;
            }
            Some(Reference::Source(_)) => order_issues.push((i, OrderIssue::Duplicate)),
            Some(Reference::Ambiguous) => order_issues.push((i, OrderIssue::Ambiguous)),
            _ => order_issues.push((i, OrderIssue::Missing)),
        }
    }
    // Partial or absent ordering must not hide unlisted scenes.
    project
        .order
        .extend(fallback.into_iter().filter(|id| !listed[id.0]));
    Ok(ImportDraft {
        transitions: collection.transitions,
        format: collection.format,
        project,
        reports,
        order_issues,
    })
}
