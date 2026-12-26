//! XDG FileChooser returns URIs. Never reinterpret a remote URI as a local path.
use ashpd::{
    Error, PortalError,
    desktop::{
        ResponseError,
        file_chooser::{FileChooserProxy, SelectedFiles},
    },
    zbus,
};
use futures_lite::{StreamExt, future};
use std::{
    io,
    path::{Path, PathBuf},
};

pub(crate) fn choose(initial: Option<&Path>) -> io::Result<Option<PathBuf>> {
    let files = match future::block_on(request(initial)) {
        Ok(files) => files,
        Err(
            Error::Response(ResponseError::Cancelled) | Error::Portal(PortalError::Cancelled(_)),
        ) => return Ok(None),
        Err(error) => return Err(io::Error::other(error)),
    };
    let [uri] = files.uris() else {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Select a single folder.",
        ));
    };
    local_path(uri.as_str()).map(Some)
}

async fn request(initial: Option<&Path>) -> Result<SelectedFiles, Error> {
    let bus = zbus::Connection::session().await?;
    let chooser = FileChooserProxy::with_connection(bus.clone()).await?;
    // Older portals ignore the directory flag and could offer ordinary files.
    if chooser.version() < 3 {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "The desktop cannot select folders.",
        )
        .into());
    }
    let mut owners = chooser.receive_owner_changed().await?;
    let mut dialog = SelectedFiles::open_file()
        .connection(Some(bus))
        .title("Choose a recording folder")
        .multiple(false)
        .directory(true);
    if chooser.version() >= 4 {
        dialog = dialog.current_folder::<&Path>(initial)?;
    }
    future::or(async { dialog.send().await?.response() }, async {
        owners.next().await;
        Err(io::Error::new(
            io::ErrorKind::ConnectionAborted,
            "Folder picker disconnected.",
        )
        .into())
    })
    .await
}

pub(crate) fn reveal(path: &Path) -> io::Result<()> {
    use ashpd::desktop::open_uri::OpenURIProxy;
    use rustix::fs::{Mode, OFlags, open, openat};

    // Pass a descriptor for this particular file. OpenDirectory asks the
    // portal to reveal its parent, never to launch the associated player.
    let dir = open(
        path.parent().unwrap(),
        OFlags::PATH | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?;
    let fd = openat(
        &dir,
        path.file_name().unwrap(),
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )?;
    let file = std::fs::File::from(fd);
    if !file.metadata()?.is_file() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    future::block_on(async {
        let bus = zbus::Connection::session().await?;
        let portal = OpenURIProxy::with_connection(bus).await?;
        if portal.version() < 3 {
            return Err(io::Error::from(io::ErrorKind::Unsupported).into());
        }
        let mut owners = portal.receive_owner_changed().await?;
        future::or(
            async {
                portal
                    .open_directory(None, &file, Default::default())
                    .await?
                    .response()
            },
            async {
                owners.next().await;
                Err(Error::from(io::Error::from(
                    io::ErrorKind::ConnectionAborted,
                )))
            },
        )
        .await
    })
    .map_err(io::Error::other)
}

fn local_path(uri: &str) -> io::Result<PathBuf> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "Select a local folder.");
    if uri.contains(['?', '#', '\0']) {
        return Err(invalid());
    }
    let (path, host) = glib::filename_from_uri(uri).map_err(|_| invalid())?;
    if host.is_some_and(|name| !name.eq_ignore_ascii_case("localhost")) {
        return Err(invalid());
    }
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decode_local_paths_once_without_changing_plus_signs() {
        assert_eq!(
            local_path("file:///tmp/%E9%8C%84%E5%BD%B1%20+%23%3F%2520").unwrap(),
            Path::new("/tmp/錄影 +#?%20")
        );
        assert_eq!(
            local_path("file://localhost/tmp").unwrap(),
            Path::new("/tmp")
        );
        for uri in [
            "file://other-host/tmp",
            "smb://host/folder",
            "file:relative",
            "file:///tmp?query",
            "file:///tmp#fragment",
            "file:///tmp%00name",
            "file:///tmp%2Fname",
            "file:///tmp%GG",
        ] {
            assert!(local_path(uri).is_err(), "{uri}");
        }
    }
}
