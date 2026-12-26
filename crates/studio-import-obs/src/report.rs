//! Stream typed findings without serializing the project, its labels or its settings.
use crate::{Finding, Part, Review, SceneImpact, SourceReview};
use serde::{Serialize, Serializer};
use serde_json::json;
use std::io::{self, Write};
use studio_core::scene::SourceId;

#[derive(Serialize)]
struct Report<'a> {
    schema: u8,
    #[serde(rename = "type")]
    kind: &'static str,
    collection: &'a [Finding],
    sources: &'a [SourceReview],
}

impl Review {
    /// Write one versioned, newline-terminated JSON document.
    pub fn write_json(&self, out: &mut impl Write) -> io::Result<()> {
        let report = Report {
            schema: 1,
            kind: "obs-repairs",
            collection: &self.collection,
            sources: &self.sources,
        };
        serde_json::to_writer(&mut *out, &report)?;
        out.write_all(b"\n")
    }
}

pub(super) fn source_id<S: Serializer>(id: &SourceId, serializer: S) -> Result<S::Ok, S::Error> {
    serializer.serialize_u64(id.0 as u64)
}

impl Serialize for SceneImpact {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.collect_seq(self.ranges())
    }
}

impl Serialize for Part {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let location = match self {
            Self::Canvas => json!({"kind":"canvas"}),
            Self::SceneOrder(index) => json!({"kind":"scene_order","index":index}),
            Self::Source => json!({"kind":"source"}),
            Self::Item(index) => json!({"kind":"item","index":index}),
            Self::Filter(path) => json!({"kind":"filter","path":path}),
            Self::Transition(index) => json!({"kind":"transition","index":index}),
            Self::QuickTransition(index) => json!({"kind":"quick_transition","index":index}),
            Self::SceneOverride(index) => {
                json!({"kind":"scene_override","index":index,"review_before_output":true})
            }
            Self::CurrentTransition => {
                json!({"kind":"current_transition","review_before_output":true})
            }
            Self::ScaleFilter(index) => json!({"kind":"item","index":index,"field":"scale_filter"}),
            Self::Blend(index, field) => json!({"kind":"item","index":index,"field":field.key()}),
            Self::ItemTransition(index, visibility) => {
                json!({"kind":"item","index":index,"field":visibility.field()})
            }
        };
        location.serialize(serializer)
    }
}
