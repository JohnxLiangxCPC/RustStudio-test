//! Convert encoder Annex B access units to four-byte-length AVC samples.
//! One stream keeps one configuration until the owning job restarts.

use std::io;

#[derive(Default)]
pub struct AvcStream {
    sps: Option<Vec<u8>>,
    pps: Option<Vec<u8>>,
}

/// Coded-picture metadata without a repackaged AVC sample.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PictureInfo {
    pub idr: bool,
    pub slices: usize,
}

pub struct AccessUnit {
    pub bytes: Vec<u8>,
    pub idr: bool,
    /// Coded picture slices only, excluding SEI and parameter sets.
    pub slices: usize,
}

fn invalid(reason: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

fn parameter(slot: &mut Option<Vec<u8>>, nal: &[u8], minimum: usize) -> io::Result<()> {
    if !(minimum..=u16::MAX as usize).contains(&nal.len()) {
        return Err(invalid("invalid AVC parameter set length"));
    }
    match slot {
        Some(previous) if previous != nal => Err(invalid("AVC configuration changed")),
        Some(_) => Ok(()),
        None => {
            *slot = Some(nal.to_vec());
            Ok(())
        }
    }
}

fn append_nal(bytes: &mut Vec<u8>, length: u32, nal: &[u8]) {
    bytes.reserve(4 + nal.len());
    bytes.extend_from_slice(&length.to_be_bytes());
    bytes.extend_from_slice(nal);
}

impl AvcStream {
    pub fn parameters(&self) -> Option<(&[u8], &[u8])> {
        Some((self.sps.as_deref()?, self.pps.as_deref()?))
    }

    /// Accept three- or four-byte start codes. Parameter-only buffers can
    /// arrive separately from the first picture and do not advance the clock.
    pub fn convert(&mut self, data: &[u8]) -> io::Result<Option<AccessUnit>> {
        let mut bytes = Vec::new();
        let picture = self.parse(data, |length, nal| {
            append_nal(&mut bytes, length, nal);
        })?;
        Ok(picture.map(|PictureInfo { idr, slices }| AccessUnit { bytes, idr, slices }))
    }

    /// Reuse the encoder buffer for a single slice with a four-byte start
    /// code. Other layouts use the same packing rules as borrowed input.
    pub fn convert_owned(&mut self, mut data: Vec<u8>) -> io::Result<Option<AccessUnit>> {
        let mut bytes = Vec::new();
        let mut in_place = None;
        let picture = self.parse(&data, |length, nal| {
            // A three-byte prefix plus a trailing zero has the same total
            // size, but replacing its first four bytes would erase the NAL header.
            if nal.len() + 4 == data.len() && data.starts_with(&[0, 0, 0, 1]) {
                in_place = Some(length);
            } else {
                append_nal(&mut bytes, length, nal);
            }
        })?;
        Ok(picture.map(|PictureInfo { idr, slices }| {
            if let Some(length) = in_place {
                data[..4].copy_from_slice(&length.to_be_bytes());
                bytes = data;
            }
            AccessUnit { bytes, idr, slices }
        }))
    }

    /// Apply the same stream checks as conversion without building a sample.
    /// Only the first SPS and PPS need to be retained between calls.
    pub fn inspect(&mut self, data: &[u8]) -> io::Result<Option<PictureInfo>> {
        self.parse(data, |_, _| {})
    }

    fn parse(
        &mut self,
        data: &[u8],
        mut emit: impl FnMut(u32, &[u8]),
    ) -> io::Result<Option<PictureInfo>> {
        // 00 00 01 cannot overlap itself. A fourth prefix byte stays
        // with the preceding zero padding, exactly as in Annex B.
        let mut starts = memchr::memmem::find_iter(data, &[0, 0, 1]);
        let first = starts
            .next()
            .ok_or_else(|| invalid("missing Annex B start code"))?;
        if data[..first].iter().any(|&b| b != 0) {
            return Err(invalid("unexpected bytes before Annex B start code"));
        }
        let mut begin = first + 3;
        let mut picture = None;
        let mut slices = 0;
        for next in starts.chain(std::iter::once(data.len())) {
            let mut end = next;
            while end > begin && data[end - 1] == 0 {
                end -= 1;
            }
            let nal = &data[begin..end];
            begin = next + 3;
            if nal.is_empty() || nal[0] & 0x80 != 0 {
                return Err(invalid("invalid AVC NAL header"));
            }
            match nal[0] & 31 {
                7 => parameter(&mut self.sps, nal, 4)?,
                8 => parameter(&mut self.pps, nal, 2)?,
                9..=12 => continue, // access unit delimiter, end markers or filler
                kind @ (1 | 5 | 6) => {
                    if kind != 6 {
                        slices += 1;
                        let idr = kind == 5;
                        if picture.replace(idr).is_some_and(|old| old != idr) {
                            return Err(invalid("mixed IDR and non-IDR slices"));
                        }
                    }
                    let length = u32::try_from(nal.len()).map_err(|_| invalid("NAL too large"))?;
                    emit(length, nal);
                }
                _ => return Err(invalid("unsupported AVC NAL type")),
            }
        }
        Ok(picture.map(|idr| PictureInfo { idr, slices }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_parameter_sets_and_preserve_escaped_payloads() {
        let mut avc = AvcStream::default();
        let header = [0, 0, 0, 1, 0x67, 0x42, 0, 31, 0, 0, 1, 0x68, 0x80];
        assert!(avc.convert(&header).unwrap().is_none());
        assert!(avc.convert(&header).unwrap().is_none());
        let (sps, pps) = avc.parameters().unwrap();
        assert_eq!(sps, [0x67, 0x42, 0, 31]);
        assert_eq!(pps, [0x68, 0x80]);
        let frame = avc
            .convert(&[
                0, 0, 1, 9, 1, 0, 0, 0, 1, 6, 0x80, 0, 0, 1, 0x65, 0, 0, 3, 1, 0x80, 0,
            ])
            .unwrap()
            .unwrap();
        assert!(frame.idr);
        assert_eq!(frame.slices, 1);
        let pair = avc
            .convert(&[0, 0, 1, 0x41, 0x80, 0, 0, 0, 1, 0x41, 0x40])
            .unwrap()
            .unwrap();
        assert_eq!(pair.slices, 2);
        assert!(!pair.idr);
        assert_eq!(
            frame.bytes,
            [0, 0, 0, 2, 6, 0x80, 0, 0, 0, 6, 0x65, 0, 0, 3, 1, 0x80]
        );
    }

    #[test]
    fn reuse_single_slice_with_four_byte_prefix() {
        for header in [0x41, 0x65] {
            let mut input = vec![0, 0, 0, 1, header];
            input.extend_from_slice(&[0, 0, 3, 1, 0x80].repeat(100));
            let original = input.as_ptr();
            let expected = AvcStream::default().convert(&input).unwrap().unwrap();
            let frame = AvcStream::default().convert_owned(input).unwrap().unwrap();
            assert_eq!(frame.bytes.as_ptr(), original);
            assert_eq!(frame.bytes, expected.bytes);
            assert_eq!(frame.idr, header == 0x65);
            assert_eq!(frame.slices, 1);
        }
    }

    #[test]
    fn owned_input_preserves_padding_rules_metadata_and_errors() {
        let mut borrowed = AvcStream::default();
        let mut owned = AvcStream::default();
        for data in [
            &[0, 0, 0, 1, 0x67, 0x42, 0, 31, 0, 0, 1, 0x68, 0x80][..],
            &[0, 0, 1, 0x41, 0x80, 0],
            &[0, 0, 0, 1, 0x41, 0x80, 0, 0],
            &[0, 0, 0, 1, 6, 1],
            &[0, 0, 1, 6, 1, 0, 0, 0, 1, 0x65, 1, 0, 0, 1, 0x65, 2],
            &[0, 0, 1, 0x68, 1],
            &[0, 0, 1, 0x65, 1, 0, 0, 1, 0x41, 1],
            &[0, 0, 0, 1, 0x81],
            &[],
        ] {
            let unpack = |unit: Option<AccessUnit>| unit.map(|u| (u.bytes, u.idr, u.slices));
            assert_eq!(
                owned
                    .convert_owned(data.to_vec())
                    .map(unpack)
                    .map_err(|e| e.to_string()),
                borrowed
                    .convert(data)
                    .map(unpack)
                    .map_err(|e| e.to_string())
            );
            assert_eq!(owned.parameters(), borrowed.parameters());
        }
    }

    #[test]
    fn inspection_matches_conversion_without_losing_stream_state() {
        let mut checked = AvcStream::default();
        let mut stored = AvcStream::default();
        for data in [
            &[0, 0, 0, 1, 0x67, 0x42, 0, 31, 0, 0, 1, 0x68, 0x80][..],
            &[0, 0, 1, 9, 0x10, 0, 0, 1, 6, 1],
            &[0, 0, 1, 0x65, 0, 0, 3, 1, 0x80, 0, 0, 0, 1, 0x65, 0x40],
            &[0, 0, 0, 1, 0x41, 0x80, 0, 0],
            &[0, 0, 1, 0x68, 1],
            &[0, 0, 1, 0x65, 1, 0, 0, 1, 0x41, 1],
            &[0, 0, 1, 0x81],
            &[0, 0, 1],
            &[],
        ] {
            let expected = stored.convert(data).map(|unit| {
                unit.map(|u| PictureInfo {
                    idr: u.idr,
                    slices: u.slices,
                })
            });
            assert_eq!(
                checked.inspect(data).map_err(|e| e.to_string()),
                expected.map_err(|e| e.to_string())
            );
            assert_eq!(checked.parameters(), stored.parameters());
        }
    }

    #[test]
    fn scan_mixed_prefixes_on_every_vector_boundary() {
        for alignment in 0..64 {
            for prefix in [&[0, 0, 1][..], &[0, 0, 0, 1]] {
                let mut stream = AvcStream::default();
                let mut input = vec![0; alignment];
                input.extend_from_slice(prefix);
                let mut first = vec![0x61];
                first.extend_from_slice(&[0, 0, 3, 1, 0x80].repeat(8192));
                input.extend_from_slice(&first);
                input.extend_from_slice(&[0, 0, 0, 0, 1, 0x41, 1, 0, 0, 0]);
                let unit = stream.convert(&input).unwrap().unwrap();
                assert_eq!(unit.slices, 2);
                let n = first.len();
                assert_eq!(unit.bytes[..4], (n as u32).to_be_bytes());
                assert_eq!(&unit.bytes[4..4 + n], first);
                assert_eq!(&unit.bytes[4 + n..], &[0, 0, 0, 2, 0x41, 1]);
            }
        }
    }

    #[test]
    fn reject_truncated_mixed_and_changed_headers() {
        let mut avc = AvcStream::default();
        avc.convert(&[0, 0, 1, 0x68, 0x80]).unwrap();
        for invalid in [
            &[0, 0, 1][..],
            &[0, 0, 1, 0x67, 1],
            &[0, 0, 1, 0x68, 1],
            &[0, 0, 1, 0x41, 1, 0, 0, 1, 0x65, 1],
            &[0, 0, 0, 5, 0x65],
        ] {
            assert!(avc.convert(invalid).is_err());
        }
    }
}
