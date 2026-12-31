use std::sync::Arc;
use studio_core::scene::*;

const RED: [u8; 4] = [255, 0, 0, 255];
const BLUE: [u8; 4] = [0, 0, 255, 255];

fn placement() -> Transform {
    Transform {
        bounds: None,
        position: [0., 0.],
        scale: [1., 1.],
        rotation_degrees: 0.,
        anchor: [Alignment::Start; 2],
        crop: Crop::default(),
    }
}

fn item(id: usize, source: usize) -> SceneItem {
    SceneItem {
        opacity: 255,
        id: SceneItemId(id),
        source: Some(SourceId(source)),
        visible: true,
        locked: false,
        layout: LayerLayout::Placed(placement()),
        sampling: Sampling::Point,
        blend: BlendMode::Normal,
    }
}

fn project() -> ProjectDraft {
    let size = Canvas::new(2, 1).unwrap();
    let source = |kind| DraftSource { name: None, kind };
    let scene = |i, items| SceneDraft {
        source: SourceId(i),
        name: String::new(),
        custom_canvas: None,
        items,
    };
    ProjectDraft {
        canvas: Some(size),
        sources: vec![
            source(SourceKind::Scene(SceneId(0))),
            source(SourceKind::Scene(SceneId(1))),
            source(SourceKind::Color(SolidColor { size, rgba: RED })),
            source(SourceKind::Color(SolidColor { size, rgba: BLUE })),
        ],
        scenes: vec![
            scene(0, vec![item(10, 2)]),
            scene(1, vec![item(20, 2), item(21, 3)]),
        ],
        order: vec![SceneId(1), SceneId(0)],
        ..Default::default()
    }
}

#[test]
fn stable_ids_keep_old_preview_and_shared_sources_intact_across_edits_and_cuts() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let preview = editor.snapshot();
    assert!(Arc::ptr_eq(&preview, &editor.snapshot()));
    let shifted = Transform {
        position: [1., 0.],
        ..placement()
    };
    editor
        .edit(
            SceneId(1),
            SceneItemId(20),
            LayerEdit {
                position: Some(1),
                transform: Some(shifted),
                locked: Some(true),
                ..Default::default()
            },
        )
        .unwrap();
    let program = editor.snapshot();
    assert_eq!(preview.render_reference().unwrap().pixels, [BLUE, BLUE]);
    assert_eq!(program.render_reference().unwrap().pixels, [BLUE, RED]);
    let unlock_and_hide = LayerEdit {
        visible: Some(false),
        locked: Some(false),
        ..Default::default()
    };
    assert_eq!(
        editor.edit(SceneId(1), SceneItemId(20), unlock_and_hide),
        Err(EditError::Locked(SceneItemId(20)))
    );
    assert!(Arc::ptr_eq(&program, &editor.snapshot()));
    editor
        .edit(
            SceneId(1),
            SceneItemId(20),
            LayerEdit {
                locked: Some(false),
                ..Default::default()
            },
        )
        .unwrap();
    editor
        .edit(
            SceneId(1),
            SceneItemId(20),
            LayerEdit {
                visible: Some(false),
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [BLUE, BLUE]
    );
    editor.cut_to(1).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [RED, RED]
    );
    assert_eq!(
        editor.edit(SceneId(1), SceneItemId(20), LayerEdit::default()),
        Err(EditError::InactiveScene(SceneId(1)))
    );
    editor.cut_to(0).unwrap();
    assert_eq!(editor.snapshot().root().commands.len(), 1);
    assert_eq!(editor.draft().scenes[1].items[1].source, Some(SourceId(2)));
    assert_eq!(program.render_reference().unwrap().pixels, [BLUE, RED]);
}

#[test]
fn revealing_a_cycle_rolls_back_visibility_lock_and_order_together() {
    let mut draft = project();
    let mut child = item(31, 1);
    child.visible = false;
    draft.scenes[1].items.push(child);
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    let before = editor.snapshot();
    let edit = LayerEdit {
        visible: Some(true),
        locked: Some(true),
        position: Some(0),
        ..Default::default()
    };
    assert_eq!(
        editor.edit(SceneId(1), SceneItemId(31), edit),
        Err(EditError::Plan(PlanError::Cycle(SceneId(1))))
    );
    let restored = &editor.draft().scenes[1].items[2];
    assert_eq!(restored.id, SceneItemId(31));
    assert!(!restored.visible && !restored.locked);
    assert_eq!(editor.cut_to(2), Err(PlanError::InvalidPosition(2)));
    assert!(Arc::ptr_eq(&before, &editor.snapshot()));
}

