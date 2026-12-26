//! Convert the selected collection's local item transforms. Coordinates are
//! data only. This never queries source sizes or opens referenced devices.
use crate::Format;
use serde_json::Value;
use studio_core::scene::{Alignment, Bounds, BoundsMode, Canvas, Crop, LayerLayout, Transform};

type Checked<T> = Result<T, &'static str>;

fn number(value: &Value) -> Option<f32> {
    value.as_f64().map(|f| f as f32).filter(|f| f.is_finite())
}

fn vector(item: &Value, key: &'static str) -> Checked<Option<[f32; 2]>> {
    let Some(pair) = item.get(key) else {
        return Ok(None);
    };
    Ok(Some([
        number(&pair["x"]).ok_or(key)?,
        number(&pair["y"]).ok_or(key)?,
    ]))
}

fn unsigned(item: &Value, key: &'static str, default: u32) -> Checked<u32> {
    match item.get(key) {
        None => Ok(default),
        Some(v) => v.as_u64().and_then(|n| n.try_into().ok()).ok_or(key),
    }
}

fn anchor(bits: u32, key: &'static str) -> Checked<[Alignment; 2]> {
    let axis = |n| match n {
        0 => Ok(Alignment::Center),
        1 => Ok(Alignment::Start),
        2 => Ok(Alignment::End),
        _ => Err(key),
    };
    Ok([axis(bits & 3)?, axis(bits >> 2)?])
}

pub fn convert(
    item: &Value,
    format: Format,
    canvas: Option<Canvas>,
    inside_group: bool,
    target: Option<&str>,
) -> Checked<LayerLayout> {
    let snap = |pair: [f32; 2]| {
        if inside_group || target == Some("group") {
            pair
        } else {
            pair.map(|n| (n * 2.0 + 0.5).floor() / 2.0)
        }
    };
    let mut layer = Transform {
        bounds: None,
        position: vector(item, "pos")?.unwrap_or_default(),
        scale: vector(item, "scale")?.unwrap_or([1.0; 2]),
        rotation_degrees: match item.get("rot") {
            None => 0.0,
            Some(v) => number(v).ok_or("rot")?,
        },
        anchor: anchor(unsigned(item, "align", 5)?, "align")?,
        crop: Crop {
            left: unsigned(item, "crop_left", 0)?,
            top: unsigned(item, "crop_top", 0)?,
            right: unsigned(item, "crop_right", 0)?,
            bottom: unsigned(item, "crop_bottom", 0)?,
        },
    };
    let mode = match unsigned(item, "bounds_type", 0)? {
        0 => None,
        1 => Some(BoundsMode::Stretch),
        2 => Some(BoundsMode::Fit),
        3 => Some(BoundsMode::Fill),
        4 => Some(BoundsMode::Width),
        5 => Some(BoundsMode::Height),
        6 => Some(BoundsMode::ShrinkOnly),
        other => return Ok(LayerLayout::UnsupportedBounds(other)),
    };
    if let Some(mode) = mode {
        let alignment = anchor(unsigned(item, "bounds_align", 0)?, "bounds_align")?;
        let clip = match item.get("bounds_crop") {
            None => false,
            Some(value) => value.as_bool().ok_or("bounds_crop")?,
        };
        let (key, size) = if format == Format::Relative
            && let Some(relative) = vector(item, "bounds_rel")?
        {
            let Some(canvas) = canvas else {
                return Ok(LayerLayout::NeedsCanvas);
            };
            (
                "bounds_rel",
                snap(relative.map(|n| n * canvas.height.get() as f32 / 2.0)),
            )
        } else {
            ("bounds", vector(item, "bounds")?.ok_or("bounds")?)
        };
        if size.iter().any(|&n| !n.is_finite() || n <= 0.0) {
            return Err(key);
        }
        layer.bounds = Some(Bounds {
            mode,
            size,
            alignment,
            clip,
        });
    }
    if format == Format::Relative {
        let pos = vector(item, "pos_rel")?;
        let scale = vector(item, "scale_rel")?;
        let reference = vector(item, "scale_ref")?;
        // OBS also emits scale_ref for some absolute items.
        if pos.is_some() || scale.is_some() {
            let [x, y] = pos.ok_or("pos_rel")?;
            let factors = scale.ok_or("scale_rel")?;
            let [rx, ry] = reference.ok_or("scale_ref")?;
            if rx <= 0.0 || ry <= 0.0 {
                return Err("scale_ref");
            }
            let Some(canvas) = canvas else {
                return Ok(LayerLayout::NeedsCanvas);
            };
            let width = canvas.width.get() as f32;
            let height = canvas.height.get() as f32;
            // Both components are measured in half-heights from the center.
            layer.position = snap([(x * height + width) / 2.0, (y * height + height) / 2.0]);
            if layer.position.iter().any(|n| !n.is_finite()) {
                return Err("pos_rel");
            }
            layer.scale = if matches!(target, Some("scene" | "group")) {
                factors
            } else {
                factors.map(|s| s * (height / ry))
            };
            if layer.scale.iter().any(|n| !n.is_finite()) {
                return Err("scale_rel");
            }
        }
    }
    Ok(LayerLayout::Placed(layer))
}
