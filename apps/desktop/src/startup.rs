//! Opt-in startup probe. Observe the actual mixer checkbox and its next frame.
//! Do not mutate the mixer directly or persist settings.
use eframe::egui::{Event, PointerButton, Pos2, RawInput, Response};
use std::{cell::OnceCell, rc::Rc, time::Instant};

/// Cumulative times are local to this process. Emit them together after the
/// first-frame marker so pipe writes cannot stall any of the measured stages.
#[derive(Clone)]
pub(super) struct Timeline {
    origin: Instant,
    times: Rc<[OnceCell<u128>; 8]>,
}

#[derive(Clone, Copy)]
pub(super) enum Stage {
    Native,
    EventLoop,
    Window,
    Creator,
    Style,
    Ui,
    Layout,
    Frame,
}

impl Timeline {
    pub(super) fn start() -> Self {
        Self {
            origin: Instant::now(),
            times: Default::default(),
        }
    }

    pub(super) fn mark(&self, stage: Stage) {
        self.times[stage as usize].get_or_init(|| self.origin.elapsed().as_nanos());
    }

    pub(super) fn install(&self, options: &mut eframe::NativeOptions) {
        let clock = self.clone();
        options.event_loop_builder = Some(Box::new(move |_| clock.mark(Stage::EventLoop)));
        let clock = self.clone();
        options.window_builder = Some(Box::new(move |builder| {
            clock.mark(Stage::Window);
            builder
        }));
    }

    fn samples(&self) -> Option<[u128; 8]> {
        let mut samples = [0; 8];
        for (result, time) in samples.iter_mut().zip(self.times.iter()) {
            *result = *time.get()?;
        }
        samples.is_sorted().then_some(samples)
    }