#[test]
fn reject_ambiguous_ids_unresolved_sizes_and_invalid_transforms_before_publish() {
    let mut draft = project();
    draft.scenes[1].items.push(item(21, 2));
    let mut unknown = item(25, 2);
    unknown.visible = false;
    unknown.source = None;
    draft.scenes[1].items.push(unknown);
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    let before = editor.snapshot();
    let change = |t| LayerEdit {
        visible: Some(false),
        transform: Some(t),
        ..Default::default()
    };
    let mut apply = |id, edit| editor.edit(SceneId(1), SceneItemId(id), edit);
    assert_eq!(
        apply(21, change(placement())),
        Err(EditError::AmbiguousItem(SceneItemId(21)))
    );
    assert_eq!(
        apply(25, change(placement())),
        Err(EditError::UnknownDimensions(SceneItemId(25)))
    );
    assert_eq!(
        apply(99, change(placement())),
        Err(EditError::MissingItem(SceneItemId(99)))
    );
    assert_eq!(
        apply(
            20,
            LayerEdit {
                position: Some(4),
                ..Default::default()
            }
        ),
        Err(EditError::InvalidPosition(4))
    );
    let mut t = placement();
    t.crop.left = 2;
    assert_eq!(
        apply(20, change(t)),
        Err(EditError::Geometry(GeometryError::EmptyCrop))
    );
    t = placement();
    t.rotation_degrees = f32::NAN;
    assert_eq!(
        apply(20, change(t)),
        Err(EditError::Geometry(GeometryError::NonFinite))
    );
    apply(20, LayerEdit::default()).unwrap();
    assert!(Arc::ptr_eq(&before, &editor.snapshot()));
}

#[test]
fn new_and_duplicated_scenes_do_not_interrupt_the_active_snapshot() {
    let mut draft = project();
    draft.scenes[0].items[0].id = SceneItemId(60);
    draft.scenes[1].items[1].locked = true;
    draft.scenes[1].items[1].visible = false;
    draft.scenes[1].custom_canvas = Canvas::new(3, 1);
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    let original = editor.snapshot();
    let blank = editor.add_scene("休息".into()).unwrap();
    let duplicate = editor.duplicate_active("教學副本".into()).unwrap();
    assert_eq!(
        editor.draft().order,
        [SceneId(1), SceneId(0), blank, duplicate]
    );
    let copy = &editor.draft().scenes[duplicate.0];
    assert_eq!(copy.name, "教學副本");
    assert_eq!(copy.custom_canvas, Canvas::new(3, 1));
    assert_eq!(
        editor.draft().sources[copy.source.0].kind,
        SourceKind::Scene(duplicate)
    );
    assert_eq!(copy.items[0].source, Some(SourceId(2)));
    assert_eq!(copy.items[0].id, SceneItemId(61));
    assert_eq!(copy.items[1].id, SceneItemId(62));
    assert!(copy.items[1].locked && !copy.items[1].visible);
    assert!(Arc::ptr_eq(&original, &editor.snapshot()));
    editor.cut_to(2).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [[0; 4]; 2]
    );
    editor.cut_to(3).unwrap();
    assert_eq!(editor.snapshot().root().commands[0].item, SceneItemId(61));
    editor
        .edit(
            duplicate,
            SceneItemId(61),
            LayerEdit {
                visible: Some(false),
                ..Default::default()
            },
        )
        .unwrap();
    assert!(editor.snapshot().root().commands.is_empty());
    editor.cut_to(0).unwrap();
    assert_eq!(editor.snapshot().root().commands[0].item, SceneItemId(20));
    assert_eq!(editor.draft().images.pixel_count(), 0);
}

