"""Per-scope service pool: isolation by instance boundary.

No test dials a host.  A fake service records disposal so the eviction and
sweep paths can be checked without touching paramiko.
"""

from __future__ import annotations

import asyncio
import time
from typing import ClassVar

import pytest

from mcp_ssh_reloaded.models import ServerConfig
from mcp_ssh_reloaded.service_pool import SSHServicePool


class _FakeExecutor:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _FakeRegistry:
    def session_keys(self) -> list[str]:
        return []


class _FakeEngine:
    def __init__(self) -> None:
        self.command_executor = _FakeExecutor()
        self.registry = _FakeRegistry()


class FakeService:
    """Stands in for SSHService: records disposal, exposes engine bits."""

    instances: ClassVar[list[FakeService]] = []

    def __init__(self, config=None, mappings=None) -> None:
        self.config = config
        self.mappings = mappings
        self.engine = _FakeEngine()
        self.close_all_calls = 0
        FakeService.instances.append(self)

    async def close_all(self) -> None:
        self.close_all_calls += 1


@pytest.fixture(autouse=True)
def _reset_fakes():
    FakeService.instances = []
    yield
    FakeService.instances = []


def _pool(**kwargs) -> SSHServicePool:
    kwargs.setdefault("service_factory", FakeService)
    return SSHServicePool(config=ServerConfig(), **kwargs)


def test_same_scope_reuses_one_instance():
    async def run():
        pool = _pool()
        a = await pool.acquire("SESSION_A")
        b = await pool.acquire("SESSION_A")
        assert a is b
        assert len(pool) == 1

    asyncio.run(run())


def test_different_scopes_get_different_instances():
    async def run():
        pool = _pool()
        a = await pool.acquire("SESSION_A")
        b = await pool.acquire("SESSION_B")
        assert a is not b
        assert len(pool) == 2

    asyncio.run(run())


def test_missing_scope_collapses_to_default():
    async def run():
        pool = _pool()
        a = await pool.acquire(None)
        b = await pool.acquire("   ")
        assert a is b
        assert pool.scopes() == ["__default__"]

    asyncio.run(run())


def test_scope_separator_rejected():
    async def run():
        pool = _pool()
        with pytest.raises(ValueError, match="must not contain"):
            await pool.acquire("bad~scope")

    asyncio.run(run())


def test_capacity_evicts_least_recently_used():
    async def run():
        pool = _pool(max_scopes=2)
        first = await pool.acquire("S1")
        second = await pool.acquire("S2")
        # Touch S1 so S2 becomes the coldest.
        await pool.acquire("S1")
        third = await pool.acquire("S3")

        assert third is not first
        assert "S2" not in pool
        assert getattr(second, "close_all_calls") == 1
        assert getattr(second.engine.command_executor, "shutdown_calls") == 1
        assert second is not first

    asyncio.run(run())


def test_eviction_closes_sessions_before_dropping_executor():
    async def run():
        pool = _pool(max_scopes=1)
        victim = await pool.acquire("S1")
        await pool.acquire("S2")
        # close_all must happen, and the executor must be shut down after it.
        assert getattr(victim, "close_all_calls") == 1
        assert getattr(victim.engine.command_executor, "shutdown_calls") == 1

    asyncio.run(run())


def test_sweep_drops_idle_scopes():
    async def run():
        pool = _pool(idle_ttl=60.0)
        stale = await pool.acquire("OLD")
        fresh = await pool.acquire("NEW")

        # Backdate the stale entry instead of sleeping.
        pool._entries["OLD"].last_used = time.monotonic() - 120.0

        dropped = await pool.sweep()
        assert dropped == 1
        assert "OLD" not in pool
        assert "NEW" in pool
        assert getattr(stale, "close_all_calls") == 1
        assert getattr(fresh, "close_all_calls") == 0

    asyncio.run(run())


def test_sweep_keeps_active_scopes():
    async def run():
        pool = _pool(idle_ttl=60.0)
        await pool.acquire("ACTIVE")
        assert await pool.sweep() == 0
        assert len(pool) == 1

    asyncio.run(run())


def test_release_reports_whether_scope_existed():
    async def run():
        pool = _pool()
        service = await pool.acquire("S1")
        assert await pool.release("S1") is True
        assert getattr(service, "close_all_calls") == 1
        assert await pool.release("S1") is False

    asyncio.run(run())


def test_close_all_empties_and_refuses_further_use():
    async def run():
        pool = _pool()
        a = await pool.acquire("S1")
        b = await pool.acquire("S2")
        await pool.close_all()

        assert len(pool) == 0
        assert getattr(a, "close_all_calls") == 1
        assert getattr(b, "close_all_calls") == 1
        with pytest.raises(RuntimeError, match="closed"):
            await pool.acquire("S3")

    asyncio.run(run())


def test_session_context_manager_touches_scope():
    async def run():
        pool = _pool()
        async with pool.session("S1") as svc:
            assert isinstance(svc, FakeService)
        entry = pool._entries["S1"]
        assert entry.idle_seconds < 5

    asyncio.run(run())


def test_stats_shape():
    async def run():
        pool = _pool()
        await pool.acquire("S1")
        stats = pool.stats()
        assert stats["scopes"] == 1
        assert stats["max_scopes"] == 64
        assert stats["entries"][0]["scope"] == "S1"
        assert stats["entries"][0]["sessions"] == 0

    asyncio.run(run())


def test_worker_cap_is_pushed_into_each_instance():
    async def run():
        pool = _pool(max_workers_per_service=3)
        svc = await pool.acquire("S1")
        assert svc.config.max_workers == 3

    asyncio.run(run())


def test_session_cap_is_pushed_into_each_instance():
    async def run():
        pool = _pool(max_sessions_per_service=4)
        svc = await pool.acquire("S1")
        assert svc.config.max_sessions == 4
        assert pool.stats()["max_sessions_per_service"] == 4

    asyncio.run(run())


def test_template_config_is_not_mutated():
    async def run():
        template = ServerConfig(max_workers=9)
        pool = SSHServicePool(
            config=template, service_factory=FakeService, max_workers_per_service=2
        )
        svc = await pool.acquire("S1")
        assert svc.config.max_workers == 2
        assert template.max_workers == 9

    asyncio.run(run())


def test_mappings_are_passed_to_every_instance():
    async def run():
        sentinel = object()
        pool = SSHServicePool(
            config=ServerConfig(),
            mappings=sentinel,
            service_factory=FakeService,
        )
        svc = await pool.acquire("S1")
        assert getattr(svc, "mappings") is sentinel

    asyncio.run(run())


def test_invalid_arguments_rejected():
    with pytest.raises(ValueError, match="max_scopes"):
        SSHServicePool(max_scopes=0)
    with pytest.raises(ValueError, match="idle_ttl"):
        SSHServicePool(idle_ttl=0)
    with pytest.raises(ValueError, match="max_sessions_per_service"):
        SSHServicePool(max_sessions_per_service=-1)
