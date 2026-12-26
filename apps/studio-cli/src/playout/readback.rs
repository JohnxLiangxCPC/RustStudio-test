//! Output storage for Windows software capture, scoped to one picker session.
use super::PENDING;
use crate::{RecordingProfile, encoder_queue::WINDOWS_CAPACITY};
use std::{io, sync::Arc};

// Pictures::offer reserves a pending slot before conversion. Allow for
// the last selected image, the encoder channel and one active encode.
const LIMIT: usize = PENDING + 1 + WINDOWS_CAPACITY + 1;

pub(crate) struct Buffers {
    bytes: usize,
    images: Vec<Arc<Vec<u8>>>,
}

impl Buffers {
    pub(crate) fn new(profile: RecordingProfile) -> Self {
        Self {
            bytes: profile.nv12_bytes(),
            images: Vec::with_capacity(LIMIT),
        }
    }

    /// On success the converter must have written both planes, including bars.
    pub(crate) fn convert(
        &mut self,
        write: impl FnOnce(&mut [u8]) -> io::Result<()>,
    ) -> io::Result<Arc<Vec<u8>>> {
        for image in &mut self.images {
            if let Some(pixels) = Arc::get_mut(image) {
                write(pixels)?;
                return Ok(Arc::clone(image));
            }
        }
        if self.images.len() == LIMIT {
            return Err(io::Error::other("all Windows readback buffers are in use"));
        }
        let mut pixels = vec![0; self.bytes];
        write(&mut pixels)?;
        let image = Arc::new(pixels);
        self.images.push(Arc::clone(&image));
        Ok(image)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::playout::{Pictures, STEP};

    #[test]
    fn full_pipeline_holds_distinct_images_until_the_worker_releases_one() {
        let mut pool = Buffers::new(RecordingProfile::FullHd30);
        assert!(pool.images.is_empty());
        let mut pictures = Pictures::new();
        let mut worker = Vec::new();
        for i in 0..LIMIT {
            let next = i.min(WINDOWS_CAPACITY + 1) as u64;
            pictures
                .offer(next, (i * STEP) as u64, || {
                    pool.convert(|out| {
                        assert_eq!(out.len(), 1920 * 1080 * 3 / 2);
                        out.fill(i as u8);
                        Ok(())
                    })
                })
                .unwrap();
            if i <= WINDOWS_CAPACITY {
                worker.push(pictures.take(next).unwrap());
            } else if i == WINDOWS_CAPACITY + 1 {
                // A picture held for repetition can be newer than the queue.
                pictures.take(next).unwrap();
            }
        }
        assert_eq!(pool.images.len(), LIMIT);
        assert!(pool.convert(|_| panic!("overwrote a lease")).is_err());
        let released = worker.remove(0).as_ptr();
        let replacement = pool
            .convert(|out| {
                out.fill(255);
                Ok(())
            })
            .unwrap();
        assert_eq!(replacement.as_ptr(), released);
        for i in 1..LIMIT {
            let frame = if i <= WINDOWS_CAPACITY {
                Arc::clone(&worker[i - 1])
            } else {
                pictures.take(i as u64).unwrap()
            };
            assert!(frame.iter().all(|&byte| byte == i as u8));
        }
    }

    #[test]
    fn two_hour_slot_replay_reuses_eight_images_with_a_busy_encoder() {
        use std::collections::VecDeque;

        for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
            let mut pool = Buffers::new(profile);
            let mut pictures = Pictures::new();
            let mut leased = VecDeque::new();
            for slot in 0..216_000u64 {
                pictures
                    .offer(slot, slot * STEP as u64, || {
                        pool.convert(|out| {
                            // Exercise ownership only, without simulating pixel conversion.
                            out[..8].copy_from_slice(&slot.to_le_bytes());
                            Ok(())
                        })
                    })
                    .unwrap();
                leased.push_back(pictures.take(slot).unwrap());
                if leased.len() > WINDOWS_CAPACITY + 1 {
                    let done = leased.pop_front().unwrap();
                    let expected = slot - leased.len() as u64;
                    assert_eq!(done[..8], expected.to_le_bytes());
                }
            }
            assert_eq!(pool.images.len(), WINDOWS_CAPACITY + 2);
        }
    }

    #[test]
    fn preview_reset_reuses_storage_and_failed_conversion_never_advances_playout() {
        let mut pool = Buffers::new(RecordingProfile::Hd30);
        let mut preview = Pictures::new();
        preview
            .offer(0, 0, || {
                pool.convert(|out| {
                    out.fill(52);
                    Ok(())
                })
            })
            .unwrap();
        let held = preview.take(0).unwrap();
        let repeated = preview.take(1).unwrap();
        assert!(Arc::ptr_eq(&held, &repeated));
        drop((preview, held));
        let spare = pool
            .convert(|out| {
                out.fill(10);
                Ok(())
            })
            .unwrap();
        drop(spare);
        assert_eq!(pool.images.len(), 2);
        let mut live = Pictures::new();
        let failed = live.offer(0, 0, || {
            pool.convert(|out| {
                out[0] = 99;
                Err(io::Error::other("readback failed"))
            })
        });
        assert!(failed.is_err());
        assert!(live.take(0).is_err());
        assert!(repeated.iter().all(|&byte| byte == 52));
        let address = repeated.as_ptr();
        drop(repeated);
        live.offer(0, 0, || {
            pool.convert(|out| {
                out.fill(18);
                Ok(())
            })
        })
        .unwrap();
        assert_eq!(live.take(0).unwrap().as_ptr(), address);
        assert_eq!(pool.images.len(), 2);
    }
}
