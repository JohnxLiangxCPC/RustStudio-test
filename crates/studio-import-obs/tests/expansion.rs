use serde_json::json;
use studio_import_obs::{ImportError, MAX_NESTED_CONTAINERS, audit, draft};

fn chain(levels: usize, fanout: usize, reverse: bool) -> Vec<u8> {
    let mut sources = vec![json!({"id":"image_source","uuid":"0"})];
    for i in 1..=levels {
        let items = vec![json!({"source_uuid":(i-1).to_string()}); fanout];
        sources.push(json!({"id":"scene","uuid":i.to_string(),"settings":{"items":items}}));
    }
    if reverse {
        sources.reverse();
    }
    serde_json::to_vec(&json!({"sources":sources})).unwrap()
}

#[test]
fn repeated_references_are_measured_without_materializing_copies() {
    for reverse in [false, true] {
        let input = chain(14, 2, reverse);
        let output = draft(&input).unwrap();
        let root = if reverse { 0 } else { 14 };
        assert_eq!(output.reports[root].expanded_items, 32766);
        assert_eq!(output.project.scenes.len(), 14);
        assert_eq!(
            output
                .project
                .scenes
                .iter()
                .map(|s| s.items.len())
                .sum::<usize>(),
            28
        );
        let error = draft(&chain(15, 2, reverse)).unwrap_err();
        assert_eq!(
            error,
            ImportError::ExpansionLimit(if reverse { 0 } else { 15 })
        );
    }
}

#[test]
fn nesting_is_bounded_even_when_children_were_already_indexed() {
    for reverse in [false, true] {
        let input = chain(MAX_NESTED_CONTAINERS, 1, reverse);
        let output = audit(&input).unwrap();
        assert_eq!(
            output.iter().map(|s| s.nesting).max(),
            Some(MAX_NESTED_CONTAINERS)
        );
        assert!(matches!(
            audit(&chain(MAX_NESTED_CONTAINERS + 1, 1, reverse)),
            Err(ImportError::ExpansionLimit(_))
        ));
    }
}

#[test]
fn backups_are_excluded_and_broken_edges_count_as_single_placeholders() {
    let sources = audit(
        br#"{"sources":[
        {"id":"scene","name":"root","settings":{"items":[
            {"name":"root"},{"name":"removed"},{"name":"root","group_item_backup":true}
        ]}}
    ]}"#,
    )
    .unwrap();
    assert_eq!(sources[0].expanded_items, 2);
    assert_eq!(sources[0].nesting, 1);
}
