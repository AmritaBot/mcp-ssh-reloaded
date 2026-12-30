"""Session isolation scopes and predefined server mappings.

Two things live here, and they are deliberately separate:

``scope``
    A caller-supplied isolation domain (an envelope session id, a principal
    id, anything stable for the caller).  Every session key is prefixed with
    it, so the *same* host reached from two scopes yields two independent
    SSH sessions instead of one shared shell.  Without a scope the key keeps
    the historical ``user@host:port`` shape, so nothing that never passes a
    scope changes behaviour.

``ServerMapping``
    A declarative description of one reachable server, keyed by an alias the
    caller is allowed to say out loud.  When a mapping exists, the alias is
    the *only* thing that travels from the caller into paramiko: the real
    address, port and credentials come from the mapping, never from the
    argument, ``~/.ssh/config`` or ``OVRD_*`` environment variables.  That is
    what makes "no direct intranet dialling" enforceable rather than merely
    discouraged.

The alias charset is intentionally narrow (``[A-Z][A-Z0-9_]*``): it is a
legal POSIX environment-variable fragment, it cannot contain ``.`` (which
would make permission-node paths ambiguous), and it cannot contain ``-``
(illegal in an env var name, so an override could never be exported anyway).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ALIAS_PATTERN",
    "SCOPE_SEPARATOR",
    "ServerMapping",
    "compose_session_key",
    "current_scope",
    "is_valid_alias",
    "normalize_scope",
    "session_scope",
    "split_session_key",
]

#: Allowed alias shape: leading uppercase letter, then uppercase/digits/underscore.
ALIAS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")

#: Separator between the isolation scope and the historical session key.
#: ``~`` is absent from aliases, hostnames, IPv4 and IPv6 literals, so
#: ``rsplit`` can peel exactly one scope off without guessing.
SCOPE_SEPARATOR = "~"

_scope_var: ContextVar[str | None] = ContextVar("mcp_ssh_session_scope", default=None)


def is_valid_alias(alias: str) -> bool:
    """Whether ``alias`` is a legal, env-var-safe server alias."""
    return bool(ALIAS_PATTERN.match(alias or ""))


def normalize_scope(scope: str | None) -> str | None:
    """Normalise a scope value; empty/whitespace-only becomes ``None``."""
    if scope is None:
        return None
    text = str(scope).strip()
    if not text:
        return None
    if SCOPE_SEPARATOR in text:
        # The separator must never appear in a scope, or session keys stop
        # being parseable.  Refuse loudly instead of silently mangling.
        raise ValueError(
            f"scope must not contain {SCOPE_SEPARATOR!r}: {scope!r}"
        )
    return text


def current_scope() -> str | None:
    """The scope bound to the current asyncio task, if any."""
    return _scope_var.get()


@contextmanager
def session_scope(scope: str | None) -> Iterator[str | None]:
    """Bind ``scope`` for the duration of the block.

    The binding is task-local (``ContextVar``), so concurrent requests that
    each carry their own scope never observe each other's value.
    """
    normalized = normalize_scope(scope)
    if normalized is None:
        yield None
        return
    token = _scope_var.set(normalized)
    try:
        yield normalized
    finally:
        _scope_var.reset(token)


def compose_session_key(
    scope: str | None, username: str | None, host: str, port: int
) -> str:
    """Build the canonical session key, scope-prefixed when a scope is given."""
    base = f"{username or '?'}@{host}:{port}"
    normalized = normalize_scope(scope)
    if normalized is None:
        return base
    return f"{normalized}{SCOPE_SEPARATOR}{base}"


def split_session_key(session_key: str) -> tuple[str | None, str, str, int]:
    """Split a session key into ``(scope, username, host, port)``.

    Tolerates keys that predate scopes, and keeps IPv6 literals intact by
    splitting the port off the *last* colon only after the scope is peeled.
    """
    scope: str | None = None
    base = session_key
    if SCOPE_SEPARATOR in session_key:
        head, _, tail = session_key.rpartition(SCOPE_SEPARATOR)
        # Only treat it as a scope when what follows looks like a session key.
        if "@" in tail:
            scope, base = head, tail

    username, _, host_port = base.partition("@")
    if not host_port:
        return scope, "?", base, 22

    host, _, port_text = host_port.rpartition(":")
    if not host:  # no colon at all
        return scope, username, host_port, 22
    try:
        port = int(port_text)
    except ValueError:
        return scope, username, host_port, 22
    return scope, username, host, port


@dataclass
class ServerMapping:
    """A predefined server: alias in, real connection out.

    ``alias`` is what callers are allowed to reference.  Everything else is
    resolved here and never taken from the caller's arguments, so a caller
    cannot redirect a mapped alias at an arbitrary address.
    """

    alias: str
    hostname: str
    port: int = 22
    username: str | None = None
    password: str | None = None
    key_filename: str | None = None
    device_family: Any = None  # DeviceFamily, kept loose to avoid an import cycle
    sudo_password: str | None = None
    enable_password: str | None = None
    enable_command: str = "enable"
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not is_valid_alias(self.alias):
            raise ValueError(
                f"invalid server alias {self.alias!r}: must match "
                f"{ALIAS_PATTERN.pattern} (uppercase letter first, then "
                "A-Z/0-9/underscore; no dots, no dashes)"
            )
        if not self.hostname:
            raise ValueError(f"server alias {self.alias!r} has an empty hostname")
        if not (0 < int(self.port) < 65536):
            raise ValueError(
                f"server alias {self.alias!r} has an invalid port: {self.port!r}"
            )

    def __repr__(self) -> str:  # never leak credentials through repr
        return (
            f"ServerMapping(alias={self.alias!r}, hostname={self.hostname!r}, "
            f"port={self.port}, username={self.username!r}, "
            f"auth={'password' if self.password else 'key' if self.key_filename else 'agent'})"
        )

    def to_connection_params(self) -> Any:
        """Build a :class:`ConnectionParams` for this mapping (lazy import)."""
        from .models import ConnectionParams

        kwargs: dict[str, Any] = {
            "host": self.alias,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "key_filename": self.key_filename,
            "sudo_password": self.sudo_password,
            "enable_password": self.enable_password,
            "enable_command": self.enable_command,
            "tags": list(self.tags),
        }
        if self.device_family is not None:
            kwargs["device_family"] = self.device_family
        return ConnectionParams(**kwargs)