    pub(super) fn report(self) {
        if let Some([native, event, window, creator, style, ui, layout, frame]) = self.samples() {
            println!(
                "RUSTSTUDIO_STAGES {native} {event} {window} {creator} {style} {ui} {layout} {frame}"
            );
        } else {
            println!("RUSTSTUDIO_STAGES_INCOMPLETE");
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub(super) enum Probe {
    #[default]
    Off,
    Waiting {
        simulate: bool,
    },
    Target {
        pos: Pos2,
        muted: bool,
        simulate: bool,
    },
    Injected {
        muted: bool,
    },
    Changed {
        frame: u64,
        muted: bool,
    },
    Complete,
    Failed,
}

impl Probe {
    pub(super) fn input(&mut self, input: &mut RawInput) {
        let Self::Target {
            pos,
            simulate: true,
            muted,
        } = *self
        else {
            return;
        };
        // Never aim a synthetic click at a layout changed by an external action.
        if input.events.iter().any(|event| {
            matches!(
                event,
                Event::PointerButton { .. }
                    | Event::MouseWheel { .. }
                    | Event::Key { .. }
                    | Event::Touch { .. }
            )
        }) || input.viewport().visible() == Some(false)
        {
            *self = Self::Failed;
            return;
        }
        *self = Self::Injected { muted };
        input.events.push(Event::PointerMoved(pos));
        for pressed in [true, false] {
            input.events.push(Event::PointerButton {
                pos,
                button: PointerButton::Primary,
                pressed,
                modifiers: Default::default(),
            });
        }
    }

    pub(super) fn observe(&mut self, control: &Response, muted: bool, idle: bool) {
        if matches!(self, Self::Off | Self::Complete | Self::Failed) {
            return;
        }
        let ctx = &control.ctx;
        let frame = ctx.cumulative_frame_nr();
        if frame == 0 {
            return;
        }
        if !idle
            || !control.enabled()
            || !control.interact_rect.is_positive()
            || ctx.input(|i| i.viewport().visible() == Some(false))
        {
            *self = Self::Failed;
            return;
        }
        match *self {
            Self::Waiting { simulate } => {
                let pos = control.interact_rect.center();
                *self = Self::Target {
                    pos,
                    muted,
                    simulate,
                };
                if simulate {
                    ctx.request_repaint();
                } else {
                    let pixel = pos * ctx.pixels_per_point();
                    println!("RUSTSTUDIO_MUTE_TARGET {:.0} {:.0}", pixel.x, pixel.y);
                }
            }
            Self::Target {
                muted: original,
                simulate: false,
                ..
            }
            | Self::Injected { muted: original }
                if control.changed() =>
            {
                if muted != original && control.clicked_by(PointerButton::Primary) {
                    *self = Self::Changed { frame, muted };
                    ctx.request_repaint();
                } else {
                    *self = Self::Failed;
                }
            }
            Self::Injected { .. } => *self = Self::Failed,
            Self::Changed {
                frame: clicked,
                muted: expected,
            } if frame > clicked => {
                if muted == expected && !control.changed() {
                    *self = Self::Complete;
                    println!("RUSTSTUDIO_INTERACTIVE");
                } else {
                    *self = Self::Failed;
                }
            }
            _ => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Desktop, egui};

    #[test]
    fn stages_are_ordered_and_recorded_once_across_callbacks() {
        use Stage::*;
        let clock = Timeline::start();
        let hook = clock.clone();
        assert!(clock.samples().is_none());
        for stage in [Native, EventLoop, Window, Creator, Style, Ui, Layout, Frame] {
            hook.mark(stage);
        }
        let first = clock.samples().unwrap();
        clock.mark(Ui);
        assert_eq!(clock.samples(), Some(first));
        let invalid = Timeline::start();
        for (index, cell) in invalid.times.iter().enumerate() {
            cell.set((8 - index) as u128).unwrap();
        }
        assert!(invalid.samples().is_none());
    }

    fn frame(app: &mut Desktop, ctx: &egui::Context, mut input: RawInput) {
        input.screen_rect = Some(egui::Rect::from_min_size(
            Pos2::ZERO,
            egui::vec2(900., 600.),
        ));
        app.startup.input(&mut input);
        ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    }

    fn ready(simulate: bool, muted: bool) -> (Desktop, egui::Context) {
        let mut app = Desktop::new(true);
        app.muted[0] = muted;
        app.startup = Probe::Waiting { simulate };
        let ctx = egui::Context::default();
        frame(&mut app, &ctx, RawInput::default());
        assert_eq!(app.startup, Probe::Waiting { simulate });
        frame(&mut app, &ctx, RawInput::default());
        assert!(matches!(app.startup, Probe::Target { .. }));
        (app, ctx)
    }

    #[test]
    fn requires_a_real_checkbox_change_and_a_subsequent_frame() {
        for original in [false, true] {
            let (mut app, ctx) = ready(true, original);
            frame(&mut app, &ctx, RawInput::default());
            assert!(matches!(app.startup, Probe::Changed { .. }));
            assert_eq!(app.muted, [!original, false]);
            frame(&mut app, &ctx, RawInput::default());
            assert_eq!(app.startup, Probe::Complete);
            assert!(app.recorder.control().is_none());
            let mut input = RawInput::default();
            app.startup.input(&mut input);
            assert!(input.events.is_empty());
        }
    }

    #[test]
    fn normal_benchmark_and_external_mode_do_not_generate_actions() {
        let (mut app, ctx) = ready(false, false);
        for _ in 0..3 {
            frame(&mut app, &ctx, RawInput::default());
            assert!(matches!(app.startup, Probe::Target { .. }));
        }
        assert_eq!(app.muted, [false, false]);
        let mut ordinary = Desktop::new(true);
        for _ in 0..4 {
            frame(&mut ordinary, &ctx, RawInput::default());
        }
        assert_eq!(ordinary.startup, Probe::Off);
        assert_eq!(ordinary.muted, [false, false]);
    }

    #[test]
    fn a_missed_injection_cannot_be_rescued_by_an_unrelated_later_click() {
        let (mut app, ctx) = ready(true, false);
        app.startup.input(&mut RawInput::default());
        assert!(matches!(app.startup, Probe::Injected { .. }));
        frame(&mut app, &ctx, RawInput::default());
        assert_eq!(app.startup, Probe::Failed);
        assert!(!app.muted[0]);
    }

    #[test]
    fn hidden_or_reverted_changes_do_not_signal_readiness() {
        let (mut app, ctx) = ready(true, false);
        let mut hidden = RawInput::default();
        hidden
            .viewports
            .get_mut(&hidden.viewport_id)
            .unwrap()
            .minimized = Some(true);
        frame(&mut app, &ctx, hidden);
        assert_eq!(app.startup, Probe::Failed);
        assert!(!app.muted[0]);
        let (mut app, ctx) = ready(true, false);
        frame(&mut app, &ctx, RawInput::default());
        app.muted[0] = false;
        frame(&mut app, &ctx, RawInput::default());
        assert_eq!(app.startup, Probe::Failed);
    }
}
