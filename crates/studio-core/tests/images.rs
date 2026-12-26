use studio_core::scene::*;

fn image_source() -> DraftSource {
    DraftSource {
        name: None,
        kind: SourceKind::Image {
            hint: ImageHint::BlockedLocation,
            linear_alpha: false,
        },
    }
}

fn row(width: u32) -> StaticImage {
    StaticImage::new(
        Canvas::new(width, 1).unwrap(),
        vec![[42; 4]; width as usize],
    )
    .unwrap()
}

#[test]
fn validate_storage_and_image_identity() {
    assert_eq!(
        StaticImage::new(Canvas::new(2, 1).unwrap(), vec![[0; 4]]),
        Err(BindingError::InvalidBuffer)
    );
    assert_eq!(
        StaticImage::new(Canvas::new(u32::MAX, u32::MAX).unwrap(), vec![]),
        Err(BindingError::PixelLimit)
    );
    let mut p = ProjectDraft {
        sources: vec![
            image_source(),
            DraftSource {
                name: None,
                kind: SourceKind::UnboundDevice,
            },
        ],
        ..Default::default()
    };
    for id in [SourceId(1), SourceId(2)] {
        assert_eq!(p.bind_image(id, row(1)), Err(BindingError::NotImage(id)));
    }
    let id = SourceId(0);
    p.bind_image(id, row(2)).unwrap();
    p.bind_image(id, row(1)).unwrap();
    assert_eq!(p.images.pixel_count(), 1);
    assert_eq!(p.unbind_image(id), Some(row(1)));
    assert_eq!(p.unbind_image(id), None);
    assert_eq!(p.images.pixel_count(), 0);
    assert_eq!(p.sources[0], image_source());
}

#[test]
fn total_limit_preserves_prior_binding_on_rejected_replacement() {
    let mut p = ProjectDraft {
        sources: (0..17).map(|_| image_source()).collect(),
        ..Default::default()
    };
    let block =
        StaticImage::new(Canvas::new(1024, 1024).unwrap(), vec![[255; 4]; 1 << 20]).unwrap();
    for i in 0..16 {
        p.bind_image(SourceId(i), block.clone()).unwrap();
    }
    assert_eq!(p.images.pixel_count(), MAX_BOUND_PIXELS);
    assert_eq!(
        p.bind_image(SourceId(16), row(1)),
        Err(BindingError::PixelLimit)
    );
    p.bind_image(SourceId(0), row(1)).unwrap();
    p.bind_image(SourceId(16), row(1)).unwrap();
    assert_eq!(
        p.bind_image(SourceId(0), block),
        Err(BindingError::PixelLimit)
    );
    assert_eq!(p.images.get(SourceId(0)), Some(&row(1)));
    assert_eq!(p.images.pixel_count(), 15 * (1 << 20) + 2);
}
