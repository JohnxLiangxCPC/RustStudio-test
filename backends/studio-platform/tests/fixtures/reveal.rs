use crate::requests::{self, Options, respond};
use ashpd::zbus::{self, Connection, OwnedObjectPath, message::Header};
use std::{collections::HashMap, os::fd::AsRawFd, path::PathBuf, sync::mpsc};

pub struct Viewer {
    pub case: String,
    pub shown: mpsc::Sender<PathBuf>,
}

#[zbus::interface(name = "org.freedesktop.portal.OpenURI", crate = "ashpd::zbus")]
impl Viewer {
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        if self.case == "old" { 2 } else { 3 }
    }

    async fn open_directory(
        &self,
        _parent: &str,
        file: zbus::OwnedFd,
        options: Options,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] bus: &Connection,
    ) -> OwnedObjectPath {
        let path = std::fs::read_link(format!("/proc/self/fd/{}", file.as_raw_fd())).unwrap();
        self.shown.send(path).unwrap();
        if self.case == "lost" {
            bus.release_name(crate::folder::SERVICE).await.unwrap();
            return requests::path(&header, "request", &options["handle_token"])
                .try_into()
                .unwrap();
        }
        let code = match self.case.as_str() {
            "cancel" => 1,
            "denied" => 2,
            _ => 0,
        };
        respond(bus, &header, &options, code, HashMap::new()).await
    }
}
