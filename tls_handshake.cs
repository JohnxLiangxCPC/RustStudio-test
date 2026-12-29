// Standalone Schannel interoperability check. No root is installed in Windows.
using System.Diagnostics;
using System.Net;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;

if (!OperatingSystem.IsWindows()) throw new PlatformNotSupportedException();
const string host = "publish.example.test";
var now = DateTimeOffset.UtcNow;
using var caKey = RSA.Create(2048);
var issuer = new CertificateRequest("CN=Temporary test root", caKey, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
issuer.CertificateExtensions.Add(new X509BasicConstraintsExtension(true, false, 0, true));
issuer.CertificateExtensions.Add(new X509KeyUsageExtension(X509KeyUsageFlags.KeyCertSign, true));
using var ca = issuer.CreateSelfSigned(now.AddHours(-1), now.AddDays(1));
using var root = new X509Certificate2(ca.RawData);
using var leafKey = RSA.Create(2048);
var leaf = new CertificateRequest("CN=Test endpoint", leafKey, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
var names = new SubjectAlternativeNameBuilder();
names.AddDnsName(host);
leaf.CertificateExtensions.Add(names.Build());
leaf.CertificateExtensions.Add(new X509BasicConstraintsExtension(false, false, 0, true));
leaf.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(new OidCollection { new Oid("1.3.6.1.5.5.7.3.1") }, true));
using var signed = leaf.Create(ca, now.AddMinutes(-1), now.AddHours(1), RandomNumberGenerator.GetBytes(16));
using var privateLeaf = signed.CopyWithPrivateKey(leafKey);
// Schannel needs a key container. Dispose the temporary import after the six tests.
using var server = new X509Certificate2(privateLeaf.Export(X509ContentType.Pfx));
var trials = new List<object>();
foreach (var protocol in new[] { SslProtocols.Tls12, SslProtocols.Tls13 })
{
    await Exchange(protocol, host, true, SslPolicyErrors.None);
    await Exchange(protocol, "other.example.test", true, SslPolicyErrors.RemoteCertificateNameMismatch);
    await Exchange(protocol, host, false, SslPolicyErrors.RemoteCertificateChainErrors);
}
var version = FileVersionInfo.GetVersionInfo(Path.Combine(Environment.SystemDirectory, "schannel.dll"));
Console.WriteLine(JsonSerializer.Serialize(new {
    os = Environment.OSVersion.Version.ToString(), runtime = Environment.Version.ToString(),
    schannel = version.FileVersion, trials
}));

async Task Exchange(SslProtocols protocol, string hostname, bool useRoot, SslPolicyErrors expected)
{
    using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
    var token = timeout.Token;
    using var listener = new TcpListener(IPAddress.Loopback, 0);
    listener.Start(1);
    using var client = new TcpClient(AddressFamily.InterNetwork);
    await client.ConnectAsync((IPEndPoint)listener.LocalEndpoint, token);
    using var peer = await listener.AcceptTcpClientAsync(token);
    listener.Stop();
    if (!Equals(client.Client.LocalEndPoint, peer.Client.RemoteEndPoint))
        throw new InvalidOperationException("Unexpected loopback peer");

    string? sni = null;
    byte[] marker = "studio-test"u8.ToArray();
    var received = new MemoryStream();
    async Task Serve()
    {
        using var stream = new SslStream(peer.GetStream());
        try
        {
            await stream.AuthenticateAsServerAsync(new SslServerAuthenticationOptions {
                EnabledSslProtocols = protocol,
                AllowTlsResume = false,
                ServerCertificateSelectionCallback = (_, name) => { sni = name; return server; }
            }, token);
            if (stream.SslProtocol != protocol) throw new InvalidOperationException("Wrong server protocol");
            await stream.CopyToAsync(received, token);
        }
        catch (Exception ex) when (expected != SslPolicyErrors.None && ex is AuthenticationException or IOException)
        {
            // The client aborts the handshake on an untrusted certificate.
        }
    }
    var response = Serve();
    var policy = new X509ChainPolicy { DisableCertificateDownloads = true, RevocationMode = X509RevocationMode.NoCheck };
    if (useRoot)
    {
        policy.TrustMode = X509ChainTrustMode.CustomRootTrust;
        policy.CustomTrustStore.Add(root);
    }
    SslPolicyErrors? observed = null;
    var rejected = false;
    using (var stream = new SslStream(client.GetStream()))
    {
        try
        {
            await stream.AuthenticateAsClientAsync(new SslClientAuthenticationOptions {
                TargetHost = hostname, EnabledSslProtocols = protocol,
                AllowTlsResume = false, CertificateChainPolicy = policy,
                RemoteCertificateValidationCallback = (_, cert, _, errors) => {
                    observed = errors;
                    return cert is not null && errors == SslPolicyErrors.None;
                }
            }, token);
            if (expected != SslPolicyErrors.None || stream.SslProtocol != protocol)
                throw new InvalidOperationException("Unexpected client handshake");
            await stream.WriteAsync(marker, token);
            await stream.ShutdownAsync();
        }
        catch (AuthenticationException) when (expected != SslPolicyErrors.None)
        {
            rejected = true;
        }
    }
    await response;
    if (sni != hostname || observed != expected || rejected != (expected != SslPolicyErrors.None)
        || !received.ToArray().SequenceEqual(rejected ? Array.Empty<byte>() : marker))
        throw new InvalidOperationException($"Unexpected handshake for {protocol} {hostname}: {observed}, {sni}, {received.Length}");
    trials.Add(new { protocol = protocol.ToString(), sni, trust = useRoot ? "temporary" : "system",
                     result = expected.ToString(), application_bytes = received.Length });
}
