"""Temporary TLS server identity and local handshake controls for native probes."""
import ssl
import subprocess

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


def server_context(root, version):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = version
    ctx.num_tickets = 0
    ctx.load_cert_chain(root/"server.pem", root/"server.key")
    names = []
    ctx.sni_callback = lambda sock, name, context: names.append(name)
    return ctx, names
