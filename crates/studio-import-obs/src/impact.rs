//! Membership in user-facing scenes, including hidden and nested placements.
use crate::{ImportDraft, Origin, Reference};
use studio_core::scene::{
    AudioInput, AudioScope, Canvas, PlanError, SourceId, SourceKind, VideoInput, VideoRole,
};

/// Membership on either side of a scene switch, independent of device state.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InputChange {
    Shared,
    Entering,
    Leaving,
}

/// Recognized capture intent only. No native identifiers or handles.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum SceneInput<'a> {
    Audio(&'a AudioInput),
    Video(&'a VideoInput),
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SwitchInput<'a> {
    pub id: SourceId,
    pub change: InputChange,
    pub input: SceneInput<'a>,
}

/// Static preview choices and blockers. No source settings or file paths.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PreviewNeed {
    Image,
    Text,
    Video(VideoRole),
    Browser,
    VideoPlaceholder(crate::VideoPlaceholder),
    UnknownSource,
    ReviewEffects,
    BrokenReference,
    Unsupported,
}

#[derive(Debug, PartialEq, Eq)]
pub struct PreviewInputs {
    pub canvas: Option<Canvas>,
    pub sources: Vec<(SourceId, PreviewNeed)>,
}

/// A direct, resolved placement in the saved collection. Local visibility
/// does not account for hidden parent layers.
#[derive(Debug, PartialEq, Eq)]
pub struct SourcePlacement {
    pub container: SourceId,
    pub item: usize,
    pub visible: bool,
    pub locked: bool,
}

#[derive(Debug)]
pub struct SourceUses {
    pub global_audio: bool,
    pub scenes: SceneImpact,
    pub visible_paths: SceneImpact,
    pub placements: Vec<SourcePlacement>,
}

/// Ordered positions in ProjectDraft::order. Only nonempty 64-scene blocks
/// are stored, so an unreferenced source has no allocation.
#[derive(Debug, Default)]
pub struct SceneImpact {
    blocks: Vec<(usize, u64)>,
}

impl SceneImpact {
    fn from_membership(members: impl Iterator<Item = bool>) -> Self {
        let mut blocks = Vec::new();
        for (position, included) in members.enumerate() {
            if !included {
                continue;
            }
            let first = position / 64 * 64;
            let bit = 1u64 << (position - first);
            match blocks.last_mut() {
                Some((start, mask)) if *start == first => *mask |= bit,
                _ => blocks.push((first, bit)),
            }
        }
        Self { blocks }
    }

    /// Inclusive scene ranges, coalesced even across internal block boundaries.
    pub fn ranges(&self) -> impl Iterator<Item = (usize, usize)> + '_ {
        let mut positions = self.positions().peekable();
        std::iter::from_fn(move || {
            let start = positions.next()?;
            let mut end = start;
            while let Some(next) = positions.next_if(|&p| p == end + 1) {
                end = next;
            }
            Some((start, end))
        })
    }

    pub fn positions(&self) -> impl Iterator<Item = usize> + '_ {
        self.blocks.iter().flat_map(|&(first, mut mask)| {
            std::iter::from_fn(move || {
                if mask == 0 {
                    return None;
                }
                let position = first + mask.trailing_zeros() as usize;
                mask &= mask - 1;
                Some(position)
            })
        })
    }
}

