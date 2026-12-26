//! One opt-in recording shortcut on a dedicated portal connection.
//! Dropping the listener cancels even a pending desktop dialog.
use ashpd::{
    Error, PortalError,
    desktop::{
        ResponseError, Session,
        global_shortcuts::{
            Activated, Deactivated, GlobalShortcuts, NewShortcut, Shortcut, ShortcutsChanged,
        },
    },
    wire::{self, OwnedObjectPath},
    zbus,
};
use futures_channel::oneshot;
use futures_lite::{StreamExt, future};
use std::{io, thread};

const ID: &str = "toggle-recording";

pub use crate::shortcuts::Event;

/// The worker owns all D-Bus objects. No bus access occurs before listen().
pub struct Listener {
    _cancel: oneshot::Sender<()>,
}

impl Listener {
    pub fn listen(mut publish: impl FnMut(Event) + Send + 'static) -> io::Result<Self> {
        let (cancel, stop) = oneshot::channel();
        thread::Builder::new()
            .name("recording-shortcut".into())
            .spawn(move || {
                let result = future::block_on(run(stop, &mut publish));
                match result {
                    Ok(None) => {}
                    Ok(Some(event)) => publish(event),
                    Err(
                        Error::Response(ResponseError::Cancelled)
                        | Error::Portal(PortalError::Cancelled(_)),
                    ) => publish(Event::Cancelled),
                    Err(_) => publish(Event::Unavailable),
                }
            })?;
        Ok(Self { _cancel: cancel })
    }
}

type Outcome = Result<Option<Event>, Error>;

async fn run(mut stop: oneshot::Receiver<()>, publish: &mut impl FnMut(Event)) -> Outcome {
    let open = async {
        // Do not close or reuse the ScreenCast portal connection.
        let portal = GlobalShortcuts::with_connection(zbus::Connection::session().await?).await?;
        let session = portal.create_session(Default::default()).await?;
        Ok::<_, Error>(Some((portal, session)))
    };
    let Some((portal, session)) = future::or(
        async {
            let _ = (&mut stop).await;
            Ok(None)
        },
        open,
    )
    .await?
    else {
        return Ok(None);
    };
    let monitor = async {
        let mut closed = std::pin::pin!(session.receive_closed().await?);
        let mut owner = portal.receive_owner_changed().await?;
        future::or(
            async {
                future::or(
                    async {
                        closed.next().await;
                    },
                    async {
                        owner.next().await;
                    },
                )
                .await;
                Ok(Some(Event::Closed))
            },
            bind_and_watch(&portal, &session, publish),
        )
        .await
    };
    let outcome = future::or(
        async {
            let _ = stop.await;
            Ok(None)
        },
        monitor,
    )
    .await;
    if !matches!(outcome, Ok(Some(Event::Closed))) {
        let _ = session.close().await;
    }
    outcome
}

fn label(shortcuts: &[Shortcut]) -> Option<String> {
    let mut matching = shortcuts.iter().filter(|s| s.id() == ID);
    let trigger = matching.next()?.trigger_description().trim();
    if trigger.is_empty() || matching.next().is_some() {
        return None;
    }
    Some(trigger.to_owned())
}

async fn bind_and_watch(
    portal: &GlobalShortcuts,
    session: &Session<GlobalShortcuts>,
    publish: &mut impl FnMut(Event),
) -> Outcome {
    // ashpd serializes a session as its object path but has no public path accessor.
    let data = wire::to_bytes(wire::serialized::Context::new(wire::LE, 0), session)
        .map_err(io::Error::other)?;
    let (path, _) = data
        .deserialize::<OwnedObjectPath>()
        .map_err(io::Error::other)?;
    // Keep press, release and reconfiguration ordered on the same stream.
    let mut signals = portal.receive_all_signals().await?;
    let existing = portal
        .list_shortcuts(session, Default::default())
        .await?
        .response()?;
    let mut trigger = if let Some(trigger) = label(existing.shortcuts()) {
        trigger
    } else {
        let key = NewShortcut::new(ID, "Start or stop RustStudio recording")
            .preferred_trigger("CTRL+SHIFT+F9");
        let bound = portal
            .bind_shortcuts(session, &[key], None, Default::default())
            .await?
            .response()?;
        let Some(trigger) = label(bound.shortcuts()) else {
            return Ok(Some(Event::Unassigned));
        };
        trigger
    };
    publish(Event::Bound(trigger.clone()));
    let mut pressed = false;
    while let Some(message) = signals.next().await {
        let body = message.body();
        match message.header().member().map(|m| m.as_str()) {
            Some("Activated") => {
                let key: Activated = body.deserialize()?;
                if key.session_handle() == path.as_ref() && key.shortcut_id() == ID && !pressed {
                    pressed = true;
                    publish(Event::Pressed);
                }
            }
            Some("Deactivated") => {
                let key: Deactivated = body.deserialize()?;
                if key.session_handle() == path.as_ref() && key.shortcut_id() == ID {
                    pressed = false;
                }
            }
            Some("ShortcutsChanged") => {
                let changed: ShortcutsChanged = body.deserialize()?;
                if changed.session_handle() != path.as_ref() {
                    continue;
                }
                let Some(next) = label(changed.shortcuts()) else {
                    return Ok(Some(Event::Unassigned));
                };
                if next != trigger {
                    pressed = false;
                    trigger = next;
                    publish(Event::Bound(trigger.clone()));
                }
            }
            _ => {}
        }
    }
    Ok(Some(Event::Closed))
}
