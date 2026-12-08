"""Redaction helpers for diagnostics that leave the process.

``/readyz`` is unauthenticated by design (load balancers and orchestrators call
it), so whatever it returns is public to anyone who can reach the port. Two
classes of value must therefore never appear in a readiness body:

* **credentials** - driver errors can embed a DSN or a password,
* **internal topology** - driver errors routinely include the resolved host and
  port (``Error while reading from 10.20.30.41:6379``), which describes the
  private network to an anonymous caller.

The probe detail is still useful for an operator, so known-safe wording is
preserved and everything else is reduced to an IPv4/host mask. Full detail stays
available in the structured server log via the exception.
"""

from __future__ import annotations

import ipaddress
import re

#: Replacement token used wherever an address or credential is masked.
MASK = "<redacted>"

#: Scheme credentials in a driver message. Covers both ``user:pass@`` and the
#: Redis-style ``:pass@`` where the username is empty.
_DSN_CREDENTIALS = re.compile(r"://[^/\s:@]*:[^/\s@]+@")

#: Anything explicitly labelled as a password/secret in a message.
_SECRET_LABEL = re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\b\s*[=:]\s*\S+")

#: IPv4 with an optional ``:port`` (optionally written as a tuple, e.g. ('1.2.3.4', 5432)).
_IPV4_PORT = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")

#: Redis-style ``host:port`` where the host is not an IP literal.
_HOST_PORT = re.compile(r"\b(?P<host>[A-Za-z0-9_.-]+):(?P<port>\d{2,5})\b")

#: Hosts that are not sensitive topology and read better unmasked.
_SAFE_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})  # noqa: S104 - literal, not a bind

#: Ports that carry no information: the standard PostgreSQL and Redis ports are
#: already public knowledge from Part C1. Anything else (a dynamic/ephemeral
#: port, or a non-default service port) describes the private deployment.
_WELL_KNOWN_PORTS = frozenset({5432, 6379})

#: Hard cut-off so a pathological message cannot bloat a response.
MAX_DETAIL_LENGTH = 300


def redact_diagnostic(message: str, *, max_length: int = MAX_DETAIL_LENGTH) -> str:
    """Return ``message`` with credentials and internal topology masked.

    Deterministic and allocation-cheap: this runs on the readiness path, which
    must stay fast and must not raise.
    """
    if not message:
        return ""

    text = message.strip()
    text = _DSN_CREDENTIALS.sub(f"://{MASK}:{MASK}@", text)
    text = _SECRET_LABEL.sub(lambda m: f"{m.group(1)}={MASK}", text)
    text = _IPV4_PORT.sub(_mask_ipv4, text)
    text = _HOST_PORT.sub(_mask_host_port, text)

    first_line = text.splitlines()[0] if text else ""
    return first_line[:max_length]


def _mask_ipv4(match: re.Match[str]) -> str:
    """Keep loopback on a well-known port readable, mask everything else.

    ``127.0.0.1:5432`` says nothing an attacker does not already know, but a
    loopback address on a dynamic port still discloses the deployment, and any
    private/VPC address is real topology.
    """
    literal = match.group(0)
    address, _, port = literal.partition(":")
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return MASK
    is_local = parsed.is_loopback or parsed.is_unspecified
    port_is_public = not port or (port.isdigit() and int(port) in _WELL_KNOWN_PORTS)
    if is_local and port_is_public:
        return literal
    return MASK


def _mask_host_port(match: re.Match[str]) -> str:
    """Mask ``host:port`` pairs unless both the host and the port are unremarkable."""
    host = match.group("host")
    port = match.group("port")
    port_is_public = port.isdigit() and int(port) in _WELL_KNOWN_PORTS
    if host.lower() in _SAFE_HOSTS and port_is_public:
        return match.group(0)
    # Leave bare version strings or times such as ``6.2.14``/``12:00`` alone by
    # requiring the host part to contain a letter or a dot.
    if not (any(char.isalpha() for char in host) or "." in host):
        return match.group(0)
    return f"{MASK}:{MASK}"
