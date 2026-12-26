//! Explicit, local Lite defaults. Never serialize Desktop or a capture session.
use super::{AMBER, AVAILABLE, Desktop, MUTED, RichText, Ui};
use serde::{Deserialize, Serialize};
use std::{
    fs,
    io::{self, Read},
    path::{Path, PathBuf},
    thread::{self, JoinHandle},
    time::Duration,
};
use studio_recorder::RecordingMode;

const LIMIT: u64 = 64 * 1024;

pub(super) fn location() -> Option<PathBuf> {
    #[cfg(windows)]
    let base = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    #[cfg(target_os = "macos")]
    let base = std::env::home_dir().map(|p| p.join("Library/Application Support"));
    #[cfg(not(any(windows, target_os = "macos")))]
    let base = std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .or_else(|| std::env::home_dir().map(|p| p.join(".config")));
    Some(
        base.filter(|p| p.is_absolute())?
            .join("RustStudio/lite.json"),
    )
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Preset {
    version: u32,
    folder: String,
    cursor: bool,
    minutes: u32,
    segment_seconds: u32,
    volume: [u8; 2],
    muted: [bool; 2],
    quality: String,
}

impl Preset {
    fn capture(app: &Desktop) -> Self {
        Self {
            version: 1,
            folder: app.folder.clone(),
            cursor: app.cursor,
            minutes: app.minutes,
            segment_seconds: app.segment_seconds,
            volume: app.volume,
            muted: app.muted,
            quality: app.recorder.mode().name().into(),
        }
    }

    fn validate(&self) -> io::Result<RecordingMode> {
        if self.version != 1
            || !Path::new(&self.folder).is_absolute()
            || self.folder.chars().any(char::is_control)
            || !(1..=480).contains(&self.minutes)
            || !(1..=480 * 60).contains(&self.segment_seconds)
            || self.volume.iter().any(|&v| v > 100)
        {
            return Err(io::ErrorKind::InvalidData.into());
        }
        RecordingMode::ALL
            .into_iter()
            .find(|&mode| super::session::Recorder::supports(mode) && mode.name() == self.quality)
            .ok_or_else(|| io::ErrorKind::InvalidData.into())
    }

    fn read(path: &Path) -> io::Result<Option<Self>> {
        let info = match path.symlink_metadata() {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            other => other?,
        };
        if !info.is_file() || info.len() > LIMIT {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let mut bytes = Vec::new();
        fs::File::open(path)?
            .take(LIMIT + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() as u64 > LIMIT {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let preset: Self = serde_json::from_slice(&bytes)?;
        preset.validate()?;
        Ok(Some(preset))
    }

    fn write(&self, path: &Path) -> io::Result<()> {
        self.validate()?;
        let bytes = serde_json::to_vec_pretty(self)?;
        if bytes.len() as u64 > LIMIT {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let dir = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
        fs::create_dir_all(dir)?;
        let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
        std::io::Write::write_all(&mut tmp, &bytes)?;
        tmp.as_file().sync_all()?;
        tmp.persist(path)?;
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct Preferences {
    path: Option<PathBuf>,
    saved: Option<Preset>,
    pending: Option<JoinHandle<io::Result<Option<Preset>>>>,
    notice: Option<&'static str>,
}

impl Preferences {
    pub(super) fn remembered(&self) -> bool {
        self.saved.is_some()
    }

    fn change(&mut self, next: Option<Preset>) {
        let Some(path) = self.path.clone() else {
            return;
        };
        if self.pending.is_some() {
            return;
        }
        let previous = self.saved.clone();
        self.notice = None;
        let task = thread::Builder::new()
            .name("lite-settings".into())
            .spawn(move || {
                // A newer version or a second instance may have changed the file.
                if Preset::read(&path)? != previous {
                    return Err(io::Error::other("Settings changed on disk"));
                }
                match &next {
                    Some(preset) => preset.write(&path)?,
                    None => fs::remove_file(path)?,
                }
                Ok(next)
            });
        match task {
            Ok(job) => self.pending = Some(job),
            Err(_) => self.notice = Some("Could not start the settings worker."),
        }
    }

    fn finish(&mut self) {
        if let Some(job) = self.pending.take() {
            match job.join() {
                Ok(Ok(saved)) => {
                    self.saved = saved;
                    self.notice = Some(if self.remembered() {
                        "Settings saved for next launch."
                    } else {
                        "Forgot saved settings. Current controls are unchanged."
                    });
                }
                _ => self.notice = Some("Could not change settings. Check access and reopen Lite."),
            }
        }
    }
}

impl Drop for Preferences {
    fn drop(&mut self) {
        // Closing immediately after an explicit save should still finish it.
        self.finish();
    }
}

impl Desktop {
    pub(super) fn load_preferences(&mut self, path: Option<PathBuf>) {
        let Some(path) = path else {
            self.preferences.notice = Some("No local settings directory available.");
            return;
        };
        let Ok(saved) = Preset::read(&path) else {
            self.preferences.notice =
                Some("Cannot read lite.json. Using defaults. File left intact.");
            return;
        };
        if let Some(preset) = &saved {
            self.recorder
                .set_mode(preset.validate().expect("validated on read"));
            self.folder.clone_from(&preset.folder);
            self.cursor = preset.cursor;
            self.minutes = preset.minutes;
            self.segment_seconds = preset.segment_seconds;
            self.volume = preset.volume;
            self.muted = preset.muted;
        }
        self.preferences.path = Some(path);
        self.preferences.saved = saved;
    }

    pub(super) fn preference_controls(&mut self, ui: &mut Ui) {
        if !AVAILABLE {
            return;
        }
        if let Some(task) = &self.preferences.pending {
            if !task.is_finished() {
                ui.ctx().request_repaint_after(Duration::from_millis(50));
                ui.label("Updating settings…");
                return;
            }
            self.preferences.finish();
        }
        if self.recorder.control().is_some() {
            return;
        }
        let remembered = self.preferences.remembered();
        if self.preferences.path.is_some() && (remembered || self.recorder.has_saved_take()) {
            ui.horizontal_wrapped(|ui| {
                let enabled = !self.picker.busy() && !self.confirm;
                let label = if remembered {
                    "Update settings"
                } else {
                    "Remember settings"
                };
                ui.add_enabled_ui(enabled, |ui| {
                    if ui.button(label).clicked() {
                        let preset = Preset::capture(self);
                        if preset.validate().is_ok() {
                            self.preferences.change(Some(preset));
                        } else {
                            self.preferences.notice =
                                Some("Use an absolute save folder to remember settings.");
                        }
                    }
                    if remembered && ui.button("Forget settings").clicked() {
                        self.preferences.change(None);
                    }
                });
                ui.label(
                    RichText::new(
                        "For next launch: save folder, audio, cursor, quality and limits.",
                    )
                    .color(MUTED),
                );
            });
        }
        if let Some(notice) = self.preferences.notice {
            ui.label(RichText::new(notice).color(AMBER));
        }
    }
}

/// Only run with the private FileChooser and ScreenCast services. Use a real
/// settings file whose original parent moved after the last successful save.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn repair_private(
    ctx: &eframe::egui::Context,
    app: &mut Desktop,
    expected: &str,
    cancel: bool,
) {
    use super::{draw, retry::click_text};
    let root = tempfile::tempdir().unwrap();
    let config = root.path().join("lite.json");
    let old = root.path().join("previous");
    let moved = root.path().join("moved");
    fs::create_dir(&old).unwrap();
    fs::write(old.join("kept.mp4"), b"original").unwrap();
    let mut saved = Preset::capture(app);
    saved.folder = old.to_str().unwrap().into();
    saved.write(&config).unwrap();
    let original = fs::read(&config).unwrap();
    fs::rename(&old, &moved).unwrap();
    app.load_preferences(Some(config.clone()));
    assert_eq!(app.folder, saved.folder);
    assert!(app.can_repeat());
    click_text(ctx, app, "Record again…");
    let deadline = std::time::Instant::now() + Duration::from_secs(3);
    while app.recorder.control().is_some() {
        assert!(std::time::Instant::now() < deadline);
        draw(ctx, app, None, false);
        thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(app.recorder.folder_recovery.as_ref().unwrap().parent, old);
    assert!(!app.recorder.repeat_pending());
    assert_eq!(app.recorder.frames, 0);
    let diagnostic = app.recorder.result.clone();
    click_text(ctx, app, "Choose folder…");
    while app.picker.pending() {
        assert!(std::time::Instant::now() < deadline);
        draw(ctx, app, None, false);
        thread::sleep(Duration::from_millis(10));
    }
    assert!(app.picker.notice.is_none());
    assert!(app.recorder.control().is_none());
    assert_eq!(app.recorder.result, diagnostic);
    assert_eq!(fs::read(config).unwrap(), original);
    assert!(!old.exists());
    assert_eq!(fs::read(moved.join("kept.mp4")).unwrap(), b"original");
    assert!(fs::read_dir(expected).unwrap().next().is_none());
    if cancel {
        assert_eq!(app.folder, saved.folder);
        println!("Lite folder selection cancelled without capture.");
    } else {
        assert_eq!(app.folder, expected);
        click_text(ctx, app, "Retry preview");
        assert!(app.recorder.control().unwrap().waiting());
        assert!(app.recorder.folder_recovery.is_none());
        assert!(!app.recorder.repeat_pending());
        println!("Lite repaired the missing destination before manual preview.");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn open(path: &Path) -> Desktop {
        let mut app = Desktop::new(false);
        app.load_preferences(Some(path.to_owned()));
        app
    }

    #[test]
    fn explicit_save_and_forget_do_not_restore_any_recording_session() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("RustStudio/lite.json");
        let mut app = open(&path);
        assert!(!app.can_repeat() && !path.exists());
        app.folder = root.path().join("錄影 + #").to_str().unwrap().into();
        app.minutes = 480;
        app.segment_seconds = 1;
        app.volume = [65, 93];
        app.muted = [false, true];
        app.cursor = false;
        app.recorder.set_mode(RecordingMode::FullHd30);
        app.recorder.result = Some(Err("private diagnostic".into()));
        let preset = Preset::capture(&app);
        app.preferences.change(Some(preset.clone()));
        app.volume = [100; 2];
        drop(app);
        let json: serde_json::Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert_eq!(json.as_object().unwrap().len(), 8);
        assert!(!json.to_string().contains("private diagnostic"));
        let mut next = open(&path);
        assert_eq!(Preset::capture(&next), preset);
        assert_eq!(next.gains(), [65, 0]);
        assert_eq!(next.can_repeat(), AVAILABLE);
        assert!(next.recorder.result.is_none() && next.recorder.control().is_none());
        assert!(next.recording_action().is_none() && !next.recorder.repeat_pending());
        assert!(next.recorder.published_folder().is_none());
        next.volume = [17, 87];
        next.preferences.change(Some(Preset::capture(&next)));
        next.preferences.finish();
        assert_eq!(open(&path).volume, [17, 87]);
        next.preferences.change(None);
        next.preferences.finish();
        assert!(!path.exists() && !next.can_repeat());
        assert_eq!(next.volume, [17, 87]);
        assert_eq!(open(&path).volume, [100; 2]);
    }

    #[test]
    fn malformed_or_newer_defaults_never_partially_apply_or_get_overwritten() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("lite.json");
        let mut pristine = Desktop::new(false);
        pristine.folder = root.path().to_str().unwrap().into();
        pristine.volume = [23, 75];
        let mut inputs = vec![b"{".to_vec(), vec![b' '; LIMIT as usize + 1]];
        for (key, value) in [
            ("version", "2"),
            ("minutes", "0"),
            ("minutes", "481"),
            ("segment_seconds", "0"),
            ("segment_seconds", "28801"),
            ("volume", "[0,101]"),
            ("quality", "\"4k\""),
            ("folder", "\"relative\""),
            ("source", "123"),
        ] {
            let mut data = serde_json::to_value(Preset::capture(&pristine)).unwrap();
            data[key] = serde_json::from_str(value).unwrap();
            inputs.push(serde_json::to_vec(&data).unwrap());
        }
        for bytes in inputs {
            fs::write(&path, &bytes).unwrap();
            let app = open(&path);
            assert!(!app.can_repeat() && app.preferences.path.is_none());
            assert!(app.preferences.notice.is_some());
            assert_eq!(app.volume, [100; 2]);
            assert_eq!(fs::read(&path).unwrap(), bytes);
        }
    }

    #[test]
    fn high_rate_defaults_require_linux_recording_and_never_start_capture() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("lite.json");
        for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            let mut app = Desktop::new(false);
            app.folder = root.path().to_str().unwrap().into();
            let mut preset = Preset::capture(&app);
            preset.quality = mode.name().into();
            let bytes = serde_json::to_vec(&preset).unwrap();
            fs::write(&path, &bytes).unwrap();
            let loaded = open(&path);
            if cfg!(all(target_os = "linux", feature = "linux-recording")) {
                assert_eq!(loaded.recorder.mode(), mode);
                assert_eq!(Preset::capture(&loaded), preset);
            } else {
                assert_eq!(loaded.recorder.mode(), RecordingMode::Hd30);
                assert!(!loaded.preferences.remembered());
            }
            assert!(loaded.recorder.control().is_none());
            assert_eq!(fs::read(&path).unwrap(), bytes);
        }
    }

    #[test]
    fn stale_instances_cannot_overwrite_or_forget_a_changed_file() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("lite.json");
        let mut app = open(&path);
        app.folder = root.path().to_str().unwrap().into();
        let original = Preset::capture(&app);
        original.write(&path).unwrap();
        let mut stale = open(&path);
        let mut replacement = original.clone();
        replacement.minutes = 3;
        replacement.write(&path).unwrap();
        for change in [Some(original), None] {
            stale.preferences.change(change);
            stale.preferences.finish();
            assert!(
                stale
                    .preferences
                    .notice
                    .unwrap()
                    .contains("Could not change")
            );
            assert_eq!(open(&path).minutes, 3);
        }
    }

    #[test]
    fn remember_and_forget_buttons_are_reachable_after_save_and_restart() {
        if !AVAILABLE {
            return;
        }
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("lite.json");
        let mut app = open(&path);
        #[cfg(any(
            windows,
            all(target_os = "linux", feature = "linux-recording"),
            all(target_os = "macos", feature = "macos-recording")
        ))]
        {
            assert!(app.recorder.fixed_microphone().is_none());
            super::super::retry::click_text(
                &Default::default(),
                &mut app,
                "Keep the same microphone",
            );
            assert!(app.recorder.fixed_microphone().is_some());
            assert!(
                app.preview_notice()
                    .contains("locks the current default microphone")
            );
        }
        app.folder = root.path().to_str().unwrap().into();
        app.recorder
            .launch(root.path().join("take"), [100; 2], |_| {
                Ok(studio_recorder::Outcome::Saved { segments: 1 })
            });
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while app.recorder.control().is_some() {
            assert!(std::time::Instant::now() < deadline);
            app.recorder.poll();
            thread::yield_now();
        }
        super::super::retry::click_text(&Default::default(), &mut app, "Remember settings");
        drop(app);
        let mut reopened = open(&path);
        assert!(reopened.can_repeat());
        #[cfg(any(
            windows,
            all(target_os = "linux", feature = "linux-recording"),
            all(target_os = "macos", feature = "macos-recording")
        ))]
        assert!(reopened.recorder.fixed_microphone().is_none());
        super::super::retry::click_text(&Default::default(), &mut reopened, "Forget settings");
        drop(reopened);
        assert!(!path.exists());
    }
}
