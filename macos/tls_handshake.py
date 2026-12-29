"""Check macOS Network.framework and Security.framework against a temporary local server."""
import json
from pathlib import Path
import platform
import socket
import ssl
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tls_fixture import HOST, certificates, server_context


def exchange(root, version, host, trust, expected):
    ctx, names = server_context(root, version)
    received = bytearray()
    with socket.socket() as listener:
        listener.settimeout(10)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = str(listener.getsockname()[1])
        with subprocess.Popen(["./probe", port, host, trust], cwd=root,
                              stdout=subprocess.PIPE, text=True) as proc:
            sock, _ = listener.accept()
            with sock:
                sock.settimeout(10)
                try:
                    with ctx.wrap_socket(sock, server_side=True) as tls:
                        while chunk := tls.recv(1024):
                            received.extend(chunk)
                except (ssl.SSLError, ConnectionResetError):
                    if expected == "verified":
                        raise
            outcome = proc.communicate(timeout=10)[0].strip()
    accepted = expected == "verified"
    if (names != [host] or proc.returncode != (0 if accepted else 2) or outcome != expected
            or received != (b"studio-test" if accepted else b"")):
        raise ValueError(f"unexpected handshake for {version.name} {expected}: {proc.returncode} {outcome} {names}")
    return dict(protocol=version.name, sni=names[0], trust=trust, result=outcome, application_bytes=len(received))


def measure():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        source = Path(__file__).resolve().with_name("tls_client_probe.swift")
        subprocess.run(["xcrun", "swiftc", "-swift-version", "5", source, "-o", "probe"],
                       cwd=root, timeout=120, check=True)
        certificates(root)
        (root/"ca.der").write_bytes(ssl.PEM_cert_to_DER_cert((root/"ca.pem").read_text()))
        trials = [exchange(root, version, *case)
                  for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3)
                  for case in ((HOST, "temporary", "verified"),
                               ("other.example.test", "temporary", "hostname-mismatch"),
                               (HOST, "system", "chain-incomplete"))]
    return dict(os=platform.mac_ver()[0], machine=platform.machine(), server=ssl.OPENSSL_VERSION, trials=trials)


if __name__ == "__main__":
    print(json.dumps(measure(), sort_keys=True))
