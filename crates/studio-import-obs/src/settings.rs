//! Translate only known, inert settings. Errors identify a field, never its value.
use serde_json::Value;
use studio_core::scene::{
    AudioInput, AudioRole, AudioScope, BasicText, Canvas, ImageFormat, ImageHint, SolidColor,
    SourceKind, TextContent, VideoInput, VideoRole,
};

type Checked<T> = Result<T, &'static str>;

pub(super) fn revision(source: &Value) -> Option<&str> {
    // OBS falls back to the unversioned ID for absent or empty versioned_id.
    match source.get("versioned_id") {
        None => source["id"].as_str(),
        Some(value) => match value.as_str()? {
            "" => source["id"].as_str(),
            id => Some(id),
        },
    }
}

/// Keep only the selection intent and an explicit cursor preference. In
/// particular, never infer a window from a title or inspect a restore token.
pub(super) fn video(source: &Value, kind: &str) -> Checked<Option<VideoInput>> {
    use VideoRole::*;
    if revision(source) != Some(kind) {
        return Ok(None);
    }
    let mode = |key: &'static str| match settings(source)?.get(key) {
        None => Ok(0),
        Some(value) => value.as_u64().ok_or(key),
    };
    let (role, cursor_key) = match kind {
        "dshow_input"
        | "av_capture_input"
        | "macos-avcapture"
        | "macos-avcapture-fast"
        | "v4l2_input"
        | "pipewire-camera-source" => (Camera, None),
        "monitor_capture" => (Display, Some("capture_cursor")),
        "window_capture" => (Window, Some("cursor")),
        "xshm_input" | "xshm_input_v2" => (Display, Some("show_cursor")),
        "xcomposite_input" => (Window, Some("show_cursor")),
        "pipewire-desktop-capture-source" => (Display, Some("ShowCursor")),
        "pipewire-window-capture-source" => (Window, Some("ShowCursor")),
        "pipewire-screen-capture-source" => (DisplayOrWindow, Some("ShowCursor")),
        "display_capture" => {
            let role = match mode("crop_mode")? {
                0 => Display,
                1..=3 => DisplayRegion,
                _ => return Ok(None),
            };
            (role, Some("show_cursor"))
        }
        "screen_capture" => {
            let role = match mode("type")? {
                0 => Display,
                1 => Window,
                2 => Application,
                _ => return Ok(None),
            };
            (role, Some("show_cursor"))
        }
        _ => return Ok(None),
    };
    let cursor = match cursor_key {
        Some(key) => settings(source)?
            .get(key)
            .map(|v| v.as_bool().ok_or(key))
            .transpose()?,
        None => None,
    };
    Ok(Some(VideoInput { role, cursor }))
}

pub(super) fn audio_role(kind: &str) -> Option<AudioRole> {
    match kind {
        "wasapi_input_capture" | "pulse_input_capture" | "coreaudio_input_capture" => {
            Some(AudioRole::Microphone)
        }
        "wasapi_output_capture" | "pulse_output_capture" | "coreaudio_output_capture" => {
            Some(AudioRole::System)
        }
        _ => None,
    }
}

pub(super) fn audio(source: &Value, role: AudioRole, scope: AudioScope) -> Checked<AudioInput> {
    // OBS stores the linear multiplier and mute flag on the source, outside
    // its platform-specific settings. Reject negative values before narrowing.
    let gain = match source.get("volume") {
        None => 1.0,
        Some(value) => value
            .as_f64()
            .filter(|v| *v >= 0.0)
            .map(|v| v as f32)
            .filter(|v| v.is_finite())
            .ok_or("volume")?,
    };
    let muted = match source.get("muted") {
        None => false,
        Some(value) => value.as_bool().ok_or("muted")?,
    };
    Ok(AudioInput {
        scope,
        role,
        gain,
        muted,
    })
}

pub(super) fn color_defaults(source: &Value) -> Option<(u32, u32, u32)> {
    match revision(source)? {
        "color_source" => Some((400, 400, 0xffff_ffff)),
        "color_source_v2" => Some((1920, 1080, 0xffff_ffff)),
        "color_source_v3" => Some((1920, 1080, 0xffd1_d1d1)),
        _ => None,
    }
}

