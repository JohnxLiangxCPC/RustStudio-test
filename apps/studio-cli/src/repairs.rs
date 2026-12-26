//! Render only typed positions and built-in messages. Do not pass source
//! names, plugin identifiers, settings or local paths to this writer.
use std::io::{self, Write};
use studio_import_obs::{Finding, Part, Review, SceneImpact, Status};

pub fn preview(
    out: &mut impl Write,
    position: usize,
    inputs: studio_import_obs::PreviewInputs,
) -> io::Result<()> {
    use studio_import_obs::PreviewNeed;
    write!(out, "scene[{position}] ")?;
    match inputs.canvas {
        Some(size) => writeln!(out, "canvas={}x{}", size.width, size.height)?,
        None => writeln!(out, "CanvasRequired --canvas WIDTHxHEIGHT")?,
    }
    for (source, need) in inputs.sources {
        let id = source.0;
        write!(out, "source[{id}] ")?;
        match need {
            PreviewNeed::Image => writeln!(out, "Image --image {id} FILE")?,
            PreviewNeed::UnknownSource => {
                writeln!(out, "UnknownSource --placeholder-image {id} FILE")?
            }
            PreviewNeed::Text => writeln!(out, "Text --text-image {id} FILE")?,
            PreviewNeed::Video(role) => writeln!(out, "{role:?} --video-image {id} FILE")?,
            PreviewNeed::Browser => writeln!(
                out,
                "Browser --browser-image {id} FILE or --skip-browser {id}"
            )?,
            PreviewNeed::VideoPlaceholder(kind) => writeln!(
                out,
                "{kind:?} {} {id} FILE",
                super::obs_preview::placeholder_flag(kind)
            )?,
            PreviewNeed::ReviewEffects => writeln!(out, "Review effects with --repairs")?,
            PreviewNeed::BrokenReference => {
                writeln!(out, "Check unresolved layers with --repairs")?
            }
            PreviewNeed::Unsupported => writeln!(out, "Unsupported source. Replace it in a copy.")?,
        }
    }
    writeln!(
        out,
        "Visible sources only. Check layout and group bounds when rendering."
    )
}

pub fn source_uses(
    out: &mut impl Write,
    index: usize,
    uses: &studio_import_obs::SourceUses,
) -> io::Result<()> {
    write!(out, "source[{index}] scenes=")?;
    scenes(out, &uses.scenes)?;
    write!(out, " visible_paths=")?;
    scenes(out, &uses.visible_paths)?;
    writeln!(
        out,
        " global_audio={} placements={}",
        uses.global_audio,
        uses.placements.len()
    )?;
    for placement in &uses.placements {
        writeln!(
            out,
            "  source[{}] item[{}] visible={} locked={}",
            placement.container.0, placement.item, placement.visible, placement.locked
        )?;
    }
    Ok(())
}

fn scenes(out: &mut impl Write, impact: &SceneImpact) -> io::Result<()> {
    write!(out, "[")?;
    for (i, (start, end)) in impact.ranges().enumerate() {
        if i != 0 {
            write!(out, ",")?;
        }
        write!(out, "{start}")?;
        if end > start {
            write!(out, "-{end}")?;
        }
    }
    write!(out, "]")
}

fn finding(out: &mut impl Write, issue: &Finding, counts: &mut [usize; 4]) -> io::Result<()> {
    counts[match issue.status {
        Status::Converted => 0,
        Status::Reassign => 1,
        Status::Approximate => 2,
        Status::Unsupported => 3,
    }] += 1;
    match &issue.part {
        Part::Canvas => write!(out, "canvas")?,
        Part::SceneOrder(index) => write!(out, "scene_order[{index}]")?,
        Part::Source => write!(out, "  source")?,
        Part::Item(index) => write!(out, "  item[{index}]")?,
        Part::Filter(path) => filter_path(out, path)?,
        Part::Transition(index) => write!(out, "transitions[{index}]")?,
        Part::QuickTransition(index) => write!(out, "quick_transitions[{index}]")?,
        Part::SceneOverride(index) => write!(out, "scene[{index}].transition ReviewBeforeOutput")?,
        Part::CurrentTransition => write!(out, "current_transition ReviewBeforeOutput")?,
        Part::ScaleFilter(index) => write!(out, "  item[{index}].scale_filter")?,
        Part::Blend(index, field) => write!(out, "  item[{index}].{}", field.key())?,
        Part::ItemTransition(index, visibility) => {
            write!(out, "  item[{index}].{}", visibility.field())?
        }
    }
    writeln!(
        out,
        " {:?} {} — {}",
        issue.status, issue.reason, issue.action
    )
}

pub fn filter_path(out: &mut impl Write, path: &[usize]) -> io::Result<()> {
    write!(out, "  filter")?;
    for index in path {
        write!(out, "[{index}]")?;
    }
    Ok(())
}

pub fn print(out: &mut impl Write, review: &Review) -> io::Result<()> {
    let mut counts = [0; 4];
    for issue in &review.collection {
        finding(out, issue, &mut counts)?;
    }
    for source in &review.sources {
        write!(out, "source[{}] scenes=", source.id.0)?;
        scenes(out, &source.affected)?;
        if source.review_before_output {
            write!(out, " ReviewBeforeOutput")?;
        }
        if let Some(count) = source.candidates {
            write!(out, " candidates={count}")?;
        }
        writeln!(out)?;
        for issue in &source.findings {
            finding(out, issue, &mut counts)?;
        }
    }
    let [converted, reassign, approximate, unsupported] = counts;
    writeln!(
        out,
        "Findings Converted={converted} Reassign={reassign} Approximate={approximate} Unsupported={unsupported}"
    )
}
