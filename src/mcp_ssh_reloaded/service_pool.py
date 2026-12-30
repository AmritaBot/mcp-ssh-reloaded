"""Per-scope service instances: isolation by boundary, not by key prefix.

The session key prefix in :mod:`isolation` keeps one registry but namespaces
the keys inside it.  This module takes the other route: every isolation scope
gets its *own* :class:`~mcp_ssh_reloaded.services.SSHService`, and therefore
its own session registry, thread pool and terminal emulators.  Two scopes that
name the same host cannot share a connection because they cannot even see each
other's registry.

That is stronger than prefixing, and it is the right shape for a bot plugin
where the isolation domain is an envelope session id: the boundary is created
once per conversation and torn down when the conversation goes quiet.

The cost is bookkeeping, which is what this pool exists to pay:

* an idle service still holds an executor object and its session registry, so
  scopes are capped (``max_scopes``) and evicted least-recently-used first;
* a scope that stops being used is swept after ``idle_ttl`` seconds;
* eviction and shutdown both go through :meth:`SSHServicePool._dispose`, which
  closes live sessions before dropping the executor - otherwise a swapped-out
  service would leave SSH connections and worker threads behind.

Nothing here touches the MCP layer.  The MCP server keeps one global service on
purpose: a scope the model can choose is not an isolation boundary.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from .isolation import normalize_scope
from .models import ServerConfig
from .services import SSHService

__all__ = ["PooledService", "SSHServicePool"]

#: Key used when a caller passes no scope at all.
_DEFAULT_SCOPE = "__default__"

#: Signature of the factory used to build one service instance.
ServiceFactory = Callable[..., Any]


@dataclass
class PooledService:
    """One scope's service plus the bookkeeping the pool needs."""

    scope: str
    service: SSHService
    created_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last_used = time.monotonic()

    @property
    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_used