fn settings(source: &Value) -> Checked<&Value> {
    match source.get("settings") {
        None => Ok(&Value::Null),
        Some(obj) if obj.is_object() => Ok(obj),
        _ => Err("settings"),
    }
}

fn positive(obj: &Value, key: &'static str, default: u32) -> Checked<u32> {
    match obj.get(key) {
        None => Ok(default),
        Some(value) => value
            .as_u64()
            .and_then(|v| u32::try_from(v).ok())
            .filter(|&v| v != 0)
            .ok_or(key),
    }
}

fn rgba(obj: &Value, key: &'static str, default: u32) -> Checked<[u8; 4]> {
    // OBS uses 0xAABBGGRR. Some producers serialize the same bits as i32.
    let packed = match obj.get(key) {
        None => default,
        Some(value) => value
            .as_i64()
            .filter(|&n| (i64::from(i32::MIN)..=i64::from(u32::MAX)).contains(&n))
            .ok_or(key)? as u32,
    };
    Ok(packed.to_le_bytes())
}

pub(super) fn color(source: &Value) -> Checked<SolidColor> {
    let (w, h, packed) = color_defaults(source).ok_or("versioned_id")?;
    let obj = settings(source)?;
    let width = positive(obj, "width", w)?;
    let height = positive(obj, "height", h)?;
    Ok(SolidColor {
        size: Canvas::new(width, height).ok_or("width")?,
        rgba: rgba(obj, "color", packed)?,
    })
}

/// File switch and default font size of the matching source revision.
pub(super) fn text_defaults(source: &Value) -> Option<(&'static str, u32)> {
    match (source["id"].as_str()?, revision(source)?) {
        ("text_gdiplus", "text_gdiplus") => Some(("read_from_file", 36)),
        ("text_gdiplus", "text_gdiplus_v2" | "text_gdiplus_v3") => Some(("read_from_file", 256)),
        ("text_ft2_source", "text_ft2_source") => Some(("from_file", 32)),
        ("text_ft2_source", "text_ft2_source_v2") => Some(("from_file", 256)),
        _ => None,
    }
}

fn flag(obj: &Value, key: &'static str) -> Checked<bool> {
    obj.get(key).map_or(Ok(false), |v| v.as_bool().ok_or(key))
}

fn string<'a>(obj: &'a Value, key: &'static str) -> Checked<&'a str> {
    obj.get(key).map_or(Ok(""), |v| v.as_str().ok_or(key))
}

fn gdi_color(obj: &Value, color: &'static str, opacity: &'static str) -> Checked<[u8; 4]> {
    let mut bytes = rgba(obj, color, 0xffffff)?;
    let percent = match obj.get(opacity) {
        None => 100,
        Some(value) => value.as_u64().filter(|&n| n <= 100).ok_or(opacity)?,
    };
    bytes[3] = (percent * 255 / 100) as u8;
    Ok(bytes)
}

fn freetype_colors(obj: &Value) -> Checked<([u8; 4], Option<[u8; 4]>)> {
    let start = rgba(obj, "color1", u32::MAX)?;
    let end = rgba(obj, "color2", u32::MAX)?;
    Ok((start, (start != end).then_some(end)))
}

pub(super) fn text_effects(source: &Value, file: bool) -> Checked<Vec<crate::TextEffect>> {
    use crate::TextEffect::*;
    let obj = settings(source)?;
    let number =
        |key: &'static str, default| obj.get(key).map_or(Ok(default), |v| v.as_u64().ok_or(key));
    let mut effects = Vec::new();
    let mut add = |active, effect| {
        if active {
            effects.push(effect);
        }
    };
    if source["id"] == "text_gdiplus" {
        // GDI+ limits both inline and file text. Zero lines disables the limit.
        add(
            flag(obj, "chatlog")? && number("chatlog_lines", 6)? != 0,
            ChatLog,
        );
        add(number("transform", 0)? != 0, Transform);
        add(flag(obj, "vertical")?, Vertical);
        add(flag(obj, "extents")?, Bounds);
        let opacity = number("bk_opacity", 0)?;
        if opacity > 100 {
            return Err("bk_opacity");
        }
        add(opacity != 0, Background);
        add(flag(obj, "gradient")?, Gradient);
    } else {
        // FreeType only applies chat log mode while reading a file, and
        // ignores saved widths below 100 pixels in both audited versions.
        add(file && flag(obj, "log_mode")?, ChatLog);
        add(number("custom_width", 0)? >= 100, Bounds);
        add(flag(obj, "drop_shadow")?, Shadow);
        add(freetype_colors(obj)?.1.is_some(), Gradient);
    }
    add(flag(obj, "outline")?, Outline);
    Ok(effects)
}

