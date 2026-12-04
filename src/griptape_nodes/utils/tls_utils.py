import ssl
from urllib.parse import urlsplit

import httpx2


def websocket_ssl_context(url: str) -> ssl.SSLContext | None:
    """Return the TLS context a WebSocket connection to ``url`` should verify with.

    The context is the one ``httpx2`` builds for the engine's HTTPS requests, so both kinds of
    connection trust the same certificates: the operating system's store (the macOS Keychain, the
    Windows store, the Linux system bundle) by default, or ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` when
    set. Left to itself, ``websockets`` builds ``ssl.create_default_context()``, which on macOS
    reads OpenSSL's default paths rather than the Keychain, so a CA installed there for a
    TLS-inspecting proxy is not trusted.

    Args:
        url: The ``ws://`` or ``wss://`` URL being connected to.

    Returns:
        The context for a ``wss://`` URL, or None for a ``ws://`` URL, which ``websockets``
        refuses an ``ssl`` argument for.
    """
    if urlsplit(url).scheme.lower() != "wss":
        return None

    return httpx2.create_ssl_context()
