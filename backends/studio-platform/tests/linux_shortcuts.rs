#![cfg(all(target_os = "linux", feature = "linux-shortcuts"))]

#[path = "fixtures/bus.rs"]
mod bus;
#[path = "fixtures/requests.rs"]
mod requests;
#[path = "fixtures/shortcuts.rs"]
mod shortcuts;
use ashpd::zbus::{self, ObjectPath};
use futures_lite::future::block_on;
use requests::{Options, ROOT};
use shortcuts::{Desktop, ID, INTERFACE, keys};
use std::{sync::mpsc, time::Duration};
use studio_platform::linux::shortcuts::{Event, Listener};

const SERVICE: &str = "org.freedesktop.portal.Desktop";
const TIMEOUT: Duration = Duration::from_secs(4);

struct Session(mpsc::Sender<String>);
#[zbus::interface(name = "org.freedesktop.portal.Session", crate = "ashpd::zbus")]
impl Session {
    fn close(&self) {
        self.0.send("closed".into()).unwrap();
    }
}

#[test]
fn private_shortcut_bus() {
    if let Ok(case) = std::env::var("STUDIO_TEST_SHORTCUT") {
        return exercise(&case);
    }
    for case in [
        "bind",
        "restore",
        "pending",
        "missing",
        "cancel",
        "closed",
        "lost",
        "unavailable",
    ] {
        bus::run("private_shortcut_bus", "STUDIO_TEST_SHORTCUT", case, "15s");
    }
}

fn exercise(case: &str) {
    let (tx, rx) = mpsc::channel();
    let event = || rx.recv_timeout(TIMEOUT).unwrap();
    let (calls, log) = mpsc::channel();
    let call = || log.recv_timeout(TIMEOUT).unwrap();
    let bus = block_on(
        zbus::connection::Builder::session()
            .name(SERVICE)
            .serve_at(
                ROOT,
                Desktop {
                    case: case.into(),
                    calls: calls.clone(),
                },
            )
            .serve_at_fallback("/org/freedesktop/portal/desktop/session", Session(calls))
            .build(),
    )
    .unwrap();
    if case == "unavailable" {
        block_on(bus.release_name(SERVICE)).unwrap();
    }
    let listener = Listener::listen(move |e| tx.send(e).unwrap()).unwrap();
    if case == "unavailable" {
        assert_eq!(event(), Event::Unavailable);
        return;
    }
    let path = call();
    let session = ObjectPath::try_from(path.as_str()).unwrap();
    if case != "restore" {
        assert_eq!(call(), "bind");
    }
    match case {
        "pending" => {}
        "cancel" => assert_eq!(event(), Event::Cancelled),
        "missing" => assert_eq!(event(), Event::Unassigned),
        "restore" => assert_eq!(event(), Event::Bound("Super+F7".into())),
        _ => {
            assert_eq!(event(), Event::Bound("Ctrl+Alt+R".into()));
            if case == "lost" || case == "closed" {
                if case == "lost" {
                    block_on(bus.release_name(SERVICE)).unwrap();
                } else {
                    block_on(bus.emit_signal(
                        None::<&str>,
                        path.as_str(),
                        "org.freedesktop.portal.Session",
                        "Closed",
                        &Options::new(),
                    ))
                    .unwrap();
                }
                assert_eq!(event(), Event::Closed);
                return;
            }
            let key = |member: &str, path: &str, id: &str| shortcuts::key(&bus, member, path, id);
            let change = |trigger: Option<&str>| {
                block_on(bus.emit_signal(
                    None::<&str>,
                    ROOT,
                    INTERFACE,
                    "ShortcutsChanged",
                    &(&session, keys(trigger)),
                ))
                .unwrap()
            };
            key("Activated", "/other", ID);
            key("Activated", &path, "other");
            change(Some("Alt+F8"));
            assert_eq!(event(), Event::Bound("Alt+F8".into()));
            key("Activated", &path, ID);
            key("Deactivated", "/other", ID);
            change(Some("Alt+F8"));
            key("Activated", &path, ID);
            key("Deactivated", &path, ID);
            key("Activated", &path, ID);
            change(None);
            assert_eq!(event(), Event::Pressed);
            assert_eq!(event(), Event::Pressed);
            assert_eq!(event(), Event::Unassigned);
        }
    }
    drop(listener);
    assert_eq!(call(), "closed");
    assert_eq!(
        rx.recv_timeout(TIMEOUT),
        Err(mpsc::RecvTimeoutError::Disconnected)
    );
}
