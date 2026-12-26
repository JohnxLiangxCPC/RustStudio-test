//! A one-second synthetic pattern. No device access or live capture.
use std::{
    io::{self, Write},
    path::Path,
};
use studio_recorder::RecordingProfile;

pub(super) const FRAMES: u32 = 30;
const LIMIT: usize = 16 * 1024 * 1024;

fn generate(
    profile: RecordingProfile,
    output: &mut impl Write,
    mut encode: impl FnMut(&[u8], bool) -> io::Result<Vec<u8>>,
) -> io::Result<usize> {
    let mut total = 0;
    for_each_frame(profile, |_, nv12, force| {
        let picture = encode(nv12, force)?;
        if picture.is_empty() || picture.len() > LIMIT - total {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid H.264 diagnostic output size.",
            ));
        }
        output.write_all(&picture)?;
        total += picture.len();
        Ok(())
    })?;
    Ok(total)
}

pub(super) fn for_each_frame(
    profile: RecordingProfile,
    mut visit: impl FnMut(u32, &[u8], bool) -> io::Result<()>,
) -> io::Result<()> {
    let mut nv12 = vec![0; profile.nv12_bytes()];
    let pixels = profile.width() * profile.height();
    // Distinct U and V values expose an accidental NV21 interpretation.
    nv12[pixels..].as_chunks_mut::<2>().0.fill([88, 168]);
    for index in 0..FRAMES {
        nv12[..pixels].fill(32 + 6 * index as u8);
        visit(index, &nv12, index % 15 == 0)?;
    }
    Ok(())
}

fn publish<T>(
    path: &Path,
    trial: impl FnOnce(&mut std::fs::File) -> io::Result<T>,
) -> io::Result<T> {
    if path.try_exists()? {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "H.264 output already exists.",
        ));
    }
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut file = tempfile::NamedTempFile::new_in(parent)?;
    let report = trial(file.as_file_mut())?;
    file.as_file().sync_all()?;
    file.persist_noclobber(path).map_err(|e| e.error)?;
    Ok(report)
}

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub fn run(path: &Path, profile: RecordingProfile, require_hardware: bool) -> io::Result<()> {
    use studio_platform::macos::h264::H264Encoder;
    let (hardware, bytes) = publish(path, |file| {
        let mut encoder = H264Encoder::new(profile, require_hardware)?;
        let hardware = encoder.hardware();
        let bytes = generate(profile, file, |data, force| encoder.encode(data, force))?;
        if encoder.finish()? != FRAMES {
            return Err(io::Error::other("Incomplete H.264 drain."));
        }
        Ok((hardware, bytes))
    })?;
    println!(
        "VideoToolbox H.264 {} Annex B, hardware={hardware} frames={FRAMES} bytes={bytes}",
        profile.name()
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn both_profiles_generate_ordered_nv12_with_two_access_points() {
        for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
            let mut index = 0;
            let mut output = vec![];
            let bytes = generate(profile, &mut output, |data, force| {
                assert_eq!(data.len(), profile.nv12_bytes());
                let offset = profile.width() * profile.height();
                assert_eq!(data[0], 32 + 6 * index);
                assert_eq!(data[offset - 1], 32 + 6 * index);
                assert_eq!(&data[offset..offset + 2], &[88, 168]);
                assert_eq!(&data[data.len() - 2..], &[88, 168]);
                assert_eq!(force, matches!(index, 0 | 15));
                index += 1;
                Ok(vec![index])
            })
            .unwrap();
            assert_eq!(bytes, 30);
            assert_eq!(output, (1..=30).collect::<Vec<_>>());
        }
    }

    #[test]
    fn empty_oversized_or_failed_output_never_publishes() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("out.h264");
        for n in [0, LIMIT] {
            let mut calls = 0;
            assert!(
                publish(&path, |file| generate(
                    RecordingProfile::Hd30,
                    file,
                    |_, _| {
                        calls += 1;
                        Ok(vec![0; if calls == 1 { 1 } else { n }])
                    }
                ))
                .is_err()
            );
            assert_eq!(calls, 2);
        }
        assert!(
            publish(&path, |file| {
                file.write_all(b"partial")?;
                Err::<(), _>(io::Error::other("drain failed"))
            })
            .is_err()
        );
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 0);
    }

    #[test]
    fn concurrent_creator_and_existing_output_are_preserved() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("out.h264");
        assert!(
            publish(&path, |file| {
                file.write_all(b"trial")?;
                fs::write(&path, b"concurrent")
            })
            .is_err()
        );
        assert!(publish::<()>(&path, |_| panic!("unexpected encoding")).is_err());
        assert_eq!(fs::read(&path).unwrap(), b"concurrent");
        let new = dir.path().join("ok.h264");
        publish(&new, |file| file.write_all(b"done")).unwrap();
        assert_eq!(fs::read(&new).unwrap(), b"done");
    }
}
