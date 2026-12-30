"""Per-instance session cap.

The cap is enforced where sessions are actually created, so these tests drive
the connection manager with a fake paramiko client: no socket is opened, but
the create/reuse paths run for real.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar, cast

import pytest

from mcp_ssh_reloaded.models import ServerConfig
from mcp_ssh_reloaded.session_manager import SSHSessionManager


class _FakeClient:
    """Minimal stand-in for paramiko.SSHClient."""

    created: ClassVar[list[_FakeClient]] = []

    def __init__(self) -> None:
        self.closed = False
        _FakeClient.created.append(self)

    def set_missing_host_key_policy(self, policy) -> None:
        self.policy = policy

    def connect(self, **kwargs) -> None:
        self.kwargs = kwargs

    def get_transport(self):
        return None

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_clients():
    _FakeClient.created = []
    yield
    _FakeClient.created = []


@pytest.fixture
def fake_paramiko(monkeypatch):
    import mcp_ssh_reloaded.connection as connection_module

    monkeypatch.setattr(connection_module.paramiko, "SSHClient", _FakeClient)
    return connection_module


def _manager(**cfg) -> SSHSessionManager:
    return SSHSessionManager(config=ServerConfig(**cfg))


# -- the limiter in isolation ---------------------------------------------


def test_limit_disabled_by_default():
    async def run():
        sm = _manager()
        sm.registry.sessions["a@h1:22"] = cast(Any, object())
        sm.registry.sessions["b@h2:22"] = cast(Any, object())
        # No cap configured: nothing is refused.
        sm.connection._enforce_session_limit("c@h3:22")

    asyncio.run(run())


def test_limit_refuses_a_new_session_at_capacity():
    async def run():
        sm = _manager(max_sessions=1)
        sm.registry.sessions["a@h1:22"] = cast(Any, object())
        with pytest.raises(ConnectionError, match="session limit reached"):
            sm.connection._enforce_session_limit("b@h2:22")

    asyncio.run(run())


def test_existing_session_never_counts_twice():
    async def run():
        sm = _manager(max_sessions=1)
        sm.registry.sessions["a@h1:22"] = cast(Any, object())
        # Reuse of an existing key must not be mistaken for a new session,
        # otherwise a long conversation locks itself out of its own shell.
        sm.connection._enforce_session_limit("a@h1:22")

    asyncio.run(run())


def test_limit_allows_up_to_the_cap():
    async def run():
        sm = _manager(max_sessions=2)
        sm.registry.sessions["a@h1:22"] = cast(Any, object())
        sm.connection._enforce_session_limit("b@h2:22")
        sm.registry.sessions["b@h2:22"] = cast(Any, object())
        with pytest.raises(ConnectionError, match="session limit reached"):
            sm.connection._enforce_session_limit("c@h3:22")

    asyncio.run(run())


# -- through the real create path -----------------------------------------


def test_create_path_enforces_the_cap(fake_paramiko):
    async def run():
        sm = _manager(max_sessions=1)
        await sm.get_or_create_session("NODE_A")
        assert len(sm.registry.sessions) == 1

        with pytest.raises(ConnectionError, match="session limit reached"):
            await sm.get_or_create_session("NODE_B")

        # The refused attempt must not have left a half-built session behind.
        assert len(sm.registry.sessions) == 1
        await sm.close_all_sessions()

    asyncio.run(run())


def test_closing_a_session_frees_capacity(fake_paramiko):
    async def run():
        sm = _manager(max_sessions=1)
        await sm.get_or_create_session("NODE_A")
        await sm.close_session("NODE_A")
        assert len(sm.registry.sessions) == 0

        await sm.get_or_create_session("NODE_B")
        assert len(sm.registry.sessions) == 1
        await sm.close_all_sessions()

    asyncio.run(run())


def test_cap_is_per_instance_not_global(fake_paramiko):
    async def run():
        first = _manager(max_sessions=1)
        second = _manager(max_sessions=1)

        await first.get_or_create_session("NODE_A")
        # A different instance has its own registry, so its cap is untouched.
        await second.get_or_create_session("NODE_A")

        assert len(first.registry.sessions) == 1
        assert len(second.registry.sessions) == 1
        await first.close_all_sessions()
        await second.close_all_sessions()

    asyncio.run(run())
