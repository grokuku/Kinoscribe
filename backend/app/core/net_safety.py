"""
Network destination safety — SSRF mitigation helpers.

These helpers prevent the server from making outbound requests to internal /
metadata addresses (loopback, RFC1918, link-local, CGNAT, cloud metadata, …).

Key idea:
  - We resolve a host (or URL) to ALL of its addresses via socket.getaddrinfo.
  - If ANY resolved address is private/unsafe, the destination is considered
    unsafe (this also mitigates basic DNS-rebinding: a rebinding host that
    resolves to a mix of public and private records is rejected).
  - Anti-DNS-rebinding at connect-time: callers should call assert_safe_destination
    again right before opening the connection (e.g. in the LLM provider request),
    so a hostname that rebinds between check and connect is caught.
"""

import ipaddress
import socket
from typing import Optional, Tuple
from urllib.parse import urlparse


# ─── Private / unsafe networks ────────────────────────────────────────────────

_UNSAFE_IPV4_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),        # "this" network
    ipaddress.ip_network("10.0.0.0/8"),       # RFC1918
    ipaddress.ip_network("100.64.0.0/10"),    # CGNAT
    ipaddress.ip_network("127.0.0.0/8"),      # loopback
    ipaddress.ip_network("169.254.0.0/16"),   # link-local (incl. cloud metadata 169.254.169.254)
    ipaddress.ip_network("172.16.0.0/12"),    # RFC1918
    ipaddress.ip_network("192.0.0.0/24"),     # IETF protocol assignments
    ipaddress.ip_network("192.0.2.0/24"),     # TEST-NET-1
    ipaddress.ip_network("192.168.0.0/16"),   # RFC1918
    ipaddress.ip_network("198.18.0.0/15"),    # benchmarking
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),      # multicast
    ipaddress.ip_network("240.0.0.0/4"),      # reserved / broadcast
]

# IPv4-mapped IPv6 (::ffff:1.2.3.4) must be checked against the embedded IPv4.
_IPV4_MAPPED_PREFIX = ipaddress.ip_network("::ffff:0:0/96")

# Known cloud-metadata hosts (hostname aliases) — rejected outright.
_METADATA_HOSTS = {
    "169.254.169.254",
    "100.100.100.200",  # Alibaba Cloud metadata
    "metadata.google.internal",
    "metadata.google.internal.",
    "instance-data",    # AWS-style aliases
    "instance-data.ec2.internal",
}


def _extract_host_port(host_or_url: str) -> Tuple[str, Optional[int]]:
    """Return (host, port) from either a bare hostname or a URL string."""
    raw = (host_or_url or "").strip()
    if not raw:
        raise ValueError("Empty host/URL provided")

    parsed = urlparse(raw)
    if parsed.scheme in ("http", "https"):
        host = parsed.hostname or ""
        port = parsed.port
    elif parsed.scheme:
        # Unsupported scheme (ftp, file, gopher, …) → refuse.
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
    else:
        # Bare host[:port] (IPv4 or bracketed IPv6) or bare IPv6 like ::1
        host = parsed.path
        port = None
        if host.startswith("["):
            # [ipv6]:port or [ipv6]
            if "]" in host:
                inner, _, rest = host.partition("]")
                host = inner[1:]
                if rest.startswith(":") and rest[1:].isdigit():
                    port = int(rest[1:])
        elif host.count(":") == 1:
            h, _, p = host.rpartition(":")
            if p.isdigit():
                host, port = h, int(p)

    if not host:
        raise ValueError(f"Could not extract a host from: {raw!r}")
    return host.rstrip("."), port


def _resolve_all(host: str, port: Optional[int]) -> list:
    """Resolve a host to all its socket addresses."""
    try:
        infos = socket.getaddrinfo(
            host,
            port or 0,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as e:
        raise ValueError(f"Could not resolve host {host!r}: {e}") from e
    except Exception as e:
        raise ValueError(f"DNS resolution failed for {host!r}: {e}") from e
    return infos


def _ip_is_unsafe(ip: str) -> bool:
    """Return True if the given IP string is on a private/unsafe network."""
    ip = ip.strip()
    if ip.lower() in _METADATA_HOSTS:
        return True

    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        # Not parseable as an IP — safest to treat as unsafe.
        return True

    # IPv4-mapped IPv6 → inspect the embedded IPv4.
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return any(addr.ipv4_mapped in net for net in _UNSAFE_IPV4_NETWORKS)

    if addr.version == 4:
        return any(addr in net for net in _UNSAFE_IPV4_NETWORKS)

    # IPv6
    if addr.is_loopback or addr.is_link_local or addr.is_multicast:
        return True
    if addr.is_private or addr.is_unique_local:  # fc00::/7 and fec0::/10
        return True
    if addr.is_unspecified:
        return True
    return False


def is_public_destination(host_or_url: str, allow_private: bool = False) -> bool:
    """Return True if the destination only resolves to public (non-internal) IPs.

    Resolves the host to every address. If ANY address is unsafe and
    allow_private is False, returns False. If resolution fails, returns False.
    """
    if allow_private:
        # Bypass entirely — used for local/NAS setups.
        return True

    host, port = _extract_host_port(host_or_url)

    if host.lower() in _METADATA_HOSTS:
        return False

    infos = _resolve_all(host, port)
    if not infos:
        return False

    for _, _, _, _, sockaddr in infos:
        ip = sockaddr[0] if isinstance(sockaddr, tuple) else str(sockaddr)
        if _ip_is_unsafe(ip):
            return False
    return True


def assert_safe_destination(host_or_url: str, allow_private: bool = False) -> str:
    """Validate a destination; raise ValueError if it is unsafe.

    Returns the normalized (host, port) — actually the host, for convenience.
    """
    host, port = _extract_host_port(host_or_url)
    if not is_public_destination(host_or_url, allow_private=allow_private):
        raise ValueError(
            f"Unsafe destination {host_or_url!r}: resolved to a private/"
            f"loopback/link-local address. If this is an internal server, set "
            f"NETWORK_ALLOW_PRIVATE=true."
        )
    return host
