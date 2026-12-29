pub use ashpd::desktop::screencast::CursorMode;
use ashpd::zbus::{self, Connection, ObjectPath, OwnedObjectPath, Variant, message::Header};
use std::{
    collections::HashMap,
    os::{fd::OwnedFd, unix::net::UnixStream},
    sync::{Arc, Mutex},
};

use crate::requests::{Options, ROOT, path, respond};
pub type Log = Arc<Mutex<Vec<&'static str>>>;
struct Desktop {
    cursors: CursorMode,
    log: Log,
    node: u32,
    remote: Option<std::path::PathBuf>,
    cancel_on: Option<usize>,
    before_cancel: fn(),
}
struct Session(Log);

#[zbus::interface(name = "org.freedesktop.portal.ScreenCast", crate = "ashpd::zbus")]
impl Desktop {
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        4
    }

    #[zbus(property)]
    fn available_source_types(&self) -> u32 {
        3
    }

    #[zbus(property)]
    fn available_cursor_modes(&self) -> u32 {
        self.cursors.bits()
    }

    async fn create_session(
        &self,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        self.log.lock().unwrap().push("create");
        let session = path(&header, "session", &options["session_handle_token"]);
        respond(
            bus,
            &header,
            &options,
            0,
            HashMap::from([("session_handle", Variant::new(session.as_str()))]),
        )
        .await
    }

    async fn select_sources(
        &self,
        _session: ObjectPath<'_>,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        self.log.lock().unwrap().push("select");
        let requested = options["cursor_mode"].downcast_ref::<u32>().unwrap();
        assert!(requested == CursorMode::HIDDEN.bits() || requested == CursorMode::EMBEDDED.bits());
        assert_ne!(self.cursors.bits() & requested, 0);
        assert!(!options["multiple"].downcast_ref::<bool>().unwrap());
        assert_eq!(options["persist_mode"].downcast_ref::<u32>().unwrap(), 0);
        assert!(!options.contains_key("restore_token"));
        respond(bus, &header, &options, 0, HashMap::new()).await
    }

    async fn start(
        &self,
        _session: ObjectPath<'_>,
        _parent: &str,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        let attempt = {
            let mut log = self.log.lock().unwrap();
            log.push("start");
            log.iter().filter(|call| **call == "start").count()
        };
        if self.cancel_on == Some(attempt) {
            (self.before_cancel)();
            return respond(bus, &header, &options, 1, HashMap::new()).await;
        }
        let props = HashMap::from([
            ("size", Variant::new((1234i32, 567i32))),
            ("source_type", Variant::new(2u32)),
        ]);
        let streams = vec![(self.node, props)];
        respond(
            bus,
            &header,
            &options,
            0,
            HashMap::from([("streams", Variant::new(streams))]),
        )
        .await
    }

    #[zbus(name = "OpenPipeWireRemote")]
    fn open_remote(&self, _session: ObjectPath<'_>, _options: Options) -> zbus::OwnedFd {
        self.log.lock().unwrap().push("remote");
        let fd = match &self.remote {
            // Each portal selection needs its own PipeWire protocol connection.
            Some(socket) => UnixStream::connect(socket).unwrap(),
            None => UnixStream::pair().unwrap().0,
        };
        OwnedFd::from(fd).into()
    }
}

#[zbus::interface(name = "org.freedesktop.portal.Session", crate = "ashpd::zbus")]
impl Session {
    fn close(&self) {
        self.0.lock().unwrap().push("close");
    }
}

pub fn serve(
    log: Log,
    node: u32,
    remote: Option<std::path::PathBuf>,
    cancel_on: Option<usize>,
    cursors: CursorMode,
) -> Connection {
    serve_with_cancel_hook(log, node, remote, cancel_on, cursors, || {})
}

pub fn serve_with_cancel_hook(
    log: Log,
    node: u32,
    remote: Option<std::path::PathBuf>,
    cancel_on: Option<usize>,
    cursors: CursorMode,
    before_cancel: fn(),
) -> Connection {
    futures_lite::future::block_on(
        zbus::connection::Builder::session()
            .name("org.freedesktop.portal.Desktop")
            .serve_at(
                ROOT,
                Desktop {
                    cursors,
                    log: log.clone(),
                    node,
                    remote,
                    cancel_on,
                    before_cancel,
                },
            )
            .serve_at_fallback(
                "/org/freedesktop/portal/desktop/session",
                Session(log.clone()),
            )
            .build(),
    )
    .unwrap()
}
