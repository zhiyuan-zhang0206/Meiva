from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

# meiva:note
# Shared primitives for the local self-signed code-signing identity
# (`Meiva Local Signing`) stored under `<meiva_home>/helper/signing.keychain-db`.
# Used by both the macOS permissions helper bundle and staged Rust binaries so
# designated requirements name the fixed certificate (or a fixed identifier)
# instead of a per-build hash.
IDENTITY_NAME = "Meiva Local Signing"
IDENTITY_ORG = "Meiva"
VALID_DAYS = 3650
KEYCHAIN_NAME = "signing.keychain-db"
KEYCHAIN_UNLOCK_FILE = "signing.keychain-pass"

# meiva:note
# Absolute paths: the system tools, never a Homebrew `openssl` whose PKCS#12
# archives `security import` rejects (it writes OpenSSL 3's AES defaults).
SECURITY = "/usr/bin/security"
OPENSSL = "/usr/bin/openssl"
CODESIGN = "/usr/bin/codesign"

PROVISION_COMMAND = "python3 scripts/host_ops/tcc/helper-signing.py provision"

Runner = Callable[[list[str]], object]


# meiva:note
# The signing identity is absent or unusable; the build must not continue.
class SigningIdentityError(RuntimeError): ...


def keychain_path(app_dir: Path) -> Path:
    return app_dir / KEYCHAIN_NAME


def password_path(app_dir: Path) -> Path:
    return app_dir / KEYCHAIN_UNLOCK_FILE


# meiva:note
# The identity's only build-visible property: the name every artifact is signed
# with. It is folded into content hashes, so changing the signing policy produces
# a new artifact instead of an in-place re-sign. The certificate itself is not
# hashed -- reading it would need `security` in the content hash, which must stay
# pure -- so a regenerated certificate shows up as a changed designated
# requirement in the build state instead.
def policy() -> str:
    return f"{IDENTITY_NAME}|{IDENTITY_ORG}|{VALID_DAYS}"


# meiva:note
# Build `codesign` arguments for a standalone executable.
#
# When `app_dir` is provided, sign with the fixed certificate in that directory's
# keychain without touching a timestamp server. When `app_dir` is None (macOS CI
# or isolated staging without a keychain), produce an ad-hoc signature pinned to
# `identifier` without touching any keychain.
def sign_binary_arguments(
    binary: Path,
    *,
    identifier: str,
    app_dir: Path | None,
) -> list[str]:
    if app_dir is not None:
        return [
            CODESIGN,
            "--force",
            "--sign",
            IDENTITY_NAME,
            "--keychain",
            str(keychain_path(app_dir)),
            "--timestamp=none",
            "--identifier",
            identifier,
            str(binary),
        ]
    return [
        CODESIGN,
        "--force",
        "--sign",
        "-",
        "--identifier",
        identifier,
        str(binary),
    ]


# meiva:note
# Prove the identity is present, unlocked and reachable by `codesign`.
def require(run: Runner, *, app_dir: Path) -> None:
    keychain = keychain_path(app_dir)
    if not keychain.exists():
        raise SigningIdentityError(
            f"no signing identity at {keychain}; provision one with `{PROVISION_COMMAND}`"
        )
    if not password_path(app_dir).exists():
        raise SigningIdentityError(
            f"the keychain password record {password_path(app_dir)} is missing, so {keychain} cannot "
            f"be unlocked; it was written when the identity was provisioned"
        )
    password = password_path(app_dir).read_text().strip()
    _ = run([SECURITY, "unlock-keychain", "-p", password, str(keychain)])
    listed = _identities(run, keychain=keychain)
    if identity_line(listed) is None:
        raise SigningIdentityError(
            f"{keychain} holds no {IDENTITY_NAME!r} code-signing identity; "
            f"`security find-identity -p codesigning` reports: {listed.strip() or '(nothing)'}"
        )
    add_to_search_list(run, app_dir=app_dir)
    rivals = _rival_keychains(run, app_dir=app_dir)
    if rivals:
        raise SigningIdentityError(
            f"{IDENTITY_NAME!r} also exists in {', '.join(rivals)}, and `codesign` refuses an "
            f"ambiguous identity. Remove those keychains from the user search list: "
            f"`security list-keychains -d user -s <every keychain but those>`"
        )


# meiva:note
# The `find-identity` row naming this certificate, or None.
def identity_line(find_identity_output: str) -> str | None:
    for line in find_identity_output.splitlines():
        if f'"{IDENTITY_NAME}"' in line:
            return line.strip()
    return None


def search_list(list_keychains_output: str) -> list[str]:
    return [line.strip().strip('"') for line in list_keychains_output.splitlines() if line.strip()]


# meiva:note
# Keep the keychain in the user's search list without ever replacing the list.
#
# `codesign --keychain` restricts the search to that keychain but cannot add it:
# an identity outside the search list is "no identity found". Every write here
# passes the whole current list plus ours, because `security list-keychains -s`
# replaces it wholesale -- the way an unrelated signing line drops ours.
#
# Entries are compared by resolved path: the same keychain is `/tmp/...` in a
# home path and `/private/tmp/...` from `security`, and comparing the strings
# would append a duplicate on every build.
def add_to_search_list(run: Runner, *, app_dir: Path) -> None:
    current = search_list(_text(run([SECURITY, "list-keychains", "-d", "user"])))
    listed: dict[str, str] = {}
    for entry in current:
        _ = listed.setdefault(str(Path(entry).resolve()), entry)
    keychain = keychain_path(app_dir)
    wanted = list(listed.values())
    if str(keychain.resolve()) not in listed:
        wanted.append(str(keychain))
    if wanted != current:
        _ = run([SECURITY, "list-keychains", "-d", "user", "-s", *wanted])


# meiva:note
# Other keychains in the user search list that hold a certificate with our name.
#
# `codesign --sign <name> --keychain <keychain>` still resolves the name across
# the whole search list and fails with "ambiguous" when two keychains match, so
# a leftover test keychain breaks every build until it is removed.
def _rival_keychains(run: Runner, *, app_dir: Path) -> list[str]:
    ours = keychain_path(app_dir).resolve()
    rivals: list[str] = []
    for entry in search_list(_text(run([SECURITY, "list-keychains", "-d", "user"]))):
        path = Path(entry)
        if path.resolve() == ours or not path.exists():
            continue
        if identity_line(_identities(run, keychain=path)) is not None:
            rivals.append(entry)
    return rivals


def _identities(run: Runner, *, keychain: Path) -> str:
    return _text(
        run(
            [
                SECURITY,
                "find-identity",
                "-p",
                "codesigning",
                str(keychain),
            ]
        )
    )


def _text(result: object) -> str:
    raw: object = getattr(result, "stdout", b"")
    if isinstance(raw, bytes):
        return raw.decode(errors="replace")
    if isinstance(raw, str):
        return raw
    return ""