class SSHServicePool:
    """A bounded, idle-aware pool of per-scope :class:`SSHService` instances.

    Usage::

        pool = SSHServicePool(config=ServerConfig(), max_scopes=64)

        async with pool.session("QQPlatform_Group_123") as svc:
            await svc.execute(ConnectionParams(host="PROD_DB1"), "uptime")

    The context manager does *not* close the service on exit - conversations
    resume, and re-dialling every message would be wasteful.  Reclamation is
    the pool's job: ``sweep()`` drops idle scopes, and the LRU cap drops the
    coldest one when a new scope arrives at capacity.
    """

    def __init__(
        self,
        config: ServerConfig | None = None,
        mappings: Any = None,
        *,
        max_scopes: int = 64,
        idle_ttl: float = 900.0,
        max_workers_per_service: int | None = None,
        max_sessions_per_service: int | None = None,
        service_factory: ServiceFactory | None = None,
    ) -> None:
        if max_scopes < 1:
            raise ValueError("max_scopes must be >= 1")
        if idle_ttl <= 0:
            raise ValueError("idle_ttl must be > 0")
        if max_sessions_per_service is not None and max_sessions_per_service < 0:
            raise ValueError("max_sessions_per_service must be >= 0")

        self._config = config or ServerConfig()
        self._mappings = mappings
        self._max_scopes = max_scopes
        self._idle_ttl = idle_ttl
        self._max_workers = max_workers_per_service
        self._max_sessions = max_sessions_per_service
        self._factory: ServiceFactory = service_factory or SSHService

        self._entries: OrderedDict[str, PooledService] = OrderedDict()
        self._lock = asyncio.Lock()
        self._closed = False

    # -- introspection -----------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, scope: str) -> bool:
        return self._key(scope) in self._entries

    def scopes(self) -> list[str]:
        """Live scopes, coldest first."""
        return list(self._entries)

    def stats(self) -> dict[str, Any]:
        """Snapshot for diagnostics - no secrets, no hostnames."""
        return {
            "scopes": len(self._entries),
            "max_scopes": self._max_scopes,
            "max_sessions_per_service": self._max_sessions,
            "idle_ttl": self._idle_ttl,
            "entries": [
                {
                    "scope": entry.scope,
                    "idle_seconds": round(entry.idle_seconds, 3),
                    "age_seconds": round(time.monotonic() - entry.created_at, 3),
                    "sessions": len(entry.service.engine.registry.session_keys()),
                }
                for entry in self._entries.values()
            ],
        }

    # -- acquisition -------------------------------------------------------

    @staticmethod
    def _key(scope: str | None) -> str:
        return normalize_scope(scope) or _DEFAULT_SCOPE

    def _build_config(self) -> ServerConfig:
        """Per-instance config: one executor and one session cap per scope."""
        updates: dict[str, Any] = {}
        if self._max_workers is not None:
            updates["max_workers"] = int(self._max_workers)
        if self._max_sessions is not None:
            updates["max_sessions"] = int(self._max_sessions)
        if not updates:
            return self._config
        return self._config.model_copy(update=updates)

    async def acquire(self, scope: str | None) -> SSHService:
        """The service bound to ``scope``, creating or evicting as needed."""
        if self._closed:
            raise RuntimeError("SSHServicePool is closed")

        key = self._key(scope)
        async with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry.touch()
                self._entries.move_to_end(key)
                return entry.service

            while len(self._entries) >= self._max_scopes:
                _, evicted = self._entries.popitem(last=False)
                await self._dispose(evicted.service)

            service = self._factory(config=self._build_config(), mappings=self._mappings)
            self._entries[key] = PooledService(scope=key, service=service)
            return service

    @asynccontextmanager
    async def session(self, scope: str | None) -> AsyncIterator[SSHService]:
        """Acquire without releasing; convenience for a single request."""
        service = await self.acquire(scope)
        yield service
        # Touch again on the way out: the request itself counts as activity.
        entry = self._entries.get(self._key(scope))
        if entry is not None:
            entry.touch()

    # -- reclamation -------------------------------------------------------

    async def release(self, scope: str | None) -> bool:
        """Close and drop one scope; returns whether it existed."""
        key = self._key(scope)
        async with self._lock:
            entry = self._entries.pop(key, None)
        if entry is None:
            return False
        await self._dispose(entry.service)
        return True

    async def sweep(self) -> int:
        """Drop scopes idle longer than ``idle_ttl``; returns how many went."""
        now = time.monotonic()
        async with self._lock:
            stale = [
                key
                for key, entry in self._entries.items()
                if now - entry.last_used > self._idle_ttl
            ]
            dropped = [self._entries.pop(key) for key in stale]
        for entry in dropped:
            await self._dispose(entry.service)
        return len(dropped)

    async def close_all(self) -> None:
        """Close every scope and refuse further acquisition."""
        async with self._lock:
            self._closed = True
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            await self._dispose(entry.service)

    async def _dispose(self, service: SSHService) -> None:
        """Close live sessions first, then drop the executor.

        Order matters: dropping the executor while sessions are open leaves
        paramiko clients and shells unreachable, which is how a pool turns into
        a leak with a clean-looking ``stats()``.
        """
        try:
            await service.close_all()
        except Exception:  # disposal must not raise
            pass
        try:
            service.engine.command_executor.shutdown()
        except Exception:
            pass

    # -- background maintenance -------------------------------------------

    async def run_maintenance(
        self, interval: float = 60.0, stop: asyncio.Event | None = None
    ) -> None:
        """Sweep periodically until ``stop`` is set (or the task is cancelled)."""
        stopper = stop or asyncio.Event()
        while not stopper.is_set():
            if await _stopped(stopper, interval):
                return
            await self.sweep()


async def _stopped(stopper: asyncio.Event, interval: float) -> bool:
    """Wait up to ``interval``; True when ``stopper`` was set."""
    try:
        await asyncio.wait_for(stopper.wait(), timeout=interval)
    except asyncio.TimeoutError:  # 3.10 keeps this separate from TimeoutError
        return False
    return True
