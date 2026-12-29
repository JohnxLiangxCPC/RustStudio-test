//! Fix the directly connected PipeWire source, never a mutable node name or
//! a reusable global ID. The serial is meaningful only on its original core.
use super::AudioFailure;
use pipewire as pw;
use pw::{core::CoreRc, main_loop::MainLoopRc, types::ObjectType};
use std::{
    cell::{Cell, RefCell},
    collections::BTreeMap,
    io,
    rc::Rc,
    sync::{Arc, OnceLock},
    time::{Duration, Instant},
};

#[derive(Clone, Copy, PartialEq, Eq)]
struct Identity {
    cookie: u32,
    serial: u64,
}

/// Share only between attempts that must use the original source. No native
/// handles or persistent device identifiers leave the audio worker.
#[derive(Default)]
pub struct MicrophonePin {
    identity: OnceLock<Identity>,
    require_presence: bool,
}

impl MicrophonePin {
    /// Fail as soon as the selected source disappears from the registry.
    /// A short link outage alone still allows reconnection. Ordinary recording
    /// pins keep their delivery timeout and revalidate on a requested retry.
    pub fn require_continuous_presence() -> Self {
        Self {
            require_presence: true,
            ..Self::default()
        }
    }

    /// A selected source may subsequently have gone away.
    pub fn is_bound(&self) -> bool {
        self.identity.get().is_some()
    }
}

fn unavailable() -> io::Error {
    io::Error::other(AudioFailure::FixedMicrophone)
}

// Before the local capture node is known, a disappearing link cannot
// yet be classified as ours. Keep only one summary per destination.
#[derive(PartialEq, Eq)]
enum Retired {
    Source(u64),
    Changed,
    Unknown,
}

#[derive(Default)]
struct Graph {
    sources: BTreeMap<u32, u64>,
    // Link ID -> (input, output). Never count playback monitor links as sources.
    links: BTreeMap<u32, (u32, Option<u32>)>,
    // Local to this capture stream. The shared pin never retains a node ID.
    selected: Option<(u32, u64)>,
    retired: BTreeMap<u32, Retired>,
    conflict: Option<AudioFailure>,
}

impl Graph {
    fn remove(&mut self, id: u32, pin: &MicrophonePin) {
        if let Some((input, output)) = self.links.remove(&id)
            && self.selected.is_none()
        {
            let route = output
                .and_then(|node| self.sources.get(&node))
                .map_or(Retired::Unknown, |&serial| Retired::Source(serial));
            self.retired
                .entry(input)
                .and_modify(|prior| {
                    if route == Retired::Unknown {
                        *prior = Retired::Unknown;
                    } else if *prior != Retired::Unknown && *prior != route {
                        *prior = Retired::Changed;
                    }
                })
                .or_insert(route);
        }
        if let Some(serial) = self.sources.remove(&id) {
            // A node ID can be recycled before we see the last removal
            // for its links. Never reinterpret an old link as a new source.
            for (_, output) in self.links.values_mut() {
                if *output == Some(id) {
                    *output = None;
                }
            }
            if pin.require_presence
                && pin
                    .identity
                    .get()
                    .is_some_and(|bound| bound.serial == serial)
            {
                // A hidden source and a removed device both disappear here.
                // Latch the event even without a link or another audio packet.
                self.conflict.get_or_insert(AudioFailure::FixedMicrophone);
            }
        }
    }

    fn add_link(&mut self, id: u32, input: u32, output: Option<u32>) {
        self.links.insert(id, (input, output));
        // A link can appear and disappear in a single loop iteration. Retain
        // the first conflict until the worker rejects this poll, even if the
        // original stereo links are the only ones left by then.
        if let Some((destination, expected)) = self.selected
            && input == destination
            && self.conflict.is_none()
        {
            self.conflict = match output.and_then(|node| self.sources.get(&node)) {
                Some(&serial) if serial == expected => None,
                Some(_) => Some(AudioFailure::MicrophoneRouteChanged),
                None => Some(AudioFailure::FixedMicrophone),
            };
        }
    }

