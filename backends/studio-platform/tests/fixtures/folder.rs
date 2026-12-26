use crate::requests::{self, Options, respond};
use ashpd::zbus::{self, Connection, OwnedObjectPath, Variant, message::Header};
use std::{collections::HashMap, sync::mpsc};
pub const SERVICE: &str = "org.freedesktop.portal.Desktop";
pub struct Chooser {
    pub case: String,
    pub uri: String,
    pub opened: mpsc::Sender<Option<Vec<u8>>>,
}

#[zbus::interface(name = "org.freedesktop.portal.FileChooser", crate = "ashpd::zbus")]
impl Chooser {
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        match self.case.as_str() {
            "old" => 2,
            "v3" => 3,
            _ => 4,
        }
    }
    async fn open_file(
        &self,
        _parent: &str,
        _title: &str,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        assert!(options["directory"].downcast_ref::<bool>().unwrap());
        assert!(!options["multiple"].downcast_ref::<bool>().unwrap());
        let folder = options
            .get("current_folder")
            .map(|bytes| Vec::<u8>::try_from(bytes.clone()).unwrap());
        self.opened.send(folder).unwrap();
        if self.case == "lost" {
            bus.release_name(SERVICE).await.unwrap();
            return requests::path(&header, "request", &options["handle_token"])
                .try_into()
                .unwrap();
        }
        let uris = match self.case.as_str() {
            "empty" => vec![],
            "multiple" => vec![self.uri.as_str(), self.uri.as_str()],
            "remote" => vec!["file://unknown/tmp"],
            _ => vec![self.uri.as_str()],
        };
        let code = match self.case.as_str() {
            "cancel" => 1,
            "denied" => 2,
            _ => 0,
        };
        respond(
            bus,
            &header,
            &options,
            code,
            HashMap::from([("uris", Variant::new(uris))]),
        )
        .await
    }
}
