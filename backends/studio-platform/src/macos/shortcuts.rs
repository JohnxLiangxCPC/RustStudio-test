//! One explicitly registered Control+Shift+F9. Only Carbon hotkey
//! notifications for this registration can reach the recording controls.
const SIGNATURE: u32 = u32::from_be_bytes(*b"RStL");
const PRESSED: u32 = 5;
const RELEASED: u32 = 6;

#[repr(C, packed(2))]
#[derive(Clone, Copy, Default)]
struct HotKeyId {
    signature: u32,
    number: u32,
}

struct Binding {
    number: u32,
    held: bool,
}

impl Binding {
    /// None forwards other applications' events to the next handler.
    /// Some(false) consumes our releases and repeated presses.
    fn receive(&mut self, key: HotKeyId, kind: u32) -> Option<bool> {
        if key.signature != SIGNATURE || key.number != self.number {
            return None;
        }
        match kind {
            PRESSED => Some(!std::mem::replace(&mut self.held, true)),
            RELEASED => {
                self.held = false;
                Some(false)
            }
            _ => None,
        }
    }
}

#[cfg(all(target_os = "macos", feature = "macos-shortcuts"))]
mod native;
#[cfg(all(target_os = "macos", feature = "macos-shortcuts"))]
pub use native::Listener;

#[test]
fn only_matching_releases_rearm_a_press() {
    let mut binding = Binding {
        number: 2,
        held: false,
    };
    let key = HotKeyId {
        signature: SIGNATURE,
        number: 2,
    };
    let stale = HotKeyId { number: 1, ..key };
    let other = HotKeyId {
        signature: 0,
        ..key
    };
    assert_eq!(binding.receive(stale, PRESSED), None);
    assert_eq!(binding.receive(key, RELEASED), Some(false));
    assert_eq!(binding.receive(key, PRESSED), Some(true));
    for ignored in [stale, other] {
        assert_eq!(binding.receive(ignored, RELEASED), None);
        assert_eq!(binding.receive(key, PRESSED), Some(false));
    }
    assert_eq!(binding.receive(key, 42), None);
    assert_eq!(binding.receive(key, PRESSED), Some(false));
    assert_eq!(binding.receive(key, RELEASED), Some(false));
    assert_eq!(binding.receive(key, PRESSED), Some(true));
}
