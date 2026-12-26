use studio_media::{AudioSource, FrameTime, SAMPLE_RATE, Stereo, VideoSource};

const BARS: [[u8; 3]; 7] = [
    [255, 255, 255],
    [255, 255, 0],
    [0, 255, 255],
    [0, 255, 0],
    [255, 0, 255],
    [255, 0, 0],
    [0, 0, 255],
];

/// White flash and 10 ms, 1 kHz square pulse at each whole second.
pub struct TestPattern;

impl VideoSource for TestPattern {
    fn dimensions(&self) -> (usize, usize) {
        (224, 126)
    }

    fn render(&self, time: FrameTime, rgb: &mut [u8]) {
        let (width, height) = self.dimensions();
        assert_eq!(rgb.len(), width * height * 3);
        if time.index.is_multiple_of(u64::from(time.fps.get())) {
            rgb.fill(255);
            return;
        }
        let (row, rest) = rgb.split_at_mut(width * 3);
        for (x, pixel) in row.as_chunks_mut::<3>().0.iter_mut().enumerate() {
            *pixel = BARS[x * BARS.len() / width];
        }
        for line in rest.chunks_exact_mut(row.len()) {
            line.copy_from_slice(row);
        }
    }
}

impl AudioSource for TestPattern {
    fn render_audio(&self, first_sample: u64, buffer: &mut [Stereo]) {
        let rate = u64::from(SAMPLE_RATE);
        for (offset, sample) in buffer.iter_mut().enumerate() {
            let position = (first_sample + offset as u64) % rate;
            let amplitude = if position >= rate / 100 {
                0.0
            } else if position % (rate / 1000) < rate / 2000 {
                0.25
            } else {
                -0.25
            };
            *sample = [amplitude; 2];
        }
    }
}