impl ImportDraft {
    /// Locate one source across the original draft without expanding shared
    /// subgraphs. Visible paths start at scene roots and require every saved
    /// layer along the path to be visible. Global slots apply independently.
    pub fn source_uses(&self, id: SourceId) -> Option<SourceUses> {
        let global_audio = matches!(self.reports.get(id.0)?.origin, Origin::GlobalAudio(_));
        let mut members = vec![(false, false); self.reports.len()];
        members[id.0] = (true, true);
        let mut placements = Vec::new();
        let mut containers: Vec<_> = self.project.scenes.iter().collect();
        // After cutting cycles, each parent has greater nesting than its children.
        containers.sort_unstable_by_key(|scene| self.reports[scene.source.0].nesting);
        for scene in containers {
            let parent = scene.source;
            let mut membership = members[parent.0];
            let saved = self.reports[parent.0]
                .items
                .iter()
                .enumerate()
                .filter(|(_, edge)| **edge != Reference::GroupBackup);
            for ((item, edge), layer) in saved.zip(&scene.items) {
                let Reference::Source(child) = *edge else {
                    continue;
                };
                let (exists, visible) = members[child];
                membership.0 |= exists;
                membership.1 |= visible && layer.visible;
                if child == id.0 {
                    placements.push(SourcePlacement {
                        container: parent,
                        item,
                        visible: layer.visible,
                        locked: layer.locked,
                    });
                }
            }
            members[parent.0] = membership;
        }
        placements.sort_unstable_by_key(|p| (p.container.0, p.item));
        let roots = self
            .project
            .order
            .iter()
            .map(|scene| self.project.scenes[scene.0].source.0);
        Some(SourceUses {
            global_audio,
            scenes: SceneImpact::from_membership(
                roots.clone().map(|i| global_audio || members[i].0),
            ),
            visible_paths: SceneImpact::from_membership(roots.map(|i| members[i].1)),
            placements,
        })
    }

    /// Traverse each visible container once even if its dimensions are not yet known.
    fn visible_sources(&self, position: usize) -> Result<Vec<bool>, PlanError> {
        let project = &self.project;
        let root = *project
            .order
            .get(position)
            .ok_or(PlanError::InvalidPosition(position))?;
        let mut pending = vec![root];
        let mut visited = vec![false; project.scenes.len()];
        let mut included = vec![false; project.sources.len()];
        while let Some(id) = pending.pop() {
            let scene = project
                .scenes
                .get(id.0)
                .ok_or(PlanError::InvalidScene(id))?;
            if std::mem::replace(&mut visited[id.0], true) {
                continue;
            }
            for source in scene
                .items
                .iter()
                .filter(|item| item.visible)
                .filter_map(|item| item.source)
            {
                let Some(input) = project.sources.get(source.0) else {
                    continue;
                };
                if std::mem::replace(&mut included[source.0], true) {
                    continue;
                }
                if let SourceKind::Scene(child) | SourceKind::Group(child) = input.kind {
                    pending.push(child);
                }
            }
        }
        Ok(included)
    }

