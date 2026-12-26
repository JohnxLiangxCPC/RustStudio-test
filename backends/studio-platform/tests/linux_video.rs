#![cfg(all(target_os = "linux", feature = "linux-pipewire"))]

//! Run a private daemon with a generated video pattern and no device monitor.
//! The fixture acts as the session manager by connecting only the test ports.
use std::{
    os::{fd::AsFd, unix::net::UnixStream},
    path::Path,
    process::{Child, Command},
    thread,
    time::{Duration, Instant},
};
use studio_platform::Yuv420Layout;
use studio_platform::linux::{
    Selection,
    video::{
        SoftwareFeed, SoftwareFrame, first_frame, first_software_frame, measure_software,
        with_profile_feed, with_software_feed, with_timed_layout_feed,
    },
};

struct Daemon(Child);
impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn command(runtime: &Path, program: &str) -> Command {
    let mut command = Command::new("timeout");
    command
        .args(["2s", program])
        .env("PIPEWIRE_RUNTIME_DIR", runtime)
        .env("XDG_RUNTIME_DIR", runtime)
        .env("PIPEWIRE_REMOTE", "pipewire-0");
    command
}

fn link(runtime: &Path) {
    link_new(runtime, None);
}

fn link_new(runtime: &Path, linked: Option<&str>) -> String {
    let start = Instant::now();
    loop {
        let ports = command(runtime, "pw-link")
            .args(["-I", "-i"])
            .output()
            .unwrap();
        let inputs = String::from_utf8_lossy(&ports.stdout);
        if let Some(input) = inputs
            .lines()
            .filter_map(|line| {
                let mut fields = line.split_whitespace();
                let id = fields.next()?;
                (fields.next()?.starts_with("ruststudio-probe:") && Some(id) != linked)
                    .then_some(id)
            })
            .next()
        {
            let ports = command(runtime, "pw-link").arg("-o").output().unwrap();
            let outputs = String::from_utf8_lossy(&ports.stdout);
            let output = outputs
                .lines()
                .map(str::trim)
                .find(|s| s.starts_with("studio-mock:"))
                .unwrap();
            assert!(
                command(runtime, "pw-link")
                    .args([output, input])
                    .status()
                    .unwrap()
                    .success()
            );
            return input.to_owned();
        }
        assert!(
            start.elapsed() < Duration::from_secs(4),
            "no probe input port: {inputs}"
        );
        thread::sleep(Duration::from_millis(30));
    }
}

fn next_picture(feed: &SoftwareFeed) -> std::io::Result<std::sync::Arc<SoftwareFrame>> {
    let start = Instant::now();
    loop {
        if let Some(image) = feed.try_next()? {
            return Ok(image);
        }
        assert!(start.elapsed() < Duration::from_secs(5));
        thread::sleep(Duration::from_millis(5));
    }
}

