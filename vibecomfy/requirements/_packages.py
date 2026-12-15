"""Parse dependency declarations for validation and their own immutable identity.

This is bounded, data-only inspection, not a resolver or installer. The original
declaration is retained; markers and build settings never supply package pins.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import shlex
from urllib.parse import SplitResult, urlsplit

from packaging.requirements import InvalidRequirement, Requirement

from ._credentials import reject_credential_field, reject_credential_text, reject_url_credentials


_URI = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_LINK_HASH = re.compile(r"[#&](sha512|sha384|sha256|sha224|sha1|md5)=([^&]*)")


@dataclass(frozen=True)
class _PackageDeclaration:
    original: str
    source: SplitResult | None
    sha256_hashes: tuple[str, ...]
    identity_supported: bool

    def immutable_identity(self) -> tuple[str | None, str | None]:
        """Use only this package's parsed source and explicit hash constraints."""
        if not self.identity_supported:
            return None, None
        commit = None
        if self.source is not None and self.source.scheme == "git+https" and not self.source.query:
            _, separator, revision = self.source.path.rpartition("@")
            if separator and _COMMIT.fullmatch(revision):
                commit = revision
        if self.source is not None and self.source.scheme == "git+https":
            # An artifact hash cannot pin a floating Git revision. A known Git
            # commit remains a source identity, not a built-wheel hash claim.
            return commit, None
        # Several permitted artifact hashes do not identify one artifact in
        # this public scalar field. Keep the declarations and resolution gap.
        hashes = set(self.sha256_hashes)
        digest = next(iter(hashes)) if len(hashes) == 1 else None
        return commit, digest


def _split_package_line(value: str) -> tuple[str, str]:
    """Separate pip options without unquoting source or quoted marker text."""
    marker, quote, index = False, None, 0
    while index < len(value):
        char = value[index]
        if quote is not None:
            if char == quote:
                quote = None
            index += 1
            continue
        if not marker and (index == 0 or value[index - 1].isspace() or value[index - 1] in "@'\""):
            uri = _URI.match(value, index)
            if uri:
                index = uri.end()
                continue
        if char == "-" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip(), value[index:]
        if char == ";":
            marker = True
        elif marker and char in "'\"":
            quote = char
        index += 1
    return value, ""


def _package_options(value: str) -> tuple[tuple[str, ...], bool]:
    # Only options are shell-tokenized. Doing this to the requirement would
    # remove marker quotes or alter apostrophes in the actual source URL.
    tokens = shlex.split(value)
    for token in tokens:
        reject_credential_text(token)
    hashes, supported, index = [], True, 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token in {"--hash", "--config-settings", "-C"}:
            if index == len(tokens):
                raise ValueError("package option requires a value")
            option, argument = token, tokens[index]
            index += 1
        elif token.startswith("--hash="):
            option, argument = "--hash", token[len("--hash="):]
        elif token.startswith("--config-settings="):
            option, argument = "--config-settings", token[len("--config-settings="):]
        elif token.startswith("-C"):
            option, argument = "-C", token[2:].removeprefix("=")
        else:
            supported = False
            continue
        if option == "--hash":
            algorithm, separator, digest = argument.partition(":")
            if separator and algorithm == "sha256" and _SHA256.fullmatch(digest):
                hashes.append(digest)
            else:
                supported = False
        else:
            key, separator, setting = argument.partition("=")
            reject_credential_field(key, setting)
            if not separator or not key:
                supported = False
    return tuple(hashes), supported


def parse_package_declaration(value: str, *, individual_argument: bool = False) -> _PackageDeclaration:
    """Return one validated interpretation without changing the public bytes.

    Unsupported named syntax refuses instead of falling through to an identity
    search. A bare URI is parsed as a direct requirement with a private dummy
    name, so its marker syntax receives the same validation. Unsupported options
    or unrepresentable hash constraints leave identity unresolved in a
    requirements file. An individual pip argv element cannot carry per-line
    options, so refuse them without changing or splitting the declaration.
    """
    reject_credential_text(value)
    requirement, options = _split_package_line(value)
    # Inspect every original and decoded option before syntax/port errors can
    # downgrade a credential refusal into an unavailable-source gap.
    hashes, supported = _package_options(options)
    if individual_argument and options:
        raise ValueError("individual pip requirement cannot include requirements-file options")
    bare_source = False
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        if _URI.match(requirement.lstrip()) is None:
            raise ValueError("unsupported package declaration") from None
        try:
            parsed = Requirement("vibecomfy-direct-source @ " + requirement.strip())
            bare_source = True
        except InvalidRequirement:
            raise ValueError("unsupported package declaration") from None
    source = None
    if parsed.url is not None:
        if _URI.fullmatch(parsed.url) is None:
            raise ValueError("unsupported direct package source")
        reject_url_credentials(parsed.url)
        source = urlsplit(parsed.url)
        supported = supported and source.scheme in {"http", "https", "file", "git+https"}
        link_hashes = _LINK_HASH.findall(parsed.url)
        if bare_source and source.scheme == "file" and "../" in parsed.url:
            # pip rebuilds this bare file link from its normalized path,
            # dropping query/fragment hashes. Its literal trigger can occur
            # anywhere in the URL. Keep original evidence and independently
            # effective hash options; do not normalize or read the file here.
            link_hashes = []
        # Use pip's start and value boundaries for every source-link hash.
        # A '#' inside a captured value does not terminate it: a malformed
        # earlier hash cannot be replaced by a later digest. Collect all valid
        # SHA-256 values so conflicting claims leave the scalar unresolved.
        for algorithm, digest in link_hashes:
            if algorithm == "sha256" and _SHA256.fullmatch(digest):
                hashes += (digest,)
            else:
                supported = False
    return _PackageDeclaration(value, source, hashes, supported)
