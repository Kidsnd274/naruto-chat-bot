"""A private certificate authority trusted for one connection.

The research endpoint can be served over HTTPS with a certificate from a
private CA, such as Caddy's ``tls internal``. The owner uploads that CA's root
certificate in Settings → Research; the research client then trusts that CA,
and only that CA, for its own connection. Setting SSL_CERT_FILE instead would
replace the trusted CAs for Telegram and the model server too.

A CA certificate is public, so it can live in the settings table and its
history. Private keys are refused.
"""

from datetime import datetime, timezone
import ssl

MAX_CERTIFICATE_BYTES = 64 * 1024
PEM_MARKER = "-----BEGIN CERTIFICATE-----"


class CertificateError(ValueError):
    """A certificate was refused; the message is shown to the owner."""


def ca_context(pem: str) -> ssl.SSLContext:
    """A client context that trusts only the CA certificates in ``pem``."""
    if "PRIVATE KEY" in pem:
        raise CertificateError(
            "This is a private key. Upload the certificate authority's certificate "
            "instead (Caddy: root.crt) and keep the key on the server.")
    if PEM_MARKER not in pem:
        raise CertificateError(f"Not a PEM certificate: it should start with {PEM_MARKER}")
    try:
        context = ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise CertificateError("The certificate couldn't be read.") from None
    if not context.get_ca_certs():
        raise CertificateError(
            "This isn't a certificate authority's certificate. Upload the root that signed "
            "the server's certificate (Caddy: root.crt), not the server's own certificate.")
    return context


def describe(pem: str) -> str:
    """One line per trusted CA: its name and expiry date."""
    lines = []
    for cert in ca_context(pem).get_ca_certs():
        name = _common_name(cert) or "unnamed CA"
        expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]),
                                         timezone.utc)
        state = "expired" if expires < datetime.now(timezone.utc) else "expires"
        lines.append(f"{name}, {state} {expires:%Y-%m-%d}")
    return "; ".join(lines)


def to_pem(data: bytes) -> str:
    """An uploaded file as PEM text. A binary (DER) certificate is converted."""
    if len(data) > MAX_CERTIFICATE_BYTES:
        raise CertificateError("The file is too large for a certificate.")
    if data.lstrip().startswith(b"-----"):
        try:
            return data.decode("ascii")
        except UnicodeDecodeError:
            raise CertificateError("The certificate couldn't be read.") from None
    if not data:
        raise CertificateError("The file is empty.")
    return ssl.DER_cert_to_PEM_cert(data)


def _common_name(cert: dict) -> str:
    for rdn in cert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName":
                return value
    return ""
