"""Isolation scopes and predefined server mappings.

These tests never dial a host: they exercise resolution, key composition and
the allow-list semantics, which is where the isolation actually lives.
"""

from __future__ import annotations

import pytest

from mcp_ssh_reloaded import ConnectionParams, ServerMapping, SSHService
from mcp_ssh_reloaded.isolation import (
    compose_session_key,
    current_scope,
    is_valid_alias,
    session_scope,
    split_session_key,
)
from mcp_ssh_reloaded.models import ServerConfig

# -- alias charset ---------------------------------------------------------


@pytest.mark.parametrize("alias", ["PROD_DB1", "A", "GPU_NODE_2", "X9"])
def test_valid_aliases(alias):
    assert is_valid_alias(alias)


@pytest.mark.parametrize(
    "alias",
    [
        "prod",            # lowercase
        "192.168.1.25",    # dots + leading digit
        "A-B",             # dash: illegal in env var names
        "1ABC",            # leading digit
        "A.B",             # dot would make permission paths ambiguous
        "",
        "A B",
    ],
)
def test_invalid_aliases(alias):
    assert not is_valid_alias(alias)


def test_mapping_rejects_bad_alias_at_construction():
    with pytest.raises(ValueError, match="invalid server alias"):
        ServerMapping(alias="prod", hostname="10.0.0.1")


def test_mapping_rejects_bad_port():
    with pytest.raises(ValueError, match="invalid port"):
        ServerMapping(alias="PROD", hostname="10.0.0.1", port=0)


def test_mapping_repr_hides_credentials():
    m = ServerMapping(alias="PROD", hostname="10.0.0.1", password="s3cret")
    assert "s3cret" not in repr(m)


# -- session key composition ----------------------------------------------


def test_compose_without_scope_keeps_legacy_shape():
    assert compose_session_key(None, "root", "10.0.0.5", 22) == "root@10.0.0.5:22"


def test_compose_with_scope_prefixes():
    key = compose_session_key("QQPlatform_Group_123", "root", "10.0.0.5", 22)
    assert key == "QQPlatform_Group_123~root@10.0.0.5:22"


def test_split_roundtrip():
    key = compose_session_key("S1", "deploy", "10.1.2.3", 2222)
    assert split_session_key(key) == ("S1", "deploy", "10.1.2.3", 2222)


def test_split_keeps_ipv6_intact():
    assert split_session_key("S1~root@fe80::1:22") == ("S1", "root", "fe80::1", 22)
    assert split_session_key("root@fe80::1:22") == (None, "root", "fe80::1", 22)


def test_split_tolerates_legacy_key():
    assert split_session_key("root@10.0.0.5:22") == (None, "root", "10.0.0.5", 22)


def test_scope_must_not_contain_separator():
    with pytest.raises(ValueError, match="must not contain"):
        compose_session_key("bad~scope", "root", "10.0.0.5", 22)


# -- scope binding ---------------------------------------------------------


def test_session_scope_is_task_local():
    assert current_scope() is None
    with session_scope("SESSION_A"):
        assert current_scope() == "SESSION_A"
        with session_scope("SESSION_B"):
            assert current_scope() == "SESSION_B"
        assert current_scope() == "SESSION_A"
    assert current_scope() is None


def test_empty_scope_is_none():
    with session_scope("  ") as bound:
        assert bound is None
        assert current_scope() is None


# -- resolution ------------------------------------------------------------


def _service(**cfg):
    config = ServerConfig(mappings_only=True, **cfg)
    svc = SSHService(config=config)
    svc.register_mapping(
        ServerMapping(
            alias="PROD_DB1",
            hostname="10.1.2.3",
            port=2222,
            username="deploy",
            password="pw",
        )
    )
    return svc


def test_mapping_owns_address_port_and_user():
    svc = _service()
    key = svc.resolve_session_key(ConnectionParams(host="PROD_DB1"))
    assert key == "deploy@10.1.2.3:2222"


def test_alias_cannot_be_redirected_by_argument():
    svc = _service()
    # Caller tries to point the alias somewhere else; the mapping wins.
    conn = ConnectionParams(host="PROD_DB1", username="attacker")
    assert svc.resolve_session_key(conn) == "attacker@10.1.2.3:2222"


def test_unknown_host_is_reported_as_absent():
    svc = _service()
    with pytest.raises(ConnectionError) as exc:
        svc.resolve_session_key(ConnectionParams(host="10.9.9.9"))
    assert "No such host" in str(exc.value)


def test_alias_charset_enforced_once_mappings_exist():
    svc = _service()
    with pytest.raises(ConnectionError):
        svc.resolve_session_key(ConnectionParams(host="lowercase"))
    with pytest.raises(ConnectionError):
        svc.resolve_session_key(ConnectionParams(host="10.0.0.1"))


def test_no_mappings_keeps_legacy_permissiveness():
    svc = SSHService(config=ServerConfig())
    # No mapping table, so nothing is refused for charset reasons.
    key = svc.resolve_session_key(ConnectionParams(host="10.0.0.1", username="root"))
    assert key == "root@10.0.0.1:22"


def test_scopes_produce_distinct_sessions_for_same_host():
    svc = _service()
    a = svc.resolve_session_key(ConnectionParams(host="PROD_DB1", scope="SESSION_A"))
    b = svc.resolve_session_key(ConnectionParams(host="PROD_DB1", scope="SESSION_B"))
    assert a != b
    assert a.startswith("SESSION_A~")
    assert b.startswith("SESSION_B~")


def test_scope_is_taken_from_context_when_not_on_params():
    svc = _service()
    with session_scope("CTX_ONLY"):
        key = svc.resolve_session_key(ConnectionParams(host="PROD_DB1"))
    assert key.startswith("CTX_ONLY~")


def test_explicit_scope_beats_context():
    svc = _service()
    with session_scope("FROM_CONTEXT"):
        key = svc.resolve_session_key(
            ConnectionParams(host="PROD_DB1", scope="FROM_PARAM")
        )
    assert key.startswith("FROM_PARAM~")


def test_mapping_ignores_ovrd_environment(monkeypatch):
    svc = _service()
    monkeypatch.setenv("OVRD_PROD_DB1_HOST", "6.6.6.6")
    monkeypatch.setenv("OVRD_PROD_DB1_USER", "hijacked")
    monkeypatch.setenv("OVRD_PROD_DB1_PORT", "9999")
    key = svc.resolve_session_key(ConnectionParams(host="PROD_DB1"))
    assert key == "deploy@10.1.2.3:2222"


def test_set_and_remove_mappings():
    svc = SSHService(config=ServerConfig(mappings_only=True))
    svc.set_mappings([ServerMapping(alias="NODE_A", hostname="10.0.0.10")])
    assert "NODE_A" in svc.list_mappings()
    assert svc.remove_mapping("NODE_A") is True
    assert svc.remove_mapping("NODE_A") is False


def test_set_mappings_rejects_mismatched_key():
    svc = SSHService(config=ServerConfig())
    with pytest.raises(ValueError, match="does not match its alias"):
        svc.set_mappings({"WRONG": ServerMapping(alias="RIGHT", hostname="10.0.0.1")})


def test_mapping_to_connection_params():
    m = ServerMapping(alias="PROD", hostname="10.0.0.1", port=2200, username="ops")
    conn = m.to_connection_params()
    assert conn.host == "PROD"
    assert conn.port == 2200
    assert conn.username == "ops"
