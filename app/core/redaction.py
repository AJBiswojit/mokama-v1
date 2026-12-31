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
#: The host must start with a letter: a leading digit means a clock time or part
#: of an ISO timestamp (``2026-12-08T09:14:51``), which is not topology and must
#: survive redaction intact - logs are worthless without their timestamps.
_HOST_PORT = re.compile(r"\b(?P<host>[A-Za-z][A-Za-z0-9_.-]*):(?P<port>\d{2,5})\b")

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


# ===========================================================================
# Recursive redaction for structured logging (Prompt 01)
# ===========================================================================
#
# ``redact_diagnostic`` above is a *string* scrubber for a public HTTP body.
# Structured logs need a different shape of guarantee: an event dict can hold
# nested dicts, lists of dicts, query parameters, headers and exception objects,
# and a secret can sit three levels down under a key nobody looks at. The
# functions below walk the whole structure.

#: Keys whose *values* are always replaced, matched case-insensitively on the
#: key itself after stripping separators. Covers the field names that actually
#: appear in this codebase and the providers it talks to.
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "secret",
        "clientsecret",
        "appsecret",
        "otphmacsecret",
        "jwtsecrets",
        "adminjwtsecrets",
        "identityencryptionkeys",
        "provisioninguri",
        "backupcodes",
        "backupcodeshash",
        "bootstrapcredential",
        "bootstraphash",
        "totpsecretencrypted",
        "newpassword",
        "challengeid",
        "downloadurl",
        "apikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "sessionid",
        "csrftoken",
        "otp",
        "otpcode",
        "code_hash",
        "codehash",
        "captchasecret",
        "webhooksecret",
        "paymentkeysecret",
        "s3secretkey",
        "s3accesskey",
        "smsapikey",
        "dsn",
        "databaseurl",
        "redisurl",
        "credential",
        "credentials",
        "phone",
        "phonenumber",
        "mobile",
        "msisdn",
        "email",
    }
)

#: Keys that are *not* secrets but identify a person; masked rather than erased
#: so support can still correlate, per Part J privacy rules.
PII_KEYS: frozenset[str] = frozenset({"phone", "phonenumber", "mobile", "msisdn"})

#: Suffixes stripped before matching, so ``api_key``/``apiKey``/``API-KEY`` all
#: reduce to ``apikey``.
_KEY_NOISE = ("_", "-", ".", " ")

#: Repeated masking must be idempotent: a value already equal to this is left
#: alone, so double-processing an event dict does not change the output.
REDACTED = "<redacted>"

#: Log values may be longer than a public readiness detail, but still bounded.
MAX_LOG_VALUE_LENGTH = 2000

#: Depth limit. A pathological or cyclic structure must not hang the logger;
#: anything deeper is replaced wholesale.
MAX_DEPTH = 8


#: Keys whose values are masked with :func:`~app.core.security.mask_phone`
#: rather than erased - the value is useful for correlation but is PII.
def _normalise_key(key: str) -> str:
    lowered = key.strip().lower()
    for noise in _KEY_NOISE:
        lowered = lowered.replace(noise, "")
    return lowered


_PII_NORMALISED: frozenset[str] = frozenset(_normalise_key(k) for k in PII_KEYS)


#: Keys that carry the offending value inside a validation-error record.
_VALIDATION_INPUT_KEYS: frozenset[str] = frozenset({"input", "inputvalue", "ctx"})


def _is_validation_context(value: object) -> bool:
    """True when ``value`` looks like a Pydantic error/list-of-errors structure.

    Pydantic error dicts always carry ``loc``, ``msg`` and ``type``. Keys such as
    ``input`` are only stripped inside such a structure, so an ordinary payload
    that happens to use those field names is left alone.
    """
    if isinstance(value, dict):
        return "loc" in value and "msg" in value and "type" in value
    if isinstance(value, (list, tuple)):
        return any(_is_validation_context(item) for item in value)
    return False


def _is_sensitive_key(key: str) -> bool:
    normalised = _normalise_key(key)
    if normalised in SENSITIVE_KEYS:
        return True
    # Catch provider-specific variants without enumerating every possibility:
    # anything ending in "secret"/"token"/"password" is a credential by naming.
    return normalised.endswith(("secret", "token", "password", "apikey", "privatekey"))


def redact_url(url: str) -> str:
    """Strip credentials and query secrets from a URL.

    A request line in an access log is one of the most common places a secret
    escapes: ``/reset?token=...``, ``https://user:pass@host/`` or
    ``?api_key=...``. The path is preserved (it is the useful part), the
    credential-bearing components are not.
    """
    if not url:
        return url
    text = _DSN_CREDENTIALS.sub(f"://{REDACTED}:{REDACTED}@", url)
    text = _SECRET_LABEL.sub(lambda m: f"{m.group(1)}={REDACTED}", text)
    # Query parameters whose value is a credential, wherever they appear.
    text = _QUERY_SECRET.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    return text


#: ``?token=...`` / ``&api_key=...`` in a URL or query string.
_QUERY_SECRET = re.compile(
    r"(?i)([?&;](?:access_token|refresh_token|id_token|token|api_key|apikey|key|"
    r"secret|password|otp|code|signature|sig)=)[^&#\s]*"
)


