//! A modeless directory panel. Only owned path bytes return to the worker.
use block2::RcBlock;
use objc2::MainThreadMarker;
use objc2_app_kit::{NSModalResponseCancel, NSModalResponseOK, NSOpenPanel};
use objc2_foundation::NSURL;
use std::{
    io,
    path::{Path, PathBuf},
    sync::mpsc::sync_channel,
};

fn local_path(url: Option<&NSURL>) -> io::Result<PathBuf> {
    url.filter(|url| url.isFileURL())
        .and_then(NSURL::to_file_path)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Expected a local folder URL."))
}

pub(crate) fn reveal(path: &Path) -> io::Result<()> {
    use objc2_app_kit::NSWorkspace;
    use objc2_foundation::NSString;
    let text = path.to_str().ok_or(io::ErrorKind::InvalidInput)?;
    let shown = dispatch2::run_on_main(|_| {
        NSWorkspace::sharedWorkspace().selectFile_inFileViewerRootedAtPath(
            Some(&NSString::from_str(text)),
            &NSString::from_str(""),
        )
    });
    shown
        .then_some(())
        .ok_or_else(|| io::Error::other("Finder could not show the file."))
}

pub(crate) fn choose(initial: Option<&Path>) -> io::Result<Option<PathBuf>> {
    if MainThreadMarker::new().is_some() {
        return Err(io::Error::other("Run the folder chooser from a worker."));
    }
    let (tx, rx) = sync_channel(1);
    dispatch2::run_on_main(move |main| {
        let panel = NSOpenPanel::openPanel(main);
        panel.setCanChooseDirectories(true);
        panel.setCanChooseFiles(false);
        panel.setAllowsMultipleSelection(false);
        panel.setCanCreateDirectories(false);
        if let Some(folder) = initial.and_then(NSURL::from_directory_path) {
            panel.setDirectoryURL(Some(&folder));
        }
        let selection = panel.clone();
        let done = RcBlock::new(move |response| {
            let result = if response == NSModalResponseCancel {
                Ok(None)
            } else if response == NSModalResponseOK {
                local_path(selection.URL().as_deref()).map(Some)
            } else {
                Err(io::Error::other("The folder chooser could not open."))
            };
            let _ = tx.try_send(result);
        });
        panel.beginWithCompletionHandler(&done);
    });
    rx.recv()
        .map_err(|_| io::Error::other("The folder chooser stopped."))?
}

#[test]
fn file_url_round_trips_spaces_percent_and_unicode_without_a_panel() {
    let path = Path::new("/tmp/RustStudio 100%/測試 #01");
    let file = NSURL::from_directory_path(path).unwrap();
    assert_eq!(local_path(Some(&file)).unwrap(), path);
    assert_eq!(
        local_path(None).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
}