#[test]
fn scene_creation_never_reuses_an_item_or_resolves_a_dangling_source() {
    let mut draft = project();
    draft.scenes[0].items[0].id = SceneItemId(usize::MAX - 1);
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    assert_eq!(
        editor.duplicate_active("copy".into()),
        Err(SceneCreationError::ItemIdExhausted)
    );
    let mut draft = editor.into_draft();
    assert_eq!(
        (draft.sources.len(), draft.scenes.len(), draft.order.len()),
        (4, 2, 2)
    );
    draft.scenes[0].items[0].source = Some(SourceId(4));
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    assert_eq!(
        editor.add_scene("blank".into()),
        Err(SceneCreationError::DanglingReference)
    );
    assert_eq!(editor.draft().sources.len(), 4);
    let mut draft = project();
    draft.scenes[1].custom_canvas = draft.canvas.take();
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    assert_eq!(
        editor.add_scene("blank".into()),
        Err(SceneCreationError::CanvasRequired)
    );
    assert!(editor.duplicate_active("copy".into()).is_ok());
}

#[test]
fn place_and_remove_shared_sources_without_recycling_old_selections() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let blank = editor.add_scene("休息".into()).unwrap();
    editor.cut_to(2).unwrap();
    let first = editor.place_source(blank, SourceId(2)).unwrap();
    let old = editor.snapshot();
    assert_eq!(old.render_reference().unwrap().pixels, [RED, RED]);
    let top = editor.place_source(blank, SourceId(3)).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [BLUE, BLUE]
    );
    editor.remove_layer(blank, top).unwrap();
    let second = editor.place_source(blank, SourceId(2)).unwrap();
    assert_ne!(second, top);
    editor.remove_layer(blank, first).unwrap();
    editor.remove_layer(blank, second).unwrap();
    let copy = editor.duplicate_active("still blank".into()).unwrap();
    editor.cut_to(3).unwrap();
    let next = editor.place_source(copy, SourceId(2)).unwrap();
    assert!(next.0 > second.0);
    assert_eq!(old.render_reference().unwrap().pixels, [RED, RED]);
    assert_eq!(editor.draft().scenes[0].items[0].source, Some(SourceId(2)));
    assert!(editor.draft().scenes[blank.0].items.is_empty());
}

#[test]
fn rejecting_a_nested_cycle_or_locked_removal_preserves_the_render_plan() {
    let mut draft = project();
    draft.scenes[1].items[0].locked = true;
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    let before = editor.snapshot();
    let scene = SceneId(1);
    assert_eq!(
        editor.place_source(scene, SourceId(1)),
        Err(EditError::Plan(PlanError::Cycle(scene)))
    );
    assert_eq!(
        editor.place_source(scene, SourceId(100)),
        Err(EditError::MissingSource(SourceId(100)))
    );
    assert_eq!(
        editor.remove_layer(scene, SceneItemId(20)),
        Err(EditError::Locked(SceneItemId(20)))
    );
    assert_eq!(editor.draft().scenes[1].items.len(), 2);
    assert!(Arc::ptr_eq(&before, &editor.snapshot()));
    let new = editor.place_source(scene, SourceId(0)).unwrap();
    assert_eq!(new, SceneItemId(22));
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [RED, RED]
    );
}

#[test]
fn opacity_is_per_placement_and_respects_locks_and_old_snapshots() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let old = editor.snapshot();
    let change = |opacity| LayerEdit {
        opacity: Some(opacity),
        ..Default::default()
    };
    editor
        .edit(
            SceneId(1),
            SceneItemId(21),
            LayerEdit {
                locked: Some(true),
                ..change(128)
            },
        )
        .unwrap();
    let half = editor.snapshot();
    assert_eq!(old.render_reference().unwrap().pixels, [BLUE; 2]);
    assert_eq!(half.root().commands[1].opacity, 128);
    assert_eq!(
        half.render_reference().unwrap().pixels,
        [[127, 0, 128, 255]; 2]
    );
    assert_eq!(
        half.render_srgb_reference().unwrap().pixels,
        [[187, 0, 188, 255]; 2]
    );
    assert_eq!(
        editor.edit(
            SceneId(1),
            SceneItemId(21),
            LayerEdit {
                locked: Some(false),
                ..change(0)
            }
        ),
        Err(EditError::Locked(SceneItemId(21)))
    );
    assert!(Arc::ptr_eq(&half, &editor.snapshot()));
    editor.duplicate_active("Copy".into()).unwrap();
    editor.cut_to(2).unwrap();
    let copy = editor.snapshot().root().commands[1].item;
    let scene = editor.snapshot().root().scene;
    editor
        .edit(
            scene,
            copy,
            LayerEdit {
                locked: Some(false),
                ..Default::default()
            },
        )
        .unwrap();
    editor.edit(scene, copy, change(0)).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [RED; 2]
    );
    editor.cut_to(0).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap(),
        half.render_reference().unwrap()
    );
}

