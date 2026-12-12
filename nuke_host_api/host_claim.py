from __future__ import annotations

import time
from dataclasses import dataclass

from nuke_host_api.protocol import PROTOCOL_VERSION


def canonical_name(client_name: str) -> str:
    return client_name.strip()


@dataclass(frozen=True)
class HostClaim:
    """``connected_at`` is epoch seconds of the holder's most recent handshake."""

    client_name: str
    connected_at: float
    # Requests carry no sender, so the holder's negotiated version stands for every request.
    protocol_version: int = PROTOCOL_VERSION


@dataclass(frozen=True)
class ClaimAttempt:
    """``holder`` is the claim in force after the attempt, granted or refused."""

    granted: bool
    holder: HostClaim
    displaced: str = ""


# Claims survive library reloads and last until the holder disconnects or the engine restarts.
_HELD: HostClaim | None = None


def held() -> HostClaim | None:
    return _HELD


def negotiated_version() -> int:
    """The version the holder negotiated, or ``PROTOCOL_VERSION`` when no host holds the claim."""
    return _HELD.protocol_version if _HELD is not None else PROTOCOL_VERSION


def claim(client_name: str, *, force: bool = False, protocol_version: int = PROTOCOL_VERSION) -> ClaimAttempt:
    global _HELD  # noqa: PLW0603

    name = canonical_name(client_name)
    current = _HELD
    same_host = current is not None and current.client_name == name

    if current is not None and not same_host and not force:
        return ClaimAttempt(granted=False, holder=current)

    displaced = "" if current is None or same_host else current.client_name
    _HELD = HostClaim(client_name=name, connected_at=time.time(), protocol_version=protocol_version)
    return ClaimAttempt(granted=True, holder=_HELD, displaced=displaced)


def release_if_held_by(client_name: str) -> bool:
    """A name match is enough: a host could already take the claim by name with ``force``."""
    global _HELD  # noqa: PLW0603

    if _HELD is None or _HELD.client_name != canonical_name(client_name):
        return False
    _HELD = None
    return True


def release() -> None:
    """Not called on library unload: the claim must survive reloads."""
    global _HELD  # noqa: PLW0603

    _HELD = None
