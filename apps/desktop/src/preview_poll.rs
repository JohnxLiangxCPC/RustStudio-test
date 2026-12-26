//! Align an idle window with 10 fps thumbnails without making the
//! recording worker access egui or wait for an event loop.
use super::LIVE_REPAINT;
use std::time::{Duration, Instant};
use studio_recorder::{PreviewImage, PreviewRead};

const SEARCH_INTERVAL: Duration = Duration::from_millis(25);
const SEARCH_WINDOW: Duration = Duration::from_millis(200);
const BUSY_RETRY: Duration = Duration::from_millis(8);

#[derive(Default)]
enum Timer {
    #[default]
    Idle,
    SearchingUntil(Instant),
    ExpectedAt(Instant),
}

#[derive(Default)]
pub(super) struct Reads {
    pub busy: u64,
    pub runs: u64,
    /// First non-busy result after one or two collisions was a fresh slot.
    pub recovered: u64,
}

#[derive(Default)]
pub(super) struct Schedule {
    recording: Option<bool>,
    timer: Timer,
    busy_reads: u8,
}

impl Schedule {
    pub(super) fn read(&mut self, result: PreviewRead, reads: &mut Reads) -> Option<PreviewImage> {
        let image = match result {
            PreviewRead::Busy => {
                reads.runs += u64::from(self.busy_reads == 0);
                reads.busy += 1;
                self.busy_reads = self.busy_reads.saturating_add(1);
                return None;
            }
            PreviewRead::Ready(image) => {
                reads.recovered += u64::from(matches!(self.busy_reads, 1 | 2));
                Some(image)
            }
            PreviewRead::Empty => None,
        };
        self.busy_reads = 0;
        image
    }

    pub(super) fn expect(&mut self, recording: bool, next_slot: Instant) {
        // Let the new picture finish converting before attempting the read.
        self.recording = Some(recording);
        self.timer = Timer::ExpectedAt(next_slot + Duration::from_millis(10));
    }

    pub(super) fn delay(&mut self, now: Instant, recording: bool) -> Duration {
        // The worker resets its timeline on Start. Likewise the first frame
        // after a hidden window has no valid prior cadence. Bound the faster
        // polling by wall time, even if input generates extra passes.
        if self.recording != Some(recording) {
            self.recording = Some(recording);
            self.timer = Timer::SearchingUntil(now + SEARCH_WINDOW);
        }
        let delay = match self.timer {
            Timer::SearchingUntil(end) if now < end => SEARCH_INTERVAL.min(end - now),
            Timer::ExpectedAt(due) if now < due => (due - now).min(Duration::from_millis(110)),
            Timer::ExpectedAt(_) => {
                self.timer = Timer::Idle;
                Duration::from_millis(16)
            }
            Timer::SearchingUntil(_) | Timer::Idle => {
                self.timer = Timer::Idle;
                LIVE_REPAINT
            }
        };
        // The worker holds the slot during conversion. A collision is
        // different from an empty slot, but should never cause a busy loop.
        if matches!(self.busy_reads, 1 | 2) {
            delay.min(BUSY_RETRY)
        } else {
            delay
        }
    }
}

#[test]
fn busy_slots_get_two_short_retries_without_postponing_earlier_deadlines() {
    let now = Instant::now();
    let ms = Duration::from_millis;
    let mut poll = Schedule::default();
    poll.expect(false, now);
    let mut at = now + ms(10);
    let mut reads = Reads::default();
    for tick in 0..300 {
        assert!(poll.read(PreviewRead::Busy, &mut reads).is_none());
        let delay = poll.delay(at, false);
        assert_eq!(delay, if tick < 2 { ms(8) } else { LIVE_REPAINT });
        at += delay;
    }
    assert_eq!((reads.runs, reads.busy, reads.recovered), (1, 300, 0));
    poll.read(PreviewRead::Empty, &mut reads);
    assert_eq!(poll.delay(at, false), LIVE_REPAINT);
    poll.read(PreviewRead::Busy, &mut reads);
    assert_eq!(poll.delay(at, false), ms(8));
    poll.read(PreviewRead::Empty, &mut reads);
    poll.expect(false, at + ms(100));
    poll.read(PreviewRead::Busy, &mut reads);
    assert_eq!(poll.delay(at + ms(108), false), ms(2));
}

#[test]
fn count_only_ready_slots_within_the_retry_limit_and_same_visible_session() {
    let now = Instant::now();
    let ready = || {
        PreviewRead::Ready(PreviewImage {
            rgb: vec![],
            received: now,
            conversion_started: now,
            converted: now,
            recording: false,
        })
    };
    let mut poll = Schedule::default();
    let mut reads = Reads::default();
    for n in 0..4 {
        for _ in 0..n {
            poll.read(PreviewRead::Busy, &mut reads);
        }
        assert!(poll.read(ready(), &mut reads).is_some());
    }
    poll.read(PreviewRead::Busy, &mut reads);
    poll.read(PreviewRead::Empty, &mut reads);
    poll.read(ready(), &mut reads);
    poll.read(PreviewRead::Busy, &mut reads);
    poll = Schedule::default();
    poll.read(ready(), &mut reads);
    assert_eq!((reads.runs, reads.busy, reads.recovered), (5, 8, 2));
}

#[test]
fn early_input_preserves_the_hint_and_a_miss_only_retries_once() {
    let mut poll = Schedule::default();
    let now = Instant::now();
    let ms = Duration::from_millis;
    poll.expect(false, now + ms(100));
    assert_eq!(poll.delay(now, false), ms(110));
    assert_eq!(poll.delay(now + ms(80), false), ms(30));
    assert_eq!(poll.delay(now + ms(110), false), ms(16));
    assert_eq!(poll.delay(now + ms(126), false), LIVE_REPAINT);
    poll.expect(false, now);
    assert_eq!(poll.delay(now + ms(140), false), ms(16));
    assert_eq!(poll.delay(now + ms(156), false), LIVE_REPAINT);
}

#[test]
fn opening_and_start_each_have_one_bounded_search() {
    let mut poll = Schedule::default();
    let now = Instant::now();
    let ms = Duration::from_millis;
    for (recording, start) in [(false, now), (true, now + ms(1000))] {
        for i in 0..8 {
            assert_eq!(poll.delay(start + ms(i * 25), recording), ms(25));
        }
        assert_eq!(poll.delay(start + ms(199), recording), ms(1));
        assert_eq!(poll.delay(start + ms(200), recording), LIVE_REPAINT);
        assert_eq!(poll.delay(start + ms(500), recording), LIVE_REPAINT);
    }
}

#[test]
fn start_replaces_a_preview_prediction_and_a_fresh_image_ends_the_search() {
    let mut app = super::Desktop::new(false);
    let now = Instant::now();
    let ms = Duration::from_millis;
    app.poll.expect(false, now + ms(60));
    app.poll.expect(false, now + ms(85));
    assert_eq!(app.poll.delay(now, false), ms(95));
    assert_eq!(app.poll.delay(now, true), SEARCH_INTERVAL);
    app.poll.expect(true, now + ms(100));
    assert_eq!(app.poll.delay(now + ms(50), true), ms(60));
    app.clear_preview();
    assert_eq!(app.poll.delay(now + ms(55), true), SEARCH_INTERVAL);
}
