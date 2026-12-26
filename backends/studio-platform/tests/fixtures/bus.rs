//! One private session per test case, including when PID 1 does not reap orphans.
use std::{
    io::{BufRead, BufReader},
    os::{fd::OwnedFd, unix::net::UnixStream},
    process::{Child, Command},
    time::Duration,
};

struct Bus(Child);

impl Drop for Bus {
    fn drop(&mut self) {
        let _ = self.0.kill();
        self.0.wait().expect("reap private D-Bus");
    }
}

pub fn run(test: &str, key: &str, case: &str, timeout: &str) {
    // A short private path fits sockaddr_un and is removed even after SIGKILL.
    let dir = tempfile::tempdir_in("/tmp").unwrap();
    let address = format!("unix:path={}/bus", dir.path().display());
    let (ready, writer) = UnixStream::pair().unwrap();
    ready
        .set_read_timeout(Some(Duration::from_secs(3)))
        .unwrap();
    let _bus = Bus(Command::new("dbus-daemon")
        .args(["--session", "--nofork", "--nopidfile", "--print-address=1"])
        .arg(format!("--address={address}"))
        .stdout(OwnedFd::from(writer))
        .spawn()
        .expect("start private D-Bus"));
    // Wait for the daemon to listen before launching the test client.
    let mut line = String::new();
    BufReader::new(ready)
        .read_line(&mut line)
        .expect("read private D-Bus startup address within three seconds");
    assert!(line.starts_with(&address), "private D-Bus startup failed");
    let output = Command::new("timeout")
        .arg(timeout)
        .arg(std::env::current_exe().unwrap())
        .args(["--exact", test, "--nocapture"])
        .env_remove("DBUS_STARTER_ADDRESS")
        .env_remove("DBUS_STARTER_BUS_TYPE")
        .env_remove("DBUS_SESSION_BUS_PID")
        .env_remove("DBUS_SESSION_BUS_WINDOWID")
        .env("DBUS_SESSION_BUS_ADDRESS", address)
        .env(key, case)
        .output()
        .expect("launch isolated portal test with timeout");
    assert!(
        output.status.success(),
        "{case}: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}
