// Test-only GnuTLS client. Standard input is an already connected test socket.
#include <gnutls/gnutls.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int handshake(gnutls_session_t session, gnutls_certificate_credentials_t trust,
                     const char *hostname) {
    if (gnutls_set_default_priority(session) < 0 ||
        gnutls_credentials_set(session, GNUTLS_CRD_CERTIFICATE, trust) < 0 ||
        gnutls_server_name_set(session, GNUTLS_NAME_DNS, hostname, strlen(hostname)) < 0)
        return 1;

    gnutls_session_set_verify_cert(session, hostname, 0);
    gnutls_transport_set_int(session, STDIN_FILENO);
    gnutls_handshake_set_timeout(session, 5000);
    int rc;
    do {
        rc = gnutls_handshake(session);
    } while (rc == GNUTLS_E_AGAIN || rc == GNUTLS_E_INTERRUPTED);

    if (rc == GNUTLS_E_CERTIFICATE_VERIFICATION_ERROR) {
        unsigned status = gnutls_session_get_verify_cert_status(session);
        if (status == (GNUTLS_CERT_INVALID | GNUTLS_CERT_UNEXPECTED_OWNER))
            puts("hostname-mismatch");
        else if (status == (GNUTLS_CERT_INVALID | GNUTLS_CERT_SIGNER_NOT_FOUND))
            puts("unknown-issuer");
        else
            fprintf(stderr, "Unexpected certificate status %u\n", status);
        return 2;
    }
    if (rc < 0 || gnutls_session_get_verify_cert_status(session) != 0)
        return 1;

    static const char marker[] = "studio-test";
    if (gnutls_record_send(session, marker, sizeof(marker) - 1) != (ssize_t)sizeof(marker) - 1 ||
        gnutls_bye(session, GNUTLS_SHUT_WR) < 0)
        return 1;
    puts("verified");
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 3 || gnutls_global_init() < 0)
        return 1;
    int result = 1;
    gnutls_certificate_credentials_t trust;
    if (gnutls_certificate_allocate_credentials(&trust) >= 0) {
        int loaded = strcmp(argv[2], "system") == 0
            ? gnutls_certificate_set_x509_system_trust(trust)
            : gnutls_certificate_set_x509_trust_file(trust, argv[2], GNUTLS_X509_FMT_PEM);
        gnutls_session_t session;
        if (loaded > 0 && gnutls_init(&session, GNUTLS_CLIENT) >= 0) {
            result = handshake(session, trust, argv[1]);
            gnutls_deinit(session);
        }
        gnutls_certificate_free_credentials(trust);
    }
    gnutls_global_deinit();
    return result;
}