#[test]
fn deletion_retires_ids_keeps_old_pixels_and_cuts_to_an_adjacent_scene() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let old = editor.snapshot();
    let last = editor.duplicate_active("Copy".into()).unwrap();
    assert_eq!(editor.remove_active(), Ok(SceneId(1)));
    assert_eq!(editor.draft().order, [SceneId(0), last]);
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [RED, RED]
    );
    assert_eq!(old.render_reference().unwrap().pixels, [BLUE, BLUE]);
    assert!(editor.draft().scenes[1].items.is_empty());
    assert_eq!(
        editor.place_source(SceneId(0), SourceId(1)),
        Err(EditError::MissingSource(SourceId(1)))
    );
    editor.cut_to(1).unwrap();
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [BLUE, BLUE]
    );
    assert_eq!(editor.remove_active(), Ok(last));
    assert_eq!(editor.snapshot().root().scene, SceneId(0));
    let snapshot = editor.snapshot();
    assert_eq!(editor.remove_active(), Err(SceneRemovalError::LastScene));
    assert!(Arc::ptr_eq(&snapshot, &editor.snapshot()));
    let created = editor.add_scene("Fresh".into()).unwrap();
    assert_eq!(created, SceneId(3));
    assert_eq!(editor.draft().scenes[created.0].source, SourceId(5));
    assert_eq!(
        editor.place_source(SceneId(0), SourceId(2)),
        Ok(SceneItemId(24))
    );
}

#[test]
fn deletion_checks_hidden_references_aliases_and_replacement_before_mutation() {
    for case in 0..4 {
        let mut p = project();
        let error = match case {
            0 => {
                let mut hidden = item(30, 1);
                hidden.visible = false;
                p.scenes[0].items.push(hidden);
                SceneRemovalError::InUse
            }
            1 => {
                p.order.push(SceneId(1));
                SceneRemovalError::AmbiguousScene
            }
            2 => {
                p.sources.push(DraftSource {
                    name: None,
                    kind: SourceKind::Group(SceneId(1)),
                });
                SceneRemovalError::AmbiguousScene
            }
            _ => {
                p.order[1] = SceneId(99);
                SceneRemovalError::Replacement(PlanError::InvalidScene(SceneId(99)))
            }
        };
        let mut editor = SceneEditor::new(p, 0).unwrap();
        let old = editor.snapshot();
        assert_eq!(editor.remove_active(), Err(error));
        assert!(Arc::ptr_eq(&old, &editor.snapshot()));
        assert_eq!(editor.draft().order[0], SceneId(1));
        assert_eq!(editor.draft().scenes[1].items.len(), 2);
        assert_eq!(
            editor.draft().sources[1].kind,
            SourceKind::Scene(SceneId(1))
        );
    }
}

#[test]
fn fitted_image_keeps_shared_pixels_until_the_last_placement_is_removed() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let old = editor.snapshot();
    let image = StaticImage::new(Canvas::new(4, 2).unwrap(), vec![RED; 8]).unwrap();
    let id = editor.place_image(SceneId(1), image).unwrap();
    let item = editor.draft().scenes[1].items.last().unwrap();
    let source = item.source.unwrap();
    let LayerLayout::Placed(transform) = item.layout else {
        panic!()
    };
    assert_eq!(transform.scale, [0.5; 2]);
    let placed = editor.snapshot();
    assert_eq!(placed.render_reference().unwrap().pixels, [RED; 2]);
    assert_eq!(old.root().commands.len(), 2);
    editor.duplicate_active("Copy".into()).unwrap();
    editor.remove_layer(SceneId(1), id).unwrap();
    assert!(!editor.release_unused_image(source));
    editor.cut_to(2).unwrap();
    editor.remove_active().unwrap();
    assert!(editor.release_unused_image(source));
    assert_eq!(editor.draft().images.pixel_count(), 0);
    assert_eq!(placed.render_reference().unwrap().pixels, [RED; 2]);
}

