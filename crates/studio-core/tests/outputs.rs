use studio_core::output::{Failure, Output::*, Outputs, State};

#[test]
fn cancel_during_start_and_ignore_late_events_after_restart() {
    let mut outputs = Outputs::default();
    assert_eq!(outputs.state(Recording), State::Idle);
    let first = outputs.start(Recording).unwrap();
    assert_eq!(outputs.state(Recording), State::Starting);
    assert_eq!(outputs.start(Recording), None);
    assert_eq!(outputs.stop(Recording), Some(first));
    outputs.ready(first);
    assert_eq!(outputs.state(Recording), State::Stopping);
    assert_eq!(outputs.start(Recording), None);
    outputs.finished(first, Ok(()));
    assert_eq!(outputs.state(Recording), State::Idle);

    let second = outputs.start(Recording).unwrap();
    outputs.ready(first);
    assert_eq!(outputs.fail(first, Failure::SourceLost), None);
    assert_eq!(outputs.state(Recording), State::Starting);
    outputs.ready(second);
    outputs.stop(Recording);
    outputs.finished(first, Ok(()));
    assert_eq!(outputs.state(Recording), State::Stopping);
    outputs.finished(second, Ok(()));
    assert!(!outputs.needs_source());
}

#[test]
fn reconnect_only_stream_and_allow_stop_during_retry() {
    let mut outputs = Outputs::default();
    for kind in [Recording, VirtualCamera, Stream] {
        let id = outputs.start(kind).unwrap();
        outputs.ready(id);
        outputs.disconnected(id);
        if kind == Stream {
            assert_eq!(outputs.state(kind), State::Reconnecting);
            outputs.ready(id);
            assert_eq!(outputs.state(kind), State::Running);
            outputs.disconnected(id);
            assert_eq!(outputs.stop(kind), Some(id));
            outputs.ready(id);
            assert_eq!(outputs.state(kind), State::Stopping);
        } else {
            assert_eq!(outputs.state(kind), State::Running);
        }
    }
}

#[test]
fn source_loss_survives_cleanup_and_allows_explicit_retry() {
    let mut outputs = Outputs::default();
    let id = outputs.start(Recording).unwrap();
    outputs.ready(id);
    assert_eq!(outputs.fail(id, Failure::SourceLost), Some(id));
    assert_eq!(outputs.stop(Recording), None);
    outputs.finished(id, Ok(()));
    assert_eq!(outputs.state(Recording), State::Failed(Failure::SourceLost));
    assert!(!outputs.needs_source());
    let retry = outputs.start(Recording).unwrap();
    outputs.stop(Recording);
    outputs.finished(retry, Ok(()));
    assert_eq!(outputs.state(Recording), State::Idle);
}

#[test]
fn slow_drain_does_not_block_other_outputs_or_release_shared_source() {
    let mut outputs = Outputs::default();
    let stream = outputs.start(Stream).unwrap();
    outputs.ready(stream);
    assert_eq!(outputs.stop(Stream), Some(stream));
    let record = outputs.start(Recording).unwrap();
    let camera = outputs.start(VirtualCamera).unwrap();
    outputs.ready(record);
    outputs.ready(camera);
    assert_eq!(outputs.stop(Recording), Some(record));
    assert_eq!(outputs.stop(Recording), None);
    outputs.finished(record, Ok(()));
    assert_eq!(outputs.state(VirtualCamera), State::Running);
    assert_eq!(outputs.stop_all(), [camera]);
    assert!(outputs.stop_all().is_empty());
    outputs.finished(camera, Ok(()));
    assert!(outputs.needs_source());
    outputs.finished(stream, Err(Failure::Timeout));
    outputs.finished(stream, Ok(()));
    assert_eq!(outputs.state(Stream), State::Failed(Failure::Timeout));
    assert!(!outputs.needs_source());
}
