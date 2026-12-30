//! Controls for an unlocked static layer in the temporary scene.
use super::{Canvas, LayerEdit, Ui, egui};
use studio_core::scene::Transform;

fn midpoint(layer: &Transform, size: Canvas) -> Option<[f32; 2]> {
    let corners = layer.quad(size).ok()?.corners;
    Some([0, 1].map(|i| (corners[0][i] + corners[2][i]) / 2.))
}

fn align(layer: &mut Transform, size: Canvas, target: [f32; 2]) {
    if let Some(center) = midpoint(layer, size) {
        for i in [0, 1] {
            layer.position[i] += target[i] - center[i];
        }
    }
}

fn crop_axis(ui: &mut Ui, limit: u32, a: &mut u32, b: &mut u32, labels: [&str; 2]) {
    // Bound each edit by the current opposite edge, leaving at least one pixel.
    ui.add(
        egui::DragValue::new(a)
            .prefix(labels[0])
            .range(0..=limit - 1 - *b),
    );
    ui.add(
        egui::DragValue::new(b)
            .prefix(labels[1])
            .range(0..=limit - 1 - *a),
    );
}

pub(super) fn controls(ui: &mut Ui, size: Canvas, original: Transform, opacity: u8) -> LayerEdit {
    let mut layer = original;
    let mut edit = LayerEdit::default();
    ui.horizontal_wrapped(|ui| {
        for (value, axis) in layer.position.iter_mut().zip(["X ", "Y "]) {
            ui.add(
                egui::DragValue::new(value)
                    .prefix(axis)
                    .range(-4096.0..=4096.0),
            );
        }
        if ui.button("Center").clicked() {
            align(&mut layer, size, [160., 90.]);
        }
        let center = midpoint(&layer, size);
        let mut scale = layer.scale[0] * 100.;
        if ui
            .add(
                egui::DragValue::new(&mut scale)
                    .prefix("Scale ")
                    .suffix("%")
                    .range(1.0..=800.0),
            )
            .changed()
        {
            layer.scale = [scale / 100.; 2];
        }
        ui.add(
            egui::DragValue::new(&mut layer.rotation_degrees)
                .prefix("Angle ")
                .suffix("°")
                .range(-360.0..=360.0),
        );
        if ui.button("Rotate 90°").clicked() {
            layer.rotation_degrees = (layer.rotation_degrees + 90.).rem_euclid(360.);
        }
        if (layer.scale != original.scale || layer.rotation_degrees != original.rotation_degrees)
            && let Some(center) = center
        {
            align(&mut layer, size, center);
        }
    });
    ui.horizontal_wrapped(|ui| {
        // Start with a whole display percentage. Otherwise egui rounds the
        // input on repaint and reports an edit even without interaction.
        let mut percent = (f32::from(opacity) * 100. / 255.).round();
        if ui
            .add(
                egui::Slider::new(&mut percent, 0.0..=100.0)
                    .integer()
                    .suffix("%")
                    .text("Opacity"),
            )
            .changed()
        {
            edit.opacity = Some((percent * 255. / 100.).round() as u8);
        }
        if ui
            .button("Reset layer")
            .on_hover_text("Restore position, scale, rotation, crop and opacity.")
            .clicked()
        {
            layer.position = [0.; 2];
            layer.scale = [1.; 2];
            layer.rotation_degrees = 0.;
            layer.crop = Default::default();
            edit.opacity = Some(255);
        }
    });
    ui.collapsing("Crop", |ui| {
        ui.horizontal_wrapped(|ui| {
            let crop = &mut layer.crop;
            crop_axis(
                ui,
                size.width.get(),
                &mut crop.left,
                &mut crop.right,
                ["Left ", "Right "],
            );
            crop_axis(
                ui,
                size.height.get(),
                &mut crop.top,
                &mut crop.bottom,
                ["Top ", "Bottom "],
            );
        });
    });
    if layer != original {
        edit.transform = Some(layer);
    }
    edit
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::scene::{Alignment, Crop};

    #[test]
    fn a_cropped_layer_can_rotate_and_scale_around_its_center() {
        let size = Canvas::new(80, 45).unwrap();
        let mut layer = Transform {
            bounds: None,
            position: [0.; 2],
            scale: [1.; 2],
            anchor: [Alignment::Start; 2],
            rotation_degrees: 0.,
            crop: Crop {
                left: 14,
                right: 3,
                bottom: 5,
                top: 7,
            },
        };
        align(&mut layer, size, [160., 90.]);
        assert_eq!(layer.position, [128.5, 73.5]);
        layer.scale = [2.; 2];
        layer.rotation_degrees = 90.;
        align(&mut layer, size, [160., 90.]);
        assert_eq!(layer.position, [193., 27.]);
        assert_eq!(midpoint(&layer, size), Some([160., 90.]));
    }

    fn initial() -> Transform {
        Transform {
            bounds: None,
            position: [0.; 2],
            scale: [1.; 2],
            anchor: [Alignment::Start; 2],
            rotation_degrees: 0.,
            crop: Crop::default(),
        }
    }

    #[test]
    fn repaint_does_not_quantize_the_stored_opacity() {
        let ctx = egui::Context::default();
        let size = Canvas::new(80, 45).unwrap();
        for opacity in 0..=255 {
            let mut output = ctx.run_ui(Default::default(), |ui| {
                assert_eq!(controls(ui, size, initial(), opacity), LayerEdit::default());
            });
            output.textures_delta.clear();
        }
    }

    #[test]
    fn typed_values_apply_to_the_selected_color_and_leave_a_visible_pixel() {
        use egui::Event;
        let ctx = egui::Context::default();
        ctx.global_style_mut(|style| style.animation_time = 0.);
        let size = Canvas::new(80, 45).unwrap();
        let mut layer = initial();
        let mut opacity = 255;
        let mut draw = |events| {
            let mut output = ctx.run_ui(
                egui::RawInput {
                    events,
                    ..Default::default()
                },
                |ui| {
                    let result = controls(ui, size, layer, opacity);
                    layer = result.transform.unwrap_or(layer);
                    opacity = result.opacity.unwrap_or(opacity);
                },
            );
            output.textures_delta.clear();
            output.shapes
        };
        let mut input = |label: &str, value: Option<&str>| {
            let pos = draw(vec![])
                .into_iter()
                .rev()
                .find_map(|shape| match shape.shape {
                    egui::Shape::Text(t) if t.galley.text().contains(label) => {
                        Some(t.visual_bounding_rect().center())
                    }
                    _ => None,
                })
                .expect(label);
            let click = |pressed| Event::PointerButton {
                pos,
                button: egui::PointerButton::Primary,
                pressed,
                modifiers: Default::default(),
            };
            draw(vec![Event::PointerMoved(pos), click(true)]);
            draw(vec![click(false)]);
            draw(vec![]);
            if let Some(value) = value {
                draw(vec![Event::Text(value.into())]);
                draw(vec![]);
            }
        };
        input("%", Some("50"));
        input("Scale", Some("150"));
        input("Crop", None);
        input("Left", Some("18"));
        input("Right", Some("99"));
        input("Bottom", Some("999"));
        assert_eq!(opacity, 128);
        assert_eq!(layer.scale, [1.5; 2]);
        assert_eq!(
            layer.crop,
            Crop {
                left: 18,
                right: 61,
                top: 0,
                bottom: 44
            }
        );
    }
}
