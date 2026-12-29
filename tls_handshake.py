"""Exercise the Debian GnuTLS candidate on local socket pairs with temporary trust."""
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile

from tls_inventory import inventory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tls_fixture import HOST, certificates, server_context


def exchange(root, version, host, trust, expected):
    ctx, names = server_context(root, version)
    received = bytearray()
    server, client = socket.socketpair()
    with server, client:
        server.settimeout(6)
        with subprocess.Popen(["./probe", host, trust], cwd=root, stdin=client,
                              stdout=subprocess.PIPE, text=True) as proc:
            client.close()
            try:
                with ctx.wrap_socket(server, server_side=True) as tls:
                    while chunk := tls.recv(1024):
                        received.extend(chunk)
            except (ssl.SSLError, ConnectionResetError):
                if expected == "verified":
                    raise
            finally:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise
            outcome = proc.stdout.read().strip()
    accepted = expected == "verified"
    if (names != [host] or proc.returncode != (0 if accepted else 2) or outcome != expected
            or received != (b"studio-test" if accepted else b"")):
        raise ValueError(f"unexpected handshake for {version.name} {expected}: {proc.returncode} {outcome}")
    return dict(protocol=version.name, sni=names[0], trust=trust, result=outcome, application_bytes=len(received))


def measure():
    info = inventory()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        source = Path(__file__).resolve().with_name("tls_client_probe.c")
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", source, "-lgnutls", "-o", "probe"],
                       cwd=root, timeout=30, check=True)
        certificates(root)
        trials = [exchange(root, version, *case)
                  for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3)
                  for case in ((HOST, "ca.pem", "verified"),
                               ("other.example.test", "ca.pem", "hostname-mismatch"),
                               (HOST, "system", "unknown-issuer"))]
    return dict(library=info["library"], sha256=info["sha256"], version=info["version"],
                package=info["packages"][info["package"]]["version"],
                server=ssl.OPENSSL_VERSION, system_trust_loaded=info["system_trust_loaded"], trials=trials)


if __name__ == "__main__":
    print(json.dumps(measure(), sort_keys=True))