    /// Compare visible inputs by source identity, in source order. Global
    /// audio belongs to both scenes even when its local placements are hidden.
    /// Muting an input does not remove its binding requirement.
    pub fn scene_switch(&self, from: usize, to: usize) -> Result<Vec<SwitchInput<'_>>, PlanError> {
        let before = self.visible_sources(from)?;
        let after = self.visible_sources(to)?;
        let mut inputs = Vec::new();
        for (i, source) in self.project.sources.iter().enumerate() {
            let (input, global) = match &source.kind {
                SourceKind::UnboundAudio(a) => {
                    (SceneInput::Audio(a), a.scope == AudioScope::Global)
                }
                SourceKind::UnboundVideo(v) => (SceneInput::Video(v), false),
                _ => continue,
            };
            let change = match (global || before[i], global || after[i]) {
                (true, true) => InputChange::Shared,
                (true, false) => InputChange::Leaving,
                (false, true) => InputChange::Entering,
                (false, false) => continue,
            };
            inputs.push(SwitchInput {
                id: SourceId(i),
                change,
                input,
            });
        }
        Ok(inputs)
    }

    /// Visible video inputs to rebind, in draft source order. A shared camera
    /// has one entry regardless of how many placements refer to it.
    pub fn scene_video(&self, position: usize) -> Result<Vec<(SourceId, &VideoInput)>, PlanError> {
        let included = self.visible_sources(position)?;
        Ok(self
            .project
            .sources
            .iter()
            .enumerate()
            .filter_map(|(i, source)| match &source.kind {
                SourceKind::UnboundVideo(video) if included[i] => Some((SourceId(i), video)),
                _ => None,
            })
            .collect())
    }

    /// Report each visible source once without requiring a canvas, geometry or
    /// decoded images. Effects take priority over substitutions on that source.
    pub fn scene_preview(&self, position: usize) -> Result<PreviewInputs, PlanError> {
        let mut included = self.visible_sources(position)?;
        let project = &self.project;
        let root = &project.scenes[project.order[position].0];
        included[root.source.0] = true;
        let mut sources = Vec::new();
        for (index, source) in project.sources.iter().enumerate() {
            if !included[index] {
                continue;
            }
            let id = SourceId(index);
            let report = &self.reports[index];
            let need = match &source.kind {
                _ if report.has_unresolved_layer_effects() => PreviewNeed::ReviewEffects,
                SourceKind::Image { .. } if project.images.get(id).is_none() => PreviewNeed::Image,
                SourceKind::Text(_) => PreviewNeed::Text,
                SourceKind::UnboundVideo(video) => PreviewNeed::Video(video.role),
                SourceKind::Unsupported if report.is_browser_placeholder() => PreviewNeed::Browser,
                SourceKind::Unsupported if report.is_unknown_placeholder() => {
                    PreviewNeed::UnknownSource
                }
                SourceKind::Unsupported => report
                    .video_placeholder
                    .map_or(PreviewNeed::Unsupported, PreviewNeed::VideoPlaceholder),
                SourceKind::UnboundDevice => PreviewNeed::Unsupported,
                SourceKind::Scene(child) | SourceKind::Group(child)
                    if project.scenes[child.0]
                        .items
                        .iter()
                        .any(|layer| layer.visible && layer.source.is_none()) =>
                {
                    PreviewNeed::BrokenReference
                }
                _ => continue,
            };
            sources.push((id, need));
        }
        Ok(PreviewInputs {
            canvas: root.custom_canvas.or(project.canvas),
            sources,
        })
    }

    /// Recognized inputs to rebind for a scene, in draft source order.
    /// Global inputs survive hidden placements. Muting preserves membership.
    /// This is a passive inventory, independent of visual dimensions and assets.
    pub fn scene_audio(&self, position: usize) -> Result<Vec<(SourceId, &AudioInput)>, PlanError> {
        let included = self.visible_sources(position)?;
        Ok(self
            .project
            .sources
            .iter()
            .enumerate()
            .filter_map(|(i, source)| match &source.kind {
                SourceKind::UnboundAudio(audio)
                    if audio.scope == AudioScope::Global || included[i] =>
                {
                    Some((SourceId(i), audio))
                }
                _ => None,
            })
            .collect())
    }

    /// Return one impact set per source in the original import. Global audio
    /// slots apply to all scenes, including slots awaiting device repair.
    pub fn scene_impacts(&self) -> Vec<SceneImpact> {
        // Graph validation cut cyclic references and computed the longest
        // remaining path from each container. Parents precede all children.
        let mut containers: Vec<_> = self
            .reports
            .iter()
            .enumerate()
            .filter(|(_, report)| report.nesting > 0)
            .collect();
        containers.sort_unstable_by_key(|(_, report)| std::cmp::Reverse(report.nesting));
        let mut impacts: Vec<_> = self
            .reports
            .iter()
            .map(|_| SceneImpact::default())
            .collect();
        let mut masks = vec![0u64; self.reports.len()];
        for (block, scenes) in self.project.order.chunks(64).enumerate() {
            masks.fill(0);
            for (bit, id) in scenes.iter().enumerate() {
                let root = self.project.scenes[id.0].source;
                masks[root.0] |= 1 << bit;
            }
            for &(parent, report) in &containers {
                let mask = masks[parent];
                if mask == 0 {
                    continue;
                }
                for edge in &report.items {
                    if let Reference::Source(child) = *edge {
                        masks[child] |= mask;
                    }
                }
            }
            for (i, mut mask) in masks.iter().copied().enumerate() {
                if matches!(self.reports[i].origin, Origin::GlobalAudio(_)) {
                    mask = u64::MAX >> (64 - scenes.len());
                }
                if mask != 0 {
                    impacts[i].blocks.push((block * 64, mask));
                }
            }
        }
        impacts
    }
}
