"""Refuse recognizable inline credentials without rewriting declared identity.

This is a bounded check for conventional credential carriers, not a general
secret classifier. Public selectors, fragments and credential *references* are
preserved verbatim. Opaque values (including custom URL/path tokens, prose or
encoded payloads) still require a caller-owned, non-secret workflow/gap
projection before display or persistence; JSON normalization alone is not one.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote_plus, urlsplit


_CREDENTIAL_NAMES = frozenset({
    "apikey", "auth", "authorization", "proxyauthorization", "authheader",
    "password", "passwd", "pwd", "secret", "clientsecret", "providersecret",
    "token", "accesstoken", "refreshtoken", "idtoken", "sessiontoken",
    "authtoken", "apitoken", "bearertoken", "providertoken", "hftoken", "githubtoken",
    "credential", "credentials", "credentialpayload",
    "awsaccesskeyid", "awssecretaccesskey", "awssecuritytoken", "xamzsecuritytoken",
})
_CREDENTIAL_SUFFIXES = ("apikey", "accesstoken", "refreshtoken", "authtoken", "sessiontoken", "clientsecret")
_URL_CREDENTIAL_NAMES = frozenset({
    "key", "sig", "signature", "xamzcredential", "xamzsignature",
    "xgoogcredential", "xgoogsignature",
})
_URI = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE)
_AUTH_HEADER = re.compile(r"\b(?:proxy-)?authorization\s*:\s*\S+", re.IGNORECASE)
_REFUSAL = "requirements plan data must not contain inline credentials"


def _credential_name(name: str, *, url: bool = False) -> bool:
    normalized = re.sub(r"[-_.\s\[\]]", "", unquote_plus(name)).casefold()
    return (normalized in _CREDENTIAL_NAMES or normalized.endswith(_CREDENTIAL_SUFFIXES)
            or (url and normalized in _URL_CREDENTIAL_NAMES))


def reject_credential_field(name: str, value: Any) -> None:
    """Reject conventional named credential values, including nested payloads."""
    if _credential_name(name) and value is not None and value != "":
        raise ValueError(_REFUSAL)


def reject_url_credentials(value: str) -> None:
    """Check a URI's userinfo and decoded query/fragment; never return a rewrite."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("cannot check malformed URI for inline credentials") from None
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(_REFUSAL)
    for component in (parsed.query, parsed.fragment):
        decoded = unquote_plus(component)
        # A fragment can carry OAuth-style fields or a route followed by '?'.
        # Include semicolon-separated fields; decoding is for inspection only.
        for parameter in re.split(r"[&;?]", decoded):
            name, separator, _ = parameter.partition("=")
            if separator and _credential_name(name, url=True):
                raise ValueError(_REFUSAL)
        # Redirect/source parameters can themselves contain encoded URLs.
        for match in _URI.finditer(decoded):
            reject_url_credentials(match.group())


def reject_credential_text(value: str) -> None:
    """Inspect URI/header carriers even inside ordinary prose or recipe strings."""
    if _AUTH_HEADER.search(value):
        raise ValueError(_REFUSAL)
    for match in _URI.finditer(value):
        reject_url_credentials(match.group())