#: An E.164 number inside free text, e.g. ``+919876543210``. Deliberately
#: requires the ``+`` and 10-15 digits so that it cannot swallow order ids,
#: timestamps or amounts.
_INLINE_PHONE = re.compile(r"\+\d{10,15}\b")

#: Indian mobile numbers written without a leading ``+``: ``9876543210``,
#: ``09876543210``, ``91 98765 43210``, ``+91-98765-43210``. Anchored so that a
#: longer digit run (an Aadhaar-length id, a timestamp, an amount with more
#: digits) never matches, and restricted to a leading 6-9 as allocated by TRAI.
_INDIAN_MOBILE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")


def _mask_phone_value(value: str) -> str:
    """Mask an E.164-ish phone number, leaving non-numbers untouched."""
    stripped = value.strip()
    digits = stripped.lstrip("+")
    if digits.isdigit() and 8 <= len(digits) <= 15:
        keep = 3 if stripped.startswith("+") else 1
        if len(stripped) <= keep + 2:
            return "*" * len(stripped)
        return f"{stripped[:keep]}{'*' * (len(stripped) - keep - 2)}{stripped[-2:]}"
    return value


#: ``password hunter2`` / ``token=abc`` inside prose. Mirrored in
#: ``app.core.logging`` for formatted stdlib messages; kept here so exception
#: values are scrubbed at the source rather than only at the sink.
_INLINE_LABEL = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|otp|pin|authorization)\b"
    r"(\s*[=:]\s*|\s+(?=[^\s,;]+))"
    r"[^\s,;&\"']+"
)


def _scrub_inline_labels(text: str) -> str:
    return _INLINE_LABEL.sub(lambda m: f"{m.group(1)}={REDACTED}", text)


def mask_phone_in_text(text: str) -> str:
    """Mask every E.164 number embedded in ``text``.

    Log messages routinely interpolate a number into a sentence
    (``"OTP sent to +919876543210"``), so masking only whole-value phone fields
    would leave the most common leak in place.
    """
    masked = _INLINE_PHONE.sub(lambda match: _mask_phone_value(match.group(0)), text)
    return _INDIAN_MOBILE.sub(lambda match: _mask_indian_mobile(match.group(0)), masked)


def _mask_indian_mobile(match: str) -> str:
    """Keep only the country-code marker and the last two digits of a mobile number."""
    digits = re.sub(r"\D", "", match)
    country = len(digits) == 12 and digits.startswith("91")
    return f"{'+91' if country else ''}{'*' * 8}{digits[-2:]}"


def redact_value(value: object, *, _depth: int = 0) -> object:
    """Recursively redact a structured value.

    Handles ``dict``, ``list``, ``tuple``, ``set``, strings (phone masking plus
    :func:`redact_diagnostic`-style scrubbing), and exception objects (their
    message is scrubbed, the type is preserved). Anything else is returned
    untouched, except that very deep structures are replaced wholesale.
    """
    if _depth >= MAX_DEPTH:
        return REDACTED
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            normalised_key = _normalise_key(key)
            if normalised_key in _PII_NORMALISED:
                # Personal data is masked, not erased: support still needs to
                # confirm which number a user means (Part J).
                result[key] = (
                    mask_phone_in_text(raw_value) if isinstance(raw_value, str) else REDACTED
                )
            elif _is_sensitive_key(key):
                result[key] = REDACTED
            elif normalised_key in _VALIDATION_INPUT_KEYS and _is_validation_context(value):
                # Pydantic puts the *raw submitted value* under "input" (and some
                # nested values under "ctx") in every validation error. For a
                # request body that value can be a password or an OTP, so it must
                # never reach a log. The key only means this inside a validation
                # error record - elsewhere "input" is ordinary data.
                result[key] = REDACTED
            else:
                result[key] = redact_value(raw_value, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        redacted = [redact_value(item, _depth=_depth + 1) for item in value]
        return type(value)(redacted) if isinstance(value, (list, tuple)) else redacted
    if isinstance(value, str):
        # Order matters: ``redact_diagnostic`` handles topology, DSNs and
        # ``label=value``; the inline pass then catches prose forms such as
        # ``password hunter2`` that have no separator. Running the inline pass
        # first would consume the text around it and hide the address from the
        # topology scrubber.
        return _scrub_inline_labels(
            redact_diagnostic(
                mask_phone_in_text(value),
                max_length=MAX_LOG_VALUE_LENGTH,
            )
        )
    if isinstance(value, BaseException):
        # Keep the type (operationally useful) and scrub the message. The label
        # form (``password hunter2``) is handled here as well as in the logging
        # processor, because an exception can reach a log through ``extra=``
        # without passing through the structlog chain.
        return f"{type(value).__name__}: {_scrub_inline_labels(redact_diagnostic(str(value)))}"
    return value


def redact_event_dict(event_dict: dict[str, object]) -> dict[str, object]:
    """Redact a structlog event dict in place and return it.

    ``event`` itself is redacted too: an unformatted f-string is a common way a
    phone number reaches the log.
    """
    redacted = redact_value(event_dict)
    assert isinstance(redacted, dict)
    event_dict.clear()
    event_dict.update(redacted)
    return event_dict
