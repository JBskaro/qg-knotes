# SPDX-License-Identifier: GPL-3.0-only
"""Shared rules for service addresses and diagnostic messages."""

import ipaddress
import re
import urllib.parse

_NUMERIC = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*\.?")
_SECRET = re.compile(
    r"""(?ix)https?://[^\s"'<>]+|(?:sk-|gh[pousr]_|github_pat_)[\w-]{8,}"""
    r"""|(?:bearer\s+|(?:api[_-]?key|token|password)["']?\s*[:=]\s*["']?)[^\s"',;}]+"""
)


def redact(message: str) -> str:
    return _SECRET.sub("[…]", message)


def server(address: str) -> tuple[str, bool]:
    """Return a validated host and whether it is local. Invalid addresses are never local."""
    try:
        url = urllib.parse.urlsplit(address)
        host = (url.hostname or "").encode("idna").decode("ascii").lower()
        if url.port == 0 or url.scheme not in ("http", "https") or not host:
            return "", False
    except (ValueError, UnicodeError):
        return "", False
    if url.username is not None or re.search(r'[\x00-\x20\x7f\\"]', address) or "%" in url.netloc:
        return "", False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC.fullmatch(host) or not re.fullmatch(r"[\w.-]+", host):
            return "", False
        return host, "." not in host or host.endswith((".local", ".lan", ".home", ".localhost"))
    if ip.version == 6 and not re.fullmatch(r"\[[0-9a-f:.]+\](?::\d+)?", url.netloc.lower()):
        return "", False
    if not url.netloc.isascii() or ("[" in url.netloc) != (ip.version == 6):
        return "", False
    networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
    return host, ip.is_loopback or ip.is_link_local or any(ip in ipaddress.ip_network(net) for net in networks)