    fn check_poll(
        &mut self,
        pin: &MicrophonePin,
        cookie: u32,
        input: u32,
        has_audio: bool,
    ) -> io::Result<bool> {
        // An observed conflict precedes the final graph snapshot. Pending
        // PCM must not change which recovery hint the user receives.
        if let Some(failure) = self.conflict.take() {
            return Err(io::Error::other(failure));
        }
        let verified = has_audio && self.verify(pin, cookie, input)?;
        // On a retry the pin can already be bound before the first packet.
        if self.selected.is_none() && input != pw::constants::ID_ANY {
            if let Some(bound) = pin.identity.get() {
                // The worker may still be waiting for data at this point.
                self.check_retired(input, bound.serial)?;
                if self
                    .current_source(input)?
                    .is_some_and(|serial| serial != bound.serial)
                {
                    return Err(io::Error::other(AudioFailure::MicrophoneRouteChanged));
                }
                self.selected = Some((input, bound.serial));
            }
            // This poll either verified its batch or discarded it. An
            // unbound, silent stream may start cleanly on the next poll.
            self.retired.clear();
        }
        Ok(verified)
    }

    fn target(&self, pin: &MicrophonePin, cookie: u32) -> io::Result<Option<u64>> {
        let Some(id) = pin.identity.get() else {
            return Ok(None);
        };
        if id.cookie != cookie {
            return Err(io::Error::other(AudioFailure::MicrophoneServerChanged));
        }
        if !self.sources.values().any(|serial| *serial == id.serial) {
            return Err(io::Error::other(AudioFailure::MicrophoneRemoved));
        }
        Ok(Some(id.serial))
    }

    fn check_retired(&self, input: u32, expected: u64) -> io::Result<()> {
        match self.retired.get(&input) {
            None => Ok(()),
            Some(Retired::Source(serial)) if *serial == expected => Ok(()),
            Some(Retired::Unknown) => Err(unavailable()),
            Some(_) => Err(io::Error::other(AudioFailure::MicrophoneRouteChanged)),
        }
    }

    fn current_source(&self, input: u32) -> io::Result<Option<u64>> {
        let mut current = None;
        for &(destination, output) in self.links.values() {
            if destination != input {
                continue;
            }
            let serial = *output
                .and_then(|id| self.sources.get(&id))
                .ok_or_else(unavailable)?;
            if current.replace(serial).is_some_and(|old| old != serial) {
                return Err(io::Error::other(AudioFailure::MicrophoneRouteChanged));
            }
        }
        Ok(current)
    }

    fn verify(&self, pin: &MicrophonePin, cookie: u32, input: u32) -> io::Result<bool> {
        // No link yet, or disconnected. Discard any pending microphone PCM
        // and let the normal per-input delivery deadline govern recovery.
        let Some(serial) = self.current_source(input)? else {
            return Ok(false);
        };
        // Never commit a shared pin based on only the final routing state
        // of a batch that may include samples from a different source.
        if self.selected.is_none() {
            self.check_retired(input, serial)?;
        }
        let actual = Identity { cookie, serial };
        let expected = pin.identity.get_or_init(|| actual);
        if expected.cookie != cookie {
            return Err(io::Error::other(AudioFailure::MicrophoneServerChanged));
        }
        if expected.serial != serial {
            return Err(io::Error::other(AudioFailure::MicrophoneRouteChanged));
        }
        Ok(true)
    }
}

pub(super) struct Watch {
    _listener: pw::registry::Listener,
    _registry: pw::registry::RegistryRc,
    graph: Rc<RefCell<Graph>>,
    pin: Arc<MicrophonePin>,
    cookie: u32,
    pub target: Option<u64>,
}

