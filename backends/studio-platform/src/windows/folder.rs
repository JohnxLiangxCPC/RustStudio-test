//! Windows Common Item Dialog. All COM objects stay on the picker worker.
use super::apartment::Apartment;
use std::{
    ffi::OsString,
    io,
    os::windows::ffi::OsStringExt,
    path::{Path, PathBuf},
};
use windows::{
    Win32::{
        Foundation::ERROR_CANCELLED,
        System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance, CoTaskMemFree},
        UI::Shell::{
            FILEOPENDIALOGOPTIONS, FOS_ALLOWMULTISELECT, FOS_DONTADDTORECENT, FOS_FORCEFILESYSTEM,
            FOS_NOCHANGEDIR, FOS_PATHMUSTEXIST, FOS_PICKFOLDERS, FileOpenDialog, IFileOpenDialog,
            IShellItem, SHCreateItemFromParsingName, SIGDN_FILESYSPATH,
        },
    },
    core::{self, HSTRING, w},
};

pub(crate) fn reveal(path: &Path) -> io::Result<()> {
    use windows::Win32::UI::Shell::{ILCreateFromPathW, ILFree, SHOpenFolderAndSelectItems};
    let _apartment = Apartment::enter_dialog()?;
    let name = HSTRING::from(path.as_os_str());
    // SAFETY: The shell receives the absolute path as a single UTF-16
    // string. With no child list the PIDL identifies the item to select.
    // Keep it alive through the call and release it on this same STA.
    unsafe {
        let item = ILCreateFromPathW(&name);
        if item.is_null() {
            return Err(io::ErrorKind::NotFound.into());
        }
        let result = SHOpenFolderAndSelectItems(item, None, 0);
        ILFree(Some(item));
        result.map_err(io::Error::other)
    }
}

pub(crate) fn choose(initial: Option<&Path>) -> io::Result<Option<PathBuf>> {
    let _apartment = Apartment::enter_dialog()?;
    show(initial).map_err(io::Error::other)
}

fn options(defaults: FILEOPENDIALOGOPTIONS) -> FILEOPENDIALOGOPTIONS {
    (defaults & !FOS_ALLOWMULTISELECT)
        | FOS_PICKFOLDERS
        | FOS_FORCEFILESYSTEM
        | FOS_PATHMUSTEXIST
        | FOS_NOCHANGEDIR
        | FOS_DONTADDTORECENT
}

fn show(initial: Option<&Path>) -> core::Result<Option<PathBuf>> {
    // SAFETY: choose() holds an STA guard until all local interfaces have
    // been released. No HWND or COM object crosses thread boundaries.
    unsafe {
        let dialog: IFileOpenDialog =
            CoCreateInstance(&FileOpenDialog, None, CLSCTX_INPROC_SERVER)?;
        dialog.SetOptions(options(dialog.GetOptions()?))?;
        dialog.SetTitle(w!("Choose a recording folder"))?;
        if let Some(path) = initial {
            let name = HSTRING::from(path.as_os_str());
            // An inaccessible initial folder should not prevent choosing another.
            if let Ok(item) = SHCreateItemFromParsingName::<_, _, IShellItem>(&name, None) {
                let _ = dialog.SetFolder(&item);
            }
        }
        if let Err(error) = dialog.Show(None) {
            if error.code() == ERROR_CANCELLED.to_hresult() {
                return Ok(None);
            }
            return Err(error);
        }
        let item = dialog.GetResult()?;
        let name = item.GetDisplayName(SIGDN_FILESYSPATH)?;
        // GetDisplayName returns a newly allocated, NUL-terminated UTF-16
        // string. Copy the exact code units before freeing the shell buffer.
        let path = OsString::from_wide(name.as_wide());
        CoTaskMemFree(Some(name.0.cast()));
        Ok(Some(path.into()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::UI::Shell::FOS_FILEMUSTEXIST;

    #[test]
    fn picker_keeps_defaults_but_requires_one_filesystem_folder() {
        let flags = options(FOS_ALLOWMULTISELECT | FOS_FILEMUSTEXIST);
        assert!(!flags.contains(FOS_ALLOWMULTISELECT));
        assert!(flags.contains(
            FOS_PICKFOLDERS | FOS_PATHMUSTEXIST | FOS_FORCEFILESYSTEM | FOS_FILEMUSTEXIST
        ));
        assert!(flags.contains(FOS_NOCHANGEDIR | FOS_DONTADDTORECENT));
    }
}