#[test]
#[ignore = "requires pipewire, pw-link, pw-dump and the SPA videotestsrc module"]
fn generated_pattern() {
    let dir = tempfile::tempdir().unwrap();
    let runtime = dir.path();
    let mut daemon = Daemon(
        Command::new("pipewire")
            .args(["-c", "test-pattern.conf"])
            .env(
                "PIPEWIRE_CONFIG_DIR",
                concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures"),
            )
            .env("PIPEWIRE_RUNTIME_DIR", runtime)
            .env("XDG_RUNTIME_DIR", runtime)
            .spawn()
            .unwrap(),
    );
    let start = Instant::now();
    let path = runtime.join("pipewire-0");
    while !path.exists() {
        assert!(daemon.0.try_wait().unwrap().is_none() && start.elapsed() < Duration::from_secs(3));
        thread::sleep(Duration::from_millis(20));
    }
    let dump = command(runtime, "pw-dump").output().unwrap();
    assert!(dump.status.success());
    let objects: Vec<serde_json::Value> = serde_json::from_slice(&dump.stdout).unwrap();
    let source = objects
        .iter()
        .find(|v| v["info"]["props"]["node.name"] == "studio-mock")
        .unwrap();
    let node = u32::try_from(source["id"].as_u64().unwrap()).unwrap();
    let serial = source["info"]["props"]["object.serial"].as_u64().unwrap();
    for serial in [Some(serial), None] {
        let selection = Selection {
            node,
            serial,
            logical_size: Some((1, 1)),
        };
        let remote = UnixStream::connect(&path).unwrap();
        let frame = thread::scope(|scope| {
            scope.spawn(|| link(runtime));
            first_frame(&selection, remote.as_fd()).unwrap()
        });
        eprintln!("{frame:?}");
        assert!(frame.width > 1 && frame.height > 1);
        assert!(frame.stride >= frame.width * 3);
        let pts = frame.timing.unwrap().pts.unwrap();
        assert_eq!(pts.ticks_per_second.get(), 1_000_000_000);
    }

    let selection = Selection {
        node,
        serial: Some(serial),
        logical_size: None,
    };
    let remote = UnixStream::connect(&path).unwrap();
    let converted = thread::scope(|scope| {
        scope.spawn(|| link(runtime));
        first_software_frame(&selection, remote.as_fd()).unwrap()
    });
    drop(remote);
    eprintln!("NV12 conversion {:?}", converted.conversion);
    assert!(converted.source.timing.unwrap().pts.is_some());
    assert_eq!(converted.nv12().unwrap().len(), 1280 * 720 * 3 / 2);
    let (y, uv) = converted.nv12().unwrap().split_at(1280 * 720);
    assert!(y.iter().all(|v| (16..=235).contains(v)));
    assert!(uv.iter().all(|v| (16..=240).contains(v)));
    assert!(y.iter().any(|&v| v > 100));
    assert!(uv.iter().any(|&v| v != 128));
    if converted.source.width * 3 == converted.source.height * 4 {
        for (plane, black) in [(y, 16), (uv, 128)] {
            for row in plane.as_chunks::<1280>().0 {
                assert!(row[..160].iter().chain(&row[1120..]).all(|&v| v == black));
            }
        }
    }

    let seconds = std::env::var("STUDIO_PATTERN_SECONDS")
        .unwrap_or_else(|_| "1".into())
        .parse()
        .unwrap();
    let remote = UnixStream::connect(&path).unwrap();
    let report = thread::scope(|scope| {
        scope.spawn(|| link(runtime));
        measure_software(&selection, remote.as_fd(), seconds).unwrap()
    });
    drop(remote);
    eprintln!("{report:?}");
    assert!(report.frames > 1);
    assert!(report.elapsed >= Duration::from_secs(u64::from(seconds.get())));
    assert_eq!(report.missing_pts, 0);
    assert_eq!(report.non_increasing_pts, 0);
    let stats = report.conversion;
    assert!(stats.wall_total >= stats.wall_max);
    assert!(stats.cpu_total >= stats.cpu_max);
    assert!(stats.cpu_max >= stats.cpu_at_wall_max);
    assert!(stats.cpu_total > std::time::Duration::ZERO);
    assert!(stats.over_30fps_budget <= report.frames);

    // Keep the source running at its default mode. The second stream must
    // accept the pinned dimensions even when requesting Full HD first.
    let remote = UnixStream::connect(&path).unwrap();
    thread::scope(|scope| {
        let link = scope.spawn(|| link_new(runtime, None));
        with_software_feed(&selection, remote.as_fd(), |feed| {
            let port = link.join().unwrap();
            let pinned = next_picture(feed)?;
            // Keep native source dimensions for 720p30. The private pattern
            // is smaller, so only the source buffer preference should change.
            assert_eq!((pinned.source.width, pinned.source.height), (320, 240));
            let _next = next_picture(feed)?;
            assert_eq!(feed.stats()?.peak_receipt_gap.unwrap().previous_buffers, 3);
            let second = UnixStream::connect(&path)?;
            thread::scope(|scope| {
                scope.spawn(|| link_new(runtime, Some(&port)));
                with_profile_feed(
                    &selection,
                    second.as_fd(),
                    studio_media::codec::RecordingProfile::FullHd30,
                    |feed| {
                        let scaled = next_picture(feed)?;
                        assert_eq!(scaled.source.width, pinned.source.width);
                        assert_eq!(scaled.source.height, pinned.source.height);
                        assert_eq!(scaled.nv12().unwrap().len(), 1920 * 1080 * 3 / 2);
                        Ok(())
                    },
                )
            })
        })
        .unwrap();
    });
    drop(remote);

    // This isolated source accepts six buffers. A compositor with a fixed
    // pool is free to choose a different count through the fallback offer.
    let remote = UnixStream::connect(&path).unwrap();
    thread::scope(|scope| {
        scope.spawn(|| link(runtime));
        with_timed_layout_feed(
            &selection,
            remote.as_fd(),
            studio_media::codec::RecordingMode::Hd60,
            Yuv420Layout::I420,
            true,
            |feed| {
                let start = Instant::now();
                let first = loop {
                    let cutoff = Instant::now();
                    if let Some((image, time)) =
                        feed.ready_with_timing(cutoff).next().transpose()?
                    {
                        assert_eq!(time.lease.conversion, image.conversion);
                        assert!(time.cpu > Duration::ZERO);
                        assert!(time.lease.held >= image.conversion);
                        assert_eq!(
                            time.lease.held + time.lease.to_queue + time.queued,
                            cutoff - image.source.received
                        );
                        break image;
                    }
                    assert!(start.elapsed() < Duration::from_secs(5));
                    thread::sleep(Duration::from_millis(5));
                };
                assert_eq!(first.layout(), Yuv420Layout::I420);
                assert!(first.nv12().is_none());
                let (y, chroma) = first.pixels().split_at(1280 * 720);
                assert!(y.iter().all(|v| (16..=235).contains(v)));
                assert_eq!(chroma.len(), 640 * 360 * 2);
                let (u, v) = chroma.split_at(640 * 360);
                for plane in [u, v] {
                    assert!(plane.iter().all(|v| (16..=240).contains(v)));
                    assert!(plane.iter().any(|&v| v != 128));
                }
                assert_eq!((first.source.width, first.source.height), (1280, 720));
                let _second = next_picture(feed)?;
                let gap = feed.stats()?.peak_receipt_gap.unwrap();
                assert_eq!(gap.previous_buffers, 6);
                assert!(gap.previous_conversion <= gap.previous_held);
                assert!(gap.previous_held <= gap.elapsed);
                Ok(())
            },
        )
        .unwrap();
    });
    drop(remote);

    // A slow consumer holds its first image while capture overwrites the
    // bounded queue. The retained lease must still contain the same pixels.
    let remote = UnixStream::connect(&path).unwrap();
    thread::scope(|scope| {
        scope.spawn(|| link(runtime));
        with_profile_feed(
            &selection,
            remote.as_fd(),
            studio_media::codec::RecordingProfile::FullHd30,
            |feed| {
                let start = Instant::now();
                let first = next_picture(feed)?;
                // This fixture can negotiate the exact mode. Other portal sources
                // can still require a different size via the flexible offer.
                assert_eq!((first.source.width, first.source.height), (1920, 1080));
                assert_eq!(first.nv12().unwrap().len(), 1920 * 1080 * 3 / 2);
                let pixels = first.nv12().unwrap().to_vec();
                while feed.dropped()? == 0 {
                    assert!(start.elapsed() < Duration::from_secs(8));
                    thread::sleep(Duration::from_millis(10));
                }
                let stats = feed.stats()?;
                assert!(stats.frames >= stats.dropped + 4);
                assert!(stats.elapsed > Duration::ZERO);
                assert!(stats.conversion.cpu_total > Duration::ZERO);
                assert!(
                    stats.p95_upper > Duration::ZERO
                        && stats.p95_upper <= stats.conversion.wall_max
                );
                assert_eq!(stats.source.unwrap().width, 1920);
                let next = feed.try_next()?.unwrap();
                assert_eq!(pixels, first.nv12().unwrap());
                assert_ne!(
                    first.nv12().unwrap().as_ptr(),
                    next.nv12().unwrap().as_ptr()
                );
                assert!(
                    next.source.timing.unwrap().pts.unwrap().ticks
                        > first.source.timing.unwrap().pts.unwrap().ticks
                );
                Ok(())
            },
        )
        .unwrap();
    });
    drop(remote);

    let remote = UnixStream::connect(&path).unwrap();
    let start = Instant::now();
    let cancelled = with_software_feed(&selection, remote.as_fd(), |_| {
        Err::<(), _>(std::io::Error::other("cancelled by consumer"))
    });
    assert_eq!(cancelled.unwrap_err().to_string(), "cancelled by consumer");
    assert!(start.elapsed() < Duration::from_secs(2));
    drop(remote);

    // No session manager links this final request. A valid socket and a
    // successful connection alone must never report a frame.
    let remote = UnixStream::connect(path).unwrap();
    let error = first_frame(&selection, remote.as_fd()).unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
}