impl Watch {
    pub fn new(
        core: &CoreRc,
        main: &MainLoopRc,
        failed: &super::failure::CoreFailure,
        pin: Arc<MicrophonePin>,
    ) -> io::Result<Self> {
        let registry = core.get_registry_rc().map_err(io::Error::other)?;
        let graph = Rc::new(RefCell::new(Graph::default()));
        let added = graph.clone();
        let removed = graph.clone();
        let removal_pin = pin.clone();
        let listener = registry
            .add_listener_local()
            .global(move |object| {
                let Some(props) = object.props else { return };
                let mut graph = added.borrow_mut();
                match object.type_ {
                    ObjectType::Node
                        if matches!(
                            props.get("media.class"),
                            Some("Audio/Source" | "Audio/Source/Virtual")
                        ) =>
                    {
                        if let Some(serial) =
                            props.get("object.serial").and_then(|s| s.parse().ok())
                        {
                            graph.sources.insert(object.id, serial);
                        }
                    }
                    ObjectType::Link => {
                        let node = |key| props.get(key).and_then(|s| s.parse().ok());
                        if let Some(input) = node("link.input.node") {
                            graph.add_link(object.id, input, node("link.output.node"));
                        }
                    }
                    _ => {}
                }
            })
            .global_remove(move |id| {
                removed.borrow_mut().remove(id, &removal_pin);
            })
            .register();

        // Finish the initial registry snapshot before targeting any device.
        // After a daemon restart even a serial can refer to a different mic.
        let cookie = Rc::new(Cell::new(None));
        let info = cookie.clone();
        let done = Rc::new(Cell::new(false));
        let synced = done.clone();
        let seq = core.sync(0).map_err(io::Error::other)?;
        let _events = core
            .add_listener_local()
            .info(move |core| info.set(Some(core.cookie())))
            .done(move |id, n| {
                if id == pw::core::PW_ID_CORE && n == seq {
                    synced.set(true);
                }
            })
            .register();
        let start = Instant::now();
        while !done.get() {
            if start.elapsed() >= Duration::from_secs(2) {
                return Err(unavailable());
            }
            super::iterate(main, failed, super::POLL_TIMEOUT)?;
        }
        let cookie = cookie.get().ok_or_else(unavailable)?;
        let target = graph.borrow().target(&pin, cookie)?;
        // Our capture stream does not exist during the initial snapshot.
        graph.borrow_mut().retired.clear();
        Ok(Self {
            _listener: listener,
            _registry: registry,
            graph,
            pin,
            cookie,
            target,
        })
    }

