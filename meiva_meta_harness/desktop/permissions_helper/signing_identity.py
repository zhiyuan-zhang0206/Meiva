from __future__ import annotations

import os
import random
import tempfile
from pathlib import Path

from base.host.system.local_signing import (
    CODESIGN as CODESIGN,
)
from base.host.system.local_signing import (
    IDENTITY_NAME as IDENTITY_NAME,
)
from base.host.system.local_signing import (
    IDENTITY_ORG as IDENTITY_ORG,
)
from base.host.system.local_signing import (
    KEYCHAIN_NAME as KEYCHAIN_NAME,
)
from base.host.system.local_signing import (
    KEYCHAIN_UNLOCK_FILE as KEYCHAIN_UNLOCK_FILE,
)
from base.host.system.local_signing import (
    OPENSSL as OPENSSL,
)
from base.host.system.local_signing import (
    PROVISION_COMMAND as PROVISION_COMMAND,
)
from base.host.system.local_signing import (
    SECURITY as SECURITY,
)
from base.host.system.local_signing import (
    VALID_DAYS as VALID_DAYS,
)
from base.host.system.local_signing import (
    Runner as Runner,
)
from base.host.system.local_signing import (
    SigningIdentityError as SigningIdentityError,
)
from base.host.system.local_signing import (
    add_to_search_list as _add_to_search_list,
)
from base.host.system.local_signing import (
    identity_line as identity_line,
)
from base.host.system.local_signing import (
    keychain_path as keychain_path,
)
from base.host.system.local_signing import (
    password_path as password_path,
)
from base.host.system.local_signing import (
    policy as policy,
)
from base.host.system.local_signing import (
    require as require,
)
from base.host.system.local_signing import (
    search_list as search_list,
)
from meiva_meta_harness.desktop.permissions_helper import hardened_runtime

# meiva:note
# The certificate the permissions helper is signed with: one self-signed identity
# with a fixed name, held in a keychain of its own, so the helper's designated
# requirement names the certificate instead of the code hash and survives every
# rebuild. Everything here runs through a caller-supplied `run` (lifecycle's
# bounded `run_tool`), so a provisioning or signing step that fails aborts the
# build instead of falling back to an ad-hoc signature.
# meiva:link meiva_meta_harness/docs/services/agent_runner_side/permissions-helper/launchd-and-stable-signing.md
README_NAME = "SIGNING-README.md"

# meiva:note
# What `codesign --entitlements` needs on top of the identity; the hardened
# runtime belongs to `hardened_runtime` so one module owns that decision.
_SIGN_ARGV_HEAD = ("--force", "--sign", IDENTITY_NAME)

_CERT_CONFIG = f"""\
[ req ]
distinguished_name = dn
x509_extensions = v3
prompt = no
[ dn ]
CN = {IDENTITY_NAME}
O = {IDENTITY_ORG}
[ v3 ]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = codeSigning
"""


# meiva:note
# The generator the keychain password is drawn from: the operating system's, because the password
# guards a signing key and a seeded or merely statistical generator would make it reproducible.
# The entry that provisions the identity builds one and hands it down; the type is spelled here,
# where the draw is, so the owners in between do not name the generator themselves.
SigningRandom = random.SystemRandom


def readme_path(app_dir: Path) -> Path:
    return app_dir / README_NAME


# meiva:note
# The codesign invocation that signs `app` with the fixed identity.
def sign_arguments(app: Path, *, entitlements: Path, identifier: str, app_dir: Path) -> list[str]:
    return [
        CODESIGN,
        *_SIGN_ARGV_HEAD,
        "--keychain",
        str(keychain_path(app_dir)),
        *hardened_runtime.SIGNING_OPTIONS,
        "--timestamp=none",
        "--entitlements",
        str(entitlements),
        "--identifier",
        identifier,
        str(app),
    ]


# meiva:note
# Guarantee the identity can sign; `create` provisions one when none exists.
#
# `create=False` is the honest case for a host whose installed helper was already
# signed with a certificate: a missing keychain there means the identity was
# destroyed, and quietly minting a replacement would invalidate every grant
# without saying so.
def ensure(run: Runner, *, create: bool, app_dir: Path, rng: SigningRandom) -> None:
    if not keychain_path(app_dir).exists():
        if not create:
            raise SigningIdentityError(
                f"the permissions helper was signed with a certificate but {keychain_path(app_dir)} "
                f"is gone -- every desktop grant was keyed to it. Restore that keychain, or "
                f"provision a new identity with `{PROVISION_COMMAND}` and grant the helper again"
            )
        provision(run, app_dir=app_dir, rng=rng)
    require(run, app_dir=app_dir)


# meiva:note
# Create the keychain, certificate and password file, then record them.
def provision(run: Runner, *, app_dir: Path, rng: SigningRandom) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    password = f"{rng.getrandbits(256):064x}"
    write_secret(password_path(app_dir), password)
    keychain = keychain_path(app_dir)
    run([SECURITY, "create-keychain", "-p", password, str(keychain)])
    run([SECURITY, "set-keychain-settings", str(keychain)])
    run([SECURITY, "unlock-keychain", "-p", password, str(keychain)])
    with tempfile.TemporaryDirectory(dir=app_dir) as scratch:
        archive = _certificate_archive(Path(scratch), run, app_dir=app_dir)
        run(
            [
                SECURITY,
                "import",
                str(archive),
                "-k",
                str(keychain),
                "-P",
                password,
                "-T",
                CODESIGN,
                "-T",
                SECURITY,
            ]
        )
    # meiva:note
    # Without a partition list the imported key's ACL admits only the importing
    # process: `codesign` would block on a keychain prompt (or fail headless).
    run(
        [
            SECURITY,
            "set-key-partition-list",
            "-S",
            "apple-tool:,apple:",
            "-s",
            "-k",
            password,
            str(keychain),
        ]
    )
    _add_to_search_list(run, app_dir=app_dir)
    require(run, app_dir=app_dir)
    readme_path(app_dir).write_text(_readme_text(app_dir=app_dir))


