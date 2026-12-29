//! Match exactly the samples submitted to VisualOn to the same positions in
//! independent MP4 decodes. Only used by the short, isolated PipeWire fixture.
mod recovery;
use super::*;

pub(super) struct Capture {
    missing: Vec<u8>,
    mixed: Vec<Stereo>,
}

impl Capture {
    pub(super) fn new(frames: usize) -> Self {
        Self {
            missing: Vec::with_capacity(frames),
            mixed: Vec::with_capacity(frames),
        }
    }

    pub(super) fn read(
        &mut self,
        input: &mut Inputs,
        first: u64,
    ) -> io::Result<studio_core::audio::MixBlock> {
        // Peeking neither consumes samples nor polls the capture worker. Mix
        // before any other call that could change these two input buffers.
        let mask = input.test_missing_mask(first);
        let block = input.mix(first)?;
        self.missing.extend_from_slice(&mask);
        self.mixed.extend_from_slice(&block);
        Ok(block)
    }

    pub(super) fn check(&self, expected: [u64; 3]) {
        let mut totals = [0; 3];
        assert_eq!(self.mixed.len(), self.missing.len());
        for (&mask, sample) in self.missing.iter().zip(&self.mixed) {
            totals[0] += u64::from(mask & 1);
            totals[1] += u64::from(mask >> 1);
            if mask == 3 {
                totals[2] += 1;
                assert_eq!(*sample, [0.; 2]);
            }
        }
        assert_eq!(totals, expected);
    }

    fn measure(&self, decoded: &[Stereo], saved: usize) -> ([usize; 4], [[f64; 4]; 4]) {
        // Exclude the lead once across all files. The unpublished suffix,
        // including any final AAC padding, contributes no positions.
        let played = &decoded[AAC_DELAY..AAC_DELAY + saved];
        let mut lengths = [0; 4];
        let mut energy = [[0.; 4]; 4];
        for (i, &[left, right]) in played.iter().enumerate() {
            let bucket = self.missing[i] as usize;
            lengths[bucket] += 1;
            let [a, b] = self.mixed[i];
            for (sum, value) in energy[bucket].iter_mut().zip([a, b, left, right]) {
                assert!(value.is_finite());
                *sum += f64::from(value).powi(2);
            }
        }
        (lengths, energy)
    }

    pub(super) fn report(&self, decoded: &[Stereo], saved: usize, recovery: &str) {
        let (counts, energy) = self.measure(decoded, saved);
        let counts = counts.map(|n| n.to_string()).join("/");
        let values = energy
            .as_flattened()
            .iter()
            .map(|v| ((v * 1_000_000_000.).round() as u64).to_string())
            .collect::<Vec<_>>()
            .join("/");
        println!("MEDIA retained={counts} energy={values} {recovery}");
    }
}

pub(super) fn append(output: &mut Vec<Stereo>, pcm: &[Stereo], edited: bool) {
    // Unedited files own whole packets. Edited files may decode additional
    // samples beyond the exact presentation end. Trim each file separately.
    output.extend_from_slice(if edited { &pcm[..CUT] } else { pcm });
}

#[test]
fn decoded_positions_keep_packet_ownership_and_exclude_unpublished_samples() {
    let saved = 2 * CUT - AAC_DELAY;
    let mut capture = Capture {
        missing: vec![0; saved + 1],
        mixed: vec![[0.5, -0.5]; saved + 1],
    };
    let cut = CUT - AAC_DELAY;
    capture.missing[cut - 1] = 1;
    capture.missing[cut] = 2;
    capture.missing[cut + 128] = 3;
    capture.missing[saved - 1] = 3;
    capture.missing[saved] = 3;
    for i in [cut + 128, saved - 1, saved] {
        capture.mixed[i] = [0.; 2];
    }
    capture.check([4, 4, 3]);
    let mut first = vec![[0., 0.]; CUT + 128];
    let mut second = first.clone();
    first[..AAC_DELAY].fill([1., 1.]);
    first[CUT - 1] = [0.25, 0.5];
    first[CUT] = [0.75, 0.25];
    second[0] = [0.5, 0.25];
    second[128] = [0.25, 0.5];
    for edited in [false, true] {
        let mut stream = Vec::new();
        append(&mut stream, &first, edited);
        append(&mut stream, &second, edited);
        stream[2 * CUT - 1] = [1., 0.];
        let (counts, energy) = capture.measure(&stream, saved);
        assert_eq!(counts, [saved - 4, 1, 1, 2]);
        assert_eq!(
            &energy[0][2..],
            if edited { &[0., 0.] } else { &[0.0625, 0.25] }
        );
        assert_eq!(energy[1], [0.25, 0.25, 0.0625, 0.25]);
        assert_eq!(
            energy[2],
            [0.25, 0.25, if edited { 0.25 } else { 0.5625 }, 0.0625]
        );
        assert_eq!(
            energy[3],
            if edited {
                [0., 0., 1.0625, 0.25]
            } else {
                [0., 0., 1.25, 0.0625]
            }
        );
    }
}
