"""Exercise the Debian GnuTLS candidate on local socket pairs with temporary trust."""
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile

from tls_inventory import inventory

HOST = "publish.example.test"


def certificates(root):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=root, check=True, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc"]
    openssl("req", "-new", "-x509", *key, "-days", "1", "-subj", "/CN=Temporary test root",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
            "-keyout", "ca.key", "-out", "ca.pem")
    openssl("req", "-new", *key, "-subj", "/CN=Test endpoint",
            "-keyout", "server.key", "-out", "server.csr")
    (root/"extensions").write_text("basicConstraints=critical,CA:FALSE\n"
                                   "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:"+HOST+"\n")
    openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-days", "1", "-extfile", "extensions", "-out", "server.pem")


def exchange(root, version, host, trust, expected):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = version
    ctx.num_tickets = 0
    ctx.load_cert_chain(root/"server.pem", root/"server.key")
    names = []
    ctx.sni_callback = lambda sock, name, context: names.append(name)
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