def _certificate_archive(scratch: Path, run: Runner, *, app_dir: Path) -> Path:
    config = scratch / "cert.cnf"
    config.write_text(_CERT_CONFIG)
    key = scratch / "identity.key"
    certificate = scratch / "identity.crt"
    archive = scratch / "identity.p12"
    run(
        [
            OPENSSL,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-sha256",
            "-nodes",
            "-days",
            str(VALID_DAYS),
            "-config",
            str(config),
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ]
    )
    run(
        [
            OPENSSL,
            "pkcs12",
            "-export",
            "-out",
            str(archive),
            "-inkey",
            str(key),
            "-in",
            str(certificate),
            "-passout",
            f"file:{password_path(app_dir)}",
        ]
    )
    return archive


def write_secret(path: Path, secret: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(secret + "\n")
    path.chmod(0o600)


# meiva:note
# The record written beside the keychain: how it was made, where its password
# lives, and what a lost certificate costs.
_README_TEMPLATE = """\
# Meiva permissions helper -- signing identity

The helper at `MeivaPermissionsHelper.app` is signed with one self-signed
certificate, `__IDENTITY_NAME__` (organisation `__IDENTITY_ORG__`), stored in
`__KEYCHAIN__`. Its password is in `__PASSWORD__` (owner-only). Nothing else uses
either file.

Why: TCC keys a grant on the designated requirement. Under an ad-hoc signature
that requirement is the code hash, so every rebuild is a new identity and the
grants silently stop matching. With a certificate the requirement is
`identifier "com.meiva.permissions-helper" and certificate root = H"..."`, which
does not change when the helper is rebuilt.

## How it was created

    __OPENSSL__ req -x509 -newkey rsa:2048 -sha256 -nodes -days __VALID_DAYS__ \\
        -config cert.cnf -keyout identity.key -out identity.crt
    __SECURITY__ create-keychain -p "$PASSWORD" __KEYCHAIN_NAME__
    __SECURITY__ set-keychain-settings __KEYCHAIN_NAME__
    __SECURITY__ unlock-keychain -p "$PASSWORD" __KEYCHAIN_NAME__
    __SECURITY__ import identity.p12 -k __KEYCHAIN_NAME__ -P "$PASSWORD" \\
        -T __CODESIGN__ -T __SECURITY__
    __SECURITY__ set-key-partition-list -S apple-tool:,apple: -s -k "$PASSWORD" __KEYCHAIN_NAME__
    __SECURITY__ list-keychains -d user -s <existing keychains> __KEYCHAIN__

`cert.cnf` carried `basicConstraints = critical,CA:false`,
`keyUsage = critical,digitalSignature` and `extendedKeyUsage = codeSigning`; the
`subject.CN` is `__IDENTITY_NAME__` and the organisation is `__IDENTITY_ORG__`. The
private key, certificate and PKCS#12 archive were created in a temporary
directory beside the keychain and removed after the import.

## A deployment that predates this identity undoes it

`meiva start` rebuilds the helper whenever the content hash it records differs
from the installed one, and that hash now includes the signing policy. A host
whose `$MEIVA_HOME/source` predates this change computes a different hash, reads
the installed helper as stale, and signs it ad-hoc again on its next start --
which silently invalidates the grants the user just granted. Update that
checkout to a release that contains this identity *before* switching, and never
switch a host whose deployment still runs older code.

## What breaks if it is lost

The certificate *is* the helper's identity. If this keychain is destroyed, the
designated requirement changes, and every grant -- Screen Recording,
Accessibility, AppleEvents -- must be given again by hand on
every Mac that shares this identity. The build refuses to sign rather than
quietly minting a replacement, so the loss is loud.

To move the identity to another Mac, copy `__KEYCHAIN_NAME__` and
`__KEYCHAIN_UNLOCK_FILE__` into that Mac's `~/.meiva/helper/`, then run
`python3 scripts/host_ops/tcc/helper-signing.py status` there (a machine without
the keychain can `import` a PKCS#12 archive exported here). The same certificate
means the same designated requirement everywhere, so one set of System Settings
clicks covers every host.

Only one keychain per machine may hold `__IDENTITY_NAME__`: `codesign` resolves the
name across the whole user search list and refuses an ambiguous identity, so a
stale test keychain with the same name breaks every build until it is removed
from `security list-keychains -d user`.
"""


def _readme_text(*, app_dir: Path) -> str:
    values = {
        "IDENTITY_NAME": IDENTITY_NAME,
        "IDENTITY_ORG": IDENTITY_ORG,
        "VALID_DAYS": str(VALID_DAYS),
        "KEYCHAIN_NAME": KEYCHAIN_NAME,
        "KEYCHAIN_UNLOCK_FILE": KEYCHAIN_UNLOCK_FILE,
        "OPENSSL": OPENSSL,
        "SECURITY": SECURITY,
        "CODESIGN": CODESIGN,
        "KEYCHAIN": str(keychain_path(app_dir)),
        "PASSWORD": str(password_path(app_dir)),
    }
    text = _README_TEMPLATE
    for key, value in values.items():
        text = text.replace(f"__{key}__", value)
    return text
