//! Bounded diagnostic totals. No collection-provided strings or expanded graphs.
use crate::{Format, ImageCatalog, ImportDraft, Origin, Reference, Status};
use serde_json::{Value, json};
use std::collections::BTreeMap;

impl ImportDraft {
    /// Return stable counts for automated comparisons of controlled collections.
    /// Sources include groups and global inputs. Layers count saved placements
    /// once, after removing group backups, including unresolved placeholders.
    pub fn summary(&self, assets: Option<&ImageCatalog>) -> Value {
        let review = self.review(assets);
        let mut converted = 0;
        let mut reassign = 0;
        let mut approximate = 0;
        let mut unsupported = 0;
        let mut reasons = BTreeMap::new();
        let findings = review
            .collection
            .iter()
            .chain(review.sources.iter().flat_map(|source| &source.findings));
        for finding in findings {
            match finding.status {
                Status::Converted => converted += 1,
                Status::Reassign => reassign += 1,
                Status::Approximate => approximate += 1,
                Status::Unsupported => unsupported += 1,
            }
            *reasons.entry(finding.reason).or_insert(0) += 1;
        }
        let mut layers = 0;
        let mut hidden = 0;
        let mut locked = 0;
        let mut unresolved = 0;
        for layer in self.project.scenes.iter().flat_map(|scene| &scene.items) {
            layers += 1;
            hidden += usize::from(!layer.visible);
            locked += usize::from(layer.locked);
            unresolved += usize::from(layer.source.is_none());
        }
        let backups = self
            .reports
            .iter()
            .flat_map(|report| &report.items)
            .filter(|r| **r == Reference::GroupBackup)
            .count();
        let globals = self
            .reports
            .iter()
            .filter(|report| matches!(report.origin, Origin::GlobalAudio(_)))
            .count();
        let shared = review
            .sources
            .iter()
            .filter(|source| source.affected.positions().nth(1).is_some())
            .count();
        json!({
            "schema": 1,
            "format": match self.format {
                Format::Legacy => "legacy",
                Format::Absolute => "absolute",
                Format::Relative => "relative",
            },
            "canvas_known": self.project.canvas.is_some(),
            "scenes": self.project.order.len(),
            "groups": self.project.scenes.len() - self.project.order.len(),
            "sources": self.project.sources.len(),
            "global_audio_slots": globals,
            "multi_scene_sources": shared,
            "layers": layers,
            "hidden": hidden,
            "locked": locked,
            "unresolved": unresolved,
            "group_backups": backups,
            "findings": {
                "converted": converted,
                "reassign": reassign,
                "approximate": approximate,
                "unsupported": unsupported,
            },
            "reasons": reasons,
        })
    }
}