    pub fn verify(&self, input: u32, has_audio: bool) -> io::Result<bool> {
        self.graph
            .borrow_mut()
            .check_poll(&self.pin, self.cookie, input, has_audio)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selection_requires_one_known_source_across_all_channels() {
        let mut graph = Graph::default();
        let pin = MicrophonePin::default();
        graph.links.insert(1, (10, Some(20)));
        assert!(!graph.verify(&pin, 1, 11).unwrap());
        assert!(graph.verify(&pin, 1, 10).is_err());
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.links.insert(2, (10, Some(21)));
        let split = graph.verify(&pin, 1, 10).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&split),
            Some(AudioFailure::MicrophoneRouteChanged)
        ));
        assert!(!pin.is_bound());
        graph.links.insert(2, (10, Some(20)));
        assert!(graph.verify(&pin, 1, 10).unwrap());
        assert!(pin.is_bound());
        graph.links.clear();
        assert!(!graph.verify(&pin, 1, 10).unwrap());
        graph.links.insert(3, (10, Some(21)));
        assert!(graph.verify(&pin, 1, 10).is_err());
        assert_eq!(graph.target(&pin, 1).unwrap(), Some(123));
    }

    #[test]
    fn transient_link_conflicts_survive_removal_until_the_next_poll() {
        let mut graph = Graph::default();
        let pin = MicrophonePin::default();
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.add_link(1, 10, Some(20));
        assert!(graph.check_poll(&pin, 1, 10, true).unwrap());
        graph.add_link(2, 10, Some(21));
        graph.links.remove(&2);
        graph.add_link(2, 10, Some(20));
        let error = graph.check_poll(&pin, 1, 10, false).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::MicrophoneRouteChanged)
        ));
        assert_eq!(graph.target(&pin, 1).unwrap(), Some(123));

        // A new stream can resume on the original source. Neither its peer
        // nor a second channel from that source invalidates the pin.
        let mut retry = Graph {
            sources: graph.sources,
            ..Graph::default()
        };
        retry
            .check_poll(&pin, 1, pw::constants::ID_ANY, false)
            .unwrap();
        retry.check_poll(&pin, 1, 12, false).unwrap();
        retry.add_link(3, 10, Some(21));
        retry.add_link(4, 12, Some(20));
        retry.add_link(5, 12, Some(20));
        retry.check_poll(&pin, 1, 12, false).unwrap();
        assert!(retry.verify(&pin, 1, 12).unwrap());
        retry.add_link(6, 12, None);
        retry.links.remove(&6);
        let error = retry.check_poll(&pin, 1, 12, false).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::FixedMicrophone)
        ));
    }

    #[test]
    fn pending_audio_cannot_replace_the_first_microphone_failure() {
        for has_audio in [false, true] {
            for route_first in [false, true] {
                let pin = MicrophonePin::require_continuous_presence();
                let mut graph = Graph::default();
                graph.sources.extend([(20, 123), (21, 124)]);
                graph.add_link(1, 10, Some(20));
                assert!(graph.check_poll(&pin, 1, 10, true).unwrap());
                if route_first {
                    // A competing link appeared before we lost sight of the original.
                    graph.add_link(2, 10, Some(21));
                    graph.remove(20, &pin);
                } else {
                    // A replacement link appeared after the original disappeared.
                    graph.remove(1, &pin);
                    graph.remove(20, &pin);
                    graph.add_link(2, 10, Some(21));
                }
                let error = graph.check_poll(&pin, 1, 10, has_audio).unwrap_err();
                assert!(
                    matches!(
                        (route_first, AudioFailure::from_error(&error)),
                        (true, Some(AudioFailure::MicrophoneRouteChanged))
                            | (false, Some(AudioFailure::FixedMicrophone))
                    ),
                    "route_first={route_first}, has_audio={has_audio}: {error}"
                );
                assert!(matches!(
                    AudioFailure::from_error(&graph.target(&pin, 1).unwrap_err()),
                    Some(AudioFailure::MicrophoneRemoved)
                ));
            }
        }
    }

    #[test]
    fn presence_loss_survives_unlink_and_id_reuse_without_another_packet() {
        let mut graph = Graph::default();
        let pin = MicrophonePin::require_continuous_presence();
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.add_link(1, 10, Some(20));
        assert!(graph.check_poll(&pin, 1, 10, true).unwrap());
        graph.remove(1, &pin);
        graph.remove(21, &pin);
        graph.check_poll(&pin, 1, 10, false).unwrap();
        assert!(!graph.verify(&pin, 1, 10).unwrap());

        graph.remove(20, &pin);
        graph.sources.insert(20, 125);
        let error = graph.check_poll(&pin, 1, 10, false).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::FixedMicrophone)
        ));
        assert!(graph.target(&pin, 1).is_err());
    }

    #[test]
    fn ordinary_pin_keeps_the_delivery_deadline_and_rejects_a_stale_retry() {
        let mut graph = Graph::default();
        let pin = MicrophonePin::default();
        graph.sources.insert(20, 123);
        graph.add_link(1, 10, Some(20));
        assert!(graph.check_poll(&pin, 1, 10, true).unwrap());
        graph.remove(1, &pin);
        graph.remove(20, &pin);
        graph.check_poll(&pin, 1, 10, false).unwrap();
        let error = graph.target(&pin, 1).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::MicrophoneRemoved)
        ));
    }

    #[test]
    fn serial_reuse_after_restart_and_global_id_recycling_fail_closed() {
        let mut graph = Graph::default();
        let pin = MicrophonePin::default();
        assert_eq!(graph.target(&pin, 1).unwrap(), None);
        graph.sources.insert(20, u64::MAX);
        graph.links.insert(1, (10, Some(20)));
        assert!(graph.verify(&pin, 1, 10).unwrap());
        for error in [
            graph.target(&pin, 2).unwrap_err(),
            graph.verify(&pin, 2, 10).unwrap_err(),
        ] {
            assert!(matches!(
                AudioFailure::from_error(&error),
                Some(AudioFailure::MicrophoneServerChanged)
            ));
        }
        graph.sources.remove(&20);
        let removed = graph.target(&pin, 1).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&removed),
            Some(AudioFailure::MicrophoneRemoved)
        ));
        graph.sources.insert(20, 125);
        assert!(graph.target(&pin, 1).is_err());
        let routed = graph.verify(&pin, 1, 10).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&routed),
            Some(AudioFailure::MicrophoneRouteChanged)
        ));
        assert!(!routed.to_string().contains("125"));
    }

    #[test]
    fn first_batch_must_not_bind_after_a_transient_competing_link() {
        let pin = MicrophonePin::require_continuous_presence();
        let mut graph = Graph::default();
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.add_link(1, 10, Some(20));
        graph.add_link(2, 10, Some(21));
        graph.remove(2, &pin);
        let error = graph.verify(&pin, 1, 10).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::MicrophoneRouteChanged)
        ));
        assert!(!pin.is_bound());
    }

    #[test]
    fn first_batch_requires_a_verifiable_removed_source() {
        let pin = MicrophonePin::default();
        let mut graph = Graph::default();
        graph.sources.insert(20, 123);
        graph.add_link(1, 10, None);
        graph.remove(1, &pin);
        graph.add_link(1, 10, Some(20));
        let error = graph.verify(&pin, 1, 10).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::FixedMicrophone)
        ));
        assert!(!pin.is_bound());
    }

    #[test]
    fn retry_checks_route_history_before_first_audio() {
        let pin = MicrophonePin::default();
        let mut first = Graph::default();
        first.sources.insert(20, 123);
        first.add_link(1, 10, Some(20));
        assert!(first.verify(&pin, 1, 10).unwrap());
        for removed in [true, false] {
            let mut retry = Graph::default();
            retry.sources.extend([(25, 123), (26, 124)]);
            retry.add_link(2, 12, Some(26));
            retry
                .check_poll(&pin, 1, pw::constants::ID_ANY, false)
                .unwrap();
            if removed {
                retry.remove(2, &pin);
            }
            let error = retry.check_poll(&pin, 1, 12, false).unwrap_err();
            assert!(matches!(
                AudioFailure::from_error(&error),
                Some(AudioFailure::MicrophoneRouteChanged)
            ));
            assert_eq!(retry.target(&pin, 1).unwrap(), Some(123));
        }
    }

    #[test]
    fn startup_allows_same_source_relink_and_ignores_other_destinations() {
        let pin = MicrophonePin::default();
        let mut graph = Graph::default();
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.add_link(1, 11, Some(21));
        graph.remove(1, &pin);
        graph.add_link(2, 10, Some(20));
        graph.remove(2, &pin);
        graph.add_link(2, 10, Some(20));
        assert!(graph.check_poll(&pin, 1, 10, true).unwrap());
        assert_eq!(graph.target(&pin, 1).unwrap(), Some(123));
    }

    #[test]
    fn silent_unbound_poll_forgets_unlinked_sources_without_binding() {
        let pin = MicrophonePin::default();
        let mut graph = Graph::default();
        graph.sources.extend([(20, 123), (21, 124)]);
        graph.add_link(1, 10, Some(20));
        graph.remove(1, &pin);
        assert!(!graph.check_poll(&pin, 1, 10, true).unwrap());
        assert!(graph.retired.is_empty());
        assert!(!pin.is_bound());
        graph.add_link(2, 10, Some(21));
        assert!(graph.verify(&pin, 1, 10).unwrap());
        assert_eq!(graph.target(&pin, 1).unwrap(), Some(124));
    }

    #[test]
    fn multiple_retired_links_cannot_hide_a_conflict_by_reusing_ids() {
        for competitor in [Some(21), None] {
            let pin = MicrophonePin::default();
            let mut graph = Graph::default();
            graph.sources.extend([(20, 123), (21, 124)]);
            for output in [Some(20), competitor, Some(20)] {
                graph.add_link(1, 10, output);
                graph.remove(1, &pin);
            }
            assert_eq!(graph.retired.len(), 1);
            graph.add_link(1, 10, Some(20));
            let error = graph.verify(&pin, 1, 10).unwrap_err();
            assert!(matches!(
                (competitor, AudioFailure::from_error(&error)),
                (Some(_), Some(AudioFailure::MicrophoneRouteChanged))
                    | (None, Some(AudioFailure::FixedMicrophone))
            ));
            assert!(!pin.is_bound());
        }
    }

    #[test]
    fn source_id_reuse_cannot_relabel_a_pending_link() {
        for removed in [true, false] {
            let pin = MicrophonePin::default();
            let mut graph = Graph::default();
            graph.sources.insert(20, 123);
            graph.add_link(1, 10, Some(20));
            graph.remove(20, &pin);
            graph.sources.insert(20, 124);
            if removed {
                graph.remove(1, &pin);
                graph.add_link(2, 10, Some(20));
            }
            let error = graph.verify(&pin, 1, 10).unwrap_err();
            assert!(matches!(
                AudioFailure::from_error(&error),
                Some(AudioFailure::FixedMicrophone)
            ));
            assert!(!pin.is_bound());
        }
    }
}
