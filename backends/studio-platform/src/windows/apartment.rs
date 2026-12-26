use std::{io, marker::PhantomData, rc::Rc};
use windows::Win32::System::Com::{
    COINIT, COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE, COINIT_MULTITHREADED, CoInitializeEx,
    CoUninitialize,
};

pub(super) struct Apartment(PhantomData<Rc<()>>);

impl Apartment {
    pub(super) fn enter() -> io::Result<Self> {
        Self::initialize(COINIT_MULTITHREADED)
    }

    pub(super) fn enter_dialog() -> io::Result<Self> {
        Self::initialize(COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
    }

    fn initialize(mode: COINIT) -> io::Result<Self> {
        // SAFETY: No reserved pointer. The !Send guard balances S_OK and S_FALSE
        // on this same thread and is only constructed on success.
        unsafe { CoInitializeEx(None, mode) }
            .ok()
            .map_err(io::Error::other)?;
        Ok(Self(PhantomData))
    }
}

impl Drop for Apartment {
    fn drop(&mut self) {
        // SAFETY: Paired with the successful initialization in enter().
        unsafe { CoUninitialize() };
    }
}
