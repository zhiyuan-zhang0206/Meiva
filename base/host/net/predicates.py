"""Dependency-free networking predicates.

Kept standard-library only so identity and address validation can run before a
host has built its configuration.
"""

from __future__ import annotations

import ipaddress


def admits_plaintext_peer(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    protected_network: ipaddress.IPv4Network | ipaddress.IPv6Network | None,
) -> bool:
    """True when plaintext peer HTTP may bind or dial `address`.

    Loopback is always admitted. A non-loopback address is admitted only when it lies inside
    an explicit non-global, non-multicast, non-unspecified `protected_network` (for example
    Tailnet CGNAT `100.64.0.0/10`).
    """
    effective = (
        address.ipv4_mapped
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None
        else address
    )
    return effective.is_loopback or (
        protected_network is not None
        and effective in protected_network
        and not (effective.is_global or effective.is_multicast or effective.is_unspecified)
    )
