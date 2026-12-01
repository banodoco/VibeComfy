"""Refuse recognizable inline credentials without rewriting declared identity.

This is a bounded check for conventional credential carriers, not a general
secret classifier. Public selectors, fragments and credential *references* are
preserved verbatim. Opaque values (including custom URL/path tokens, prose or
encoded payloads) still require a caller-owned, non-secret workflow/gap
projection before display or persistence; JSON normalization alone is not one.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from functools import wraps
from pathlib import PurePath
from typing import Any
from urllib.parse import unquote_plus, urlsplit

from packaging.requirements import InvalidRequirement, Requirement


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
_URI = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>\"]+", re.IGNORECASE)
_PACKAGE_URI = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_URL_FIELDS = frozenset({"url", "repo", "endpoint"})
_AUTH_HEADER = re.compile(r"\b(?:proxy-)?authorization\s*:\s*\S+", re.IGNORECASE)
_REFUSAL = "requirements plan data must not contain inline credentials"


def _credential_name(name: str, *, url: bool = False) -> bool:
    normalized = re.sub(r"[-_.\s\[\]]", "", unquote_plus(name)).casefold()
    return (normalized in _CREDENTIAL_NAMES or normalized.endswith(_CREDENTIAL_SUFFIXES)
            or (url and normalized in _URL_CREDENTIAL_NAMES))


def reject_credential_field(name: str, value: Any) -> None:
    """Reject conventional named credential values, including nested payloads."""
    if _credential_name(name) and value is not None and value != "":
        raise UnsafePlanData()


def reject_url_credentials(value: str, *, depth: int = 0, validate_port: bool = True) -> None:
    """Inspect userinfo/query/fragment; validate ports on complete declared URLs."""
    if depth > 8:
        raise ValueError("source URI nesting exceeds the inspection limit")
    try:
        parsed = urlsplit(value)
        if validate_port:
            _ = parsed.port
    except ValueError:
        raise ValueError("cannot check malformed URI for inline credentials") from None
    if parsed.username is not None or parsed.password is not None:
        raise UnsafePlanData()
    for component in (parsed.query, parsed.fragment):
        decoded = unquote_plus(component)
        # A fragment can carry OAuth-style fields or a route followed by '?'.
        # Include semicolon-separated fields; decoding is for inspection only.
        for parameter in re.split(r"[&;?]", decoded):
            name, separator, _ = parameter.partition("=")
            if separator and _credential_name(name, url=True):
                raise UnsafePlanData()
        # Redirect/source parameters can themselves contain encoded URLs.
        for match in _URI.finditer(decoded):
            reject_url_credentials(match.group(), depth=depth + 1, validate_port=False)


def reject_credential_text(value: str) -> None:
    """Inspect URI/header carriers even inside ordinary prose or recipe strings."""
    if _AUTH_HEADER.search(value):
        raise UnsafePlanData()
    for match in _URI.finditer(value):
        # A prose capture can include a closing quote or punctuation after the
        # port. Inspect the entire capture for credentials without treating it
        # as a declared endpoint or truncating apostrophes inside valid paths.
        reject_url_credentials(match.group(), validate_port=False)


def validate_package_urls(value: str) -> None:
    """Check a declared package source without treating marker strings as URLs.

    PEP 508 identifies the direct URL in a named requirement. Bare artifact/VCS
    URLs and pip's trailing hash option also occur in requirements files; their
    first URI token is the source. Keep that whole token, including apostrophes,
    and preserve the original declaration rather than normalizing its identity.
    This is URL inspection, not package resolution or marker evaluation.
    """
    # Credential refusal must take precedence over a malformed port so source
    # evidence cannot downgrade an inline credential to an unavailable gap.
    reject_credential_text(value)
    try:
        url = Requirement(value).url
    except InvalidRequirement:
        match = _PACKAGE_URI.search(value)
        url = match.group() if match else None
    if url is not None:
        match = _PACKAGE_URI.search(url)
        if match:
            reject_url_credentials(match.group())


def _reject_structured_sources(name: str, value: Any) -> None:
    """Inspect whole declared URLs; prose-token boundaries are not URL bounds."""
    if name in _URL_FIELDS and isinstance(value, str):
        reject_url_credentials(value)
    elif name in {"add", "add_models"} and isinstance(value, (list, tuple)):
        for declaration in value:
            if not isinstance(declaration, str):
                continue  # Mapping model records are visited by the recursive walk.
            if name == "add":
                reject_url_credentials(declaration)
            else:
                _, separator, url = declaration.partition("=")
                if separator:
                    reject_url_credentials(url)


class UnsafePlanData(ValueError):
    """Internal refusal which must not be reduced to an unavailable-source gap."""

    def __init__(self):
        super().__init__(_REFUSAL)


def public_errors(function):
    """Expose fixed errors, never input-bearing parser/OS/reader exceptions."""
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except UnsafePlanData:
            refused_credentials = True
        except Exception:
            refused_credentials = False
        # Outside the handlers: no exception context, cause, JSONDecodeError.doc,
        # filename or transport stderr can become part of the public error.
        if refused_credentials:
            raise UnsafePlanData() from None
        raise ValueError("requirements plan could not be produced from the supplied data") from None
    return checked


def reject_inline_credentials(value: Any, ancestors: frozenset[int] = frozenset()) -> None:
    """Inspect data before normalization; preserve all accepted values verbatim.

    Also walk the public fields of the supplied workflow IR before its semantic
    projection or validators can omit/echo a carrier. Private execution context
    is not exported and is never traversed. This does not classify opaque text.
    """
    if isinstance(value, (str, PurePath)):
        reject_credential_text(str(value))
        return
    if isinstance(value, Mapping):
        items = value.items()
    elif is_dataclass(value) and not isinstance(value, type):
        items = ((field.name, getattr(value, field.name)) for field in fields(value)
                 if not field.name.startswith("_"))
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = ((None, item) for item in value)
    else:
        return
    if id(value) in ancestors:
        raise ValueError("requirements plan data must be acyclic")
    parents = ancestors | {id(value)}
    for key, item in items:
        if isinstance(key, str):
            reject_credential_text(key)
            reject_credential_field(key, item)
            _reject_structured_sources(key, item)
        reject_inline_credentials(item, parents)
