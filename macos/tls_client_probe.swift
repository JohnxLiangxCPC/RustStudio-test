// Test-only Network.framework client. The TCP peer is always on loopback.
import Foundation
import Network
import Security

let arguments = CommandLine.arguments
guard arguments.count == 4, let port = NWEndpoint.Port(arguments[1]) else { exit(1) }
let host = arguments[2]
let temporaryRoot = arguments[3] == "temporary"
let queue = DispatchQueue(label: "tls-check")
let options = NWProtocolTLS.Options()
sec_protocol_options_set_tls_server_name(options.securityProtocolOptions, host)
var rejection: CFIndex?
sec_protocol_options_set_verify_block(options.securityProtocolOptions, { _, peer, complete in
    let trust = sec_trust_copy_ref(peer).takeRetainedValue()
    let policy = SecPolicyCreateSSL(true, host as CFString)
    guard SecTrustSetPolicies(trust, policy) == errSecSuccess,
          SecTrustSetNetworkFetchAllowed(trust, false) == errSecSuccess else { exit(1) }
    if temporaryRoot {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: "ca.der")),
              let root = SecCertificateCreateWithData(nil, data as CFData),
              SecTrustSetAnchorCertificates(trust, [root] as CFArray) == errSecSuccess,
              SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess else { exit(1) }
    }
    var error: CFError?
    let verified = SecTrustEvaluateWithError(trust, &error)
    if !verified, let failure = error {
        rejection = CFErrorGetCode(failure)
    }
    complete(verified)
}, queue)
let connection = NWConnection(host: "127.0.0.1", port: port,
                              using: NWParameters(tls: options, tcp: NWProtocolTCP.Options()))
connection.stateUpdateHandler = { state in
    switch state {
    case .ready:
        guard rejection == nil else { exit(1) }
        connection.send(content: Data("studio-test".utf8), completion: .contentProcessed { error in
            guard error == nil else { exit(1) }
            print("verified")
            exit(0)
        })
    case .failed, .waiting:
        guard let status = rejection else { exit(1) }
        switch OSStatus(status) {
        case errSecHostNameMismatch: print("hostname-mismatch")
        case errSecCreateChainFailed: print("chain-incomplete")
        default: print("unexpected trust error \(status)")
        }
        exit(2)
    default:
        break
    }
}
queue.asyncAfter(deadline: .now() + 8) { exit(1) }
connection.start(queue: queue)
dispatchMain()
