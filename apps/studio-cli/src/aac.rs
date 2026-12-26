//! Reblock stereo PCM without dropping samples between video frames.
use std::io;
use studio_media::Stereo;

pub const SIZE: usize = 1024;

pub struct AacInput {
    block: [Stereo; SIZE],
    used: usize,
}

impl Default for AacInput {
    fn default() -> Self {
        Self {
            block: [[0.0; 2]; SIZE],
            used: 0,
        }
    }
}

impl AacInput {
    pub fn push(
        &mut self,
        mut pcm: &[Stereo],
        mut send: impl FnMut(&[Stereo; SIZE]) -> io::Result<()>,
    ) -> io::Result<()> {
        while !pcm.is_empty() {
            let take = (SIZE - self.used).min(pcm.len());
            self.block[self.used..self.used + take].copy_from_slice(&pcm[..take]);
            self.used += take;
            pcm = &pcm[take..];
            if self.used == SIZE {
                send(&self.block)?;
                self.used = 0;
            }
        }
        Ok(())
    }

    pub fn finish(
        mut self,
        send: impl FnOnce(&[Stereo; SIZE]) -> io::Result<()>,
    ) -> io::Result<()> {
        if self.used != 0 {
            self.block[self.used..].fill([0.0; 2]);
            send(&self.block)?;
        }
        Ok(())
    }
}

#[test]
fn pack_video_intervals_with_padding_only_at_the_end() {
    let mut input = AacInput::default();
    let mut result = Vec::new();
    let mut send = |block: &[Stereo; SIZE]| {
        result.extend_from_slice(block);
        Ok(())
    };
    for i in 0..30 {
        input.push(&[[1.0, i as f32]; 1600], &mut send).unwrap();
    }
    input.finish(send).unwrap();
    assert_eq!(result.len(), 47 * SIZE);
    for (i, sample) in result[..48000].iter().enumerate() {
        assert_eq!(*sample, [1.0, (i / 1600) as f32]);
    }
    assert!(result[48000..].iter().all(|v| *v == [0.0; 2]));
}