pub(super) fn text(source: &Value) -> Checked<BasicText> {
    let (file_flag, default_size) = text_defaults(source).ok_or("versioned_id")?;
    let obj = settings(source)?;
    let content = if flag(obj, file_flag)? {
        TextContent::UnboundFile
    } else {
        TextContent::Inline(string(obj, "text")?.to_owned())
    };
    let font = match obj.get("font") {
        None => &Value::Null,
        Some(value) if value.is_object() => value,
        _ => return Err("font"),
    };
    let gdi = source["id"] == "text_gdiplus";
    let family = match string(font, "face")? {
        "" if gdi => Some("Arial".to_owned()),
        "" => None,
        face => Some(face.to_owned()),
    };
    let size = positive(font, "size", default_size)?
        .try_into()
        .map_err(|_| "size")?;
    let flags = match font.get("flags") {
        Some(value) => value.as_u64().filter(|&f| f <= 15).ok_or("flags")?,
        None => 0,
    };
    let (rgba, end_rgba) = if gdi {
        let end = flag(obj, "gradient")?
            .then(|| gdi_color(obj, "gradient_color", "gradient_opacity"))
            .transpose()?;
        (gdi_color(obj, "color", "opacity")?, end)
    } else {
        freetype_colors(obj)?
    };
    Ok(BasicText {
        content,
        family,
        style: string(font, "style")?.to_owned(),
        size,
        antialiasing: match obj.get("antialiasing") {
            None => true,
            Some(value) => value.as_bool().ok_or("antialiasing")?,
        },
        bold: flags & 1 != 0,
        italic: flags & 2 != 0,
        underline: flags & 4 != 0,
        strikeout: flags & 8 != 0,
        rgba,
        end_rgba,
    })
}

pub(super) fn image_hint(file: &str) -> ImageHint {
    if file.trim().is_empty() {
        return ImageHint::Missing;
    }
    // Interpret both separators on every host. Strip only an absolute drive
    // prefix, never a URI scheme, drive-relative path, UNC or device namespace.
    let rest = match file.as_bytes() {
        [letter, b':', b'/' | b'\\', ..] if letter.is_ascii_alphabetic() => &file[2..],
        _ => file,
    };
    if matches!(rest.as_bytes(), [b'/' | b'\\', b'/' | b'\\', ..])
        || rest.contains([':', '?', '#'])
        || rest.chars().any(char::is_control)
    {
        return ImageHint::BlockedLocation;
    }
    let name = rest.rsplit(['/', '\\']).next().unwrap_or_default();
    if matches!(name, "" | "." | "..") {
        return ImageHint::Missing;
    }
    let format = match name.rsplit_once('.') {
        Some((_, ext)) if ext.eq_ignore_ascii_case("png") => ImageFormat::Png,
        Some((_, ext)) if ext.eq_ignore_ascii_case("jpg") || ext.eq_ignore_ascii_case("jpeg") => {
            ImageFormat::Jpeg
        }
        _ => return ImageHint::UnsupportedFormat,
    };
    ImageHint::FileName {
        name: name.to_owned(),
        format,
    }
}

pub(super) fn image(source: &Value) -> Checked<SourceKind> {
    let obj = settings(source)?;
    Ok(SourceKind::Image {
        hint: image_hint(string(obj, "file")?),
        linear_alpha: flag(obj, "linear_alpha")?,
    })
}
