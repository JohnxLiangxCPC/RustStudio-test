use crate::requests::{Options, ROOT, path, respond};
use ashpd::zbus::{self, Connection, ObjectPath, OwnedObjectPath, Variant, message::Header};
use futures_lite::future::block_on;
use std::{collections::HashMap, sync::mpsc};
pub const ID: &str = "toggle-recording";
pub const INTERFACE: &str = "org.freedesktop.portal.GlobalShortcuts";
pub struct Desktop {
    pub case: String,
    pub calls: mpsc::Sender<String>,
}

pub fn keys(trigger: Option<&str>) -> Vec<(&str, HashMap<&str, Variant<'_>>)> {
    trigger
        .into_iter()
        .map(|label| {
            (
                ID,
                HashMap::from([
                    ("description", Variant::new("Record")),
                    ("trigger_description", Variant::new(label)),
                ]),
            )
        })
        .collect()
}

#[zbus::interface(name = "org.freedesktop.portal.GlobalShortcuts", crate = "ashpd::zbus")]
impl Desktop {
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        1
    }

    async fn create_session(
        &self,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        let session = path(&header, "session", &options["session_handle_token"]);
        self.calls.send(session.clone()).unwrap();
        respond(
            bus,
            &header,
            &options,
            0,
            HashMap::from([("session_handle", Variant::new(session.as_str()))]),
        )
        .await
    }

    async fn list_shortcuts(
        &self,
        _session: ObjectPath<'_>,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        let list = keys((self.case == "restore").then_some("Super+F7"));
        respond(
            bus,
            &header,
            &options,
            0,
            HashMap::from([("shortcuts", Variant::new(list))]),
        )
        .await
    }

    async fn bind_shortcuts(
        &self,
        _session: ObjectPath<'_>,
        requested: Vec<(String, Options)>,
        _parent: &str,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        assert_eq!(requested.len(), 1);
        assert_eq!(requested[0].0, ID);
        assert_eq!(
            requested[0].1["preferred_trigger"]
                .downcast_ref::<&str>()
                .unwrap(),
            "CTRL+SHIFT+F9"
        );
        self.calls.send("bind".into()).unwrap();
        if self.case == "pending" {
            return path(&header, "request", &options["handle_token"])
                .try_into()
                .unwrap();
        }
        let list = keys((self.case != "missing").then_some("Ctrl+Alt+R"));
        respond(
            bus,
            &header,
            &options,
            u32::from(self.case == "cancel"),
            HashMap::from([("shortcuts", Variant::new(list))]),
        )
        .await
    }
}

pub fn key(bus: &Connection, member: &str, path: &str, id: &str) {
    block_on(bus.emit_signal(
        None::<&str>,
        ROOT,
        INTERFACE,
        member,
        &(
            ObjectPath::try_from(path).unwrap(),
            id,
            123u64,
            Options::new(),
        ),
    ))
    .unwrap()
}