#[test]
fn caption_replacement_detaches_only_the_edited_copy_and_reuses_exclusive_storage() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let scene = SceneId(1);
    let image = |color| StaticImage::new(Canvas::new(2, 1).unwrap(), vec![color; 2]).unwrap();
    let id = editor.place_caption(scene, image(RED)).unwrap();
    let before = editor.snapshot();
    let item = editor.draft().scenes[1].items[2].clone();
    let original = item.source.unwrap();
    editor.duplicate_active("Copy".into()).unwrap();
    let fresh = editor
        .replace_caption(scene, id, original, image(BLUE))
        .unwrap();
    assert_ne!(fresh, original);
    assert_eq!(editor.draft().images.pixel_count(), 4);
    assert_eq!(
        editor.draft().scenes[1].items[2],
        SceneItem {
            source: Some(fresh),
            ..item
        }
    );
    let changed = editor.snapshot();
    assert_eq!(changed.render_reference().unwrap().pixels, [BLUE; 2]);
    assert_eq!(before.render_reference().unwrap().pixels, [RED; 2]);
    assert_eq!(
        editor.replace_caption(scene, id, original, image(RED)),
        Err(EditError::MissingSource(original))
    );
    assert!(Arc::ptr_eq(&changed, &editor.snapshot()));
    assert_eq!(
        editor.replace_caption(scene, id, fresh, image(RED)),
        Ok(fresh)
    );
    assert_eq!(editor.draft().images.pixel_count(), 4);
    assert_eq!(changed.render_reference().unwrap().pixels, [BLUE; 2]);
    editor.cut_to(2).unwrap();
    assert_eq!(editor.draft().scenes[2].items[2].source, Some(original));
    assert_eq!(
        editor.snapshot().render_reference().unwrap().pixels,
        [RED; 2]
    );
    assert_eq!(
        editor.replace_caption(scene, id, fresh, image(RED)),
        Err(EditError::InactiveScene(scene))
    );
}

#[test]
fn caption_replacement_respects_lock_hidden_crop_and_layer_order() {
    let mut editor = SceneEditor::new(project(), 0).unwrap();
    let scene = SceneId(1);
    let image = |w| StaticImage::new(Canvas::new(w, 1).unwrap(), vec![RED; w as usize]).unwrap();
    let id = editor.place_caption(scene, image(2)).unwrap();
    let mut transform = placement();
    transform.crop.left = 1;
    editor
        .edit(
            scene,
            id,
            LayerEdit {
                opacity: Some(90),
                transform: Some(transform),
                visible: Some(false),
                position: Some(0),
                locked: Some(true),
            },
        )
        .unwrap();
    let source = editor.draft().scenes[1].items[0].source.unwrap();
    assert_eq!(
        editor.replace_caption(scene, id, source, image(3)),
        Err(EditError::Locked(id))
    );
    editor
        .edit(
            scene,
            id,
            LayerEdit {
                locked: Some(false),
                ..Default::default()
            },
        )
        .unwrap();
    let plan = editor.snapshot();
    let item = editor.draft().scenes[1].items[0].clone();
    assert_eq!(
        editor.replace_caption(scene, id, source, image(1)),
        Err(EditError::Geometry(GeometryError::EmptyCrop))
    );
    assert!(Arc::ptr_eq(&plan, &editor.snapshot()));
    assert_eq!(editor.draft().images.pixel_count(), 2);
    assert_eq!(
        editor.replace_caption(scene, id, source, image(3)),
        Ok(source)
    );
    assert_eq!(editor.draft().images.pixel_count(), 3);
    assert_eq!(editor.draft().scenes[1].items[0], item);
}

#[test]
fn rejected_image_never_repairs_a_dangling_reference_or_leaks_a_binding() {
    let image = || StaticImage::new(Canvas::new(1, 1).unwrap(), vec![RED]).unwrap();
    let mut draft = project();
    draft.scenes[0].items.push(item(usize::MAX, 4));
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    assert_eq!(
        editor.place_image(SceneId(1), image()),
        Err(EditError::DanglingSource(SourceId(4)))
    );
    let mut draft = editor.into_draft();
    draft.scenes[0].items.last_mut().unwrap().source = None;
    let mut editor = SceneEditor::new(draft, 0).unwrap();
    let old = editor.snapshot();
    assert_eq!(
        editor.place_image(SceneId(0), image()),
        Err(EditError::InactiveScene(SceneId(0)))
    );
    assert_eq!(
        editor.place_image(SceneId(1), image()),
        Err(EditError::ItemIdExhausted)
    );
    assert!(Arc::ptr_eq(&old, &editor.snapshot()));
    assert_eq!(editor.draft().sources.len(), 4);
    assert_eq!(editor.draft().images.pixel_count(), 0);
}
