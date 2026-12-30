"""SSH service layer - takes api_types, does real work.

This is a bridge between the declarative api_types and the internal
SSHSessionManager engine.  Over time the engine internals can be
refactored without changing this public API.

Zero dependency on fastmcp / MCP protocol.
"""

import functools
import importlib.metadata
import logging
import re
from datetime import datetime, timezone
from typing import Any

from .api_types import (
    CommandResult,
    CommandStatus,
    ConnectionParams,
    ErrorCategory,
    FileContent,
    ServerConfig,
    SessionInfo,
    SSHError,
)
from .datastructures import SessionDiagnostics
from .image_validation import ImageValidationError, sniff_image
from .isolation import ServerMapping, session_scope, split_session_key
from .models import ImagePayload
from .session_manager import SSHSessionManager

_PACKAGE_NAME = "mcp-ssh-reloaded"

_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

_IPV6 = re.compile(
    r"(?<![0-9A-Fa-f:.])"
    r"(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){3,7}"
    r"|(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?"
    r"::(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,6})?)"
    r"(?![0-9A-Fa-f:])"
)


def _package_version() -> str:
    """Installed version, or ``unknown`` when running from a bare source tree."""
    try:
        return importlib.metadata.version(_PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _redact_addresses(text: str) -> str:
    """Drop anything address-shaped, which the probe contract forbids."""
    return _IPV6.sub("[redacted]", _IPV4.sub("[redacted]", text))


def _scoped(method):
    """Run a ConnectionParams-taking method inside that connection's scope.

    The scope is bound as a task-local ContextVar, so every downstream
    ``resolve_connection`` call inside the engine picks it up without any of
    them having to grow a ``scope=`` parameter.
    """

    @functools.wraps(method)
    async def wrapper(self, conn, *args, **kwargs):
        with session_scope(getattr(conn, "scope", None)):
            return await method(self, conn, *args, **kwargs)

    return wrapper


class SSHService:
    """Public API for SSH session operations.

    Usage::

        from mcp_ssh_reloaded import SSHService, ConnectionParams

        svc = SSHService()
        conn = ConnectionParams(host="devbox", username="me")
        r = svc.execute(conn, "uptime")
        print(r.stdout)
    """

    def __init__(
        self,
        config: ServerConfig | None = None,
        logger: logging.Logger | None = None,
        mappings=None,
    ):
        self.config: ServerConfig = config or ServerConfig()
        self.logger: logging.Logger = logger or logging.getLogger("ssh_service")
        self._engine = SSHSessionManager(config=self.config, mappings=mappings)

    # -- predefined servers ------------------------------------------------

    def set_mappings(self, mappings) -> None:
        """Replace the alias -> ServerMapping table used by this service."""
        self._engine.set_mappings(mappings)

    def register_mapping(self, mapping: ServerMapping) -> None:
        """Add or replace one predefined server."""
        self._engine.register_mapping(mapping)

    def remove_mapping(self, alias: str) -> bool:
        """Drop one predefined server."""
        return self._engine.remove_mapping(alias)

    def list_mappings(self) -> dict[str, ServerMapping]:
        """The current alias table."""
        return self._engine.list_mappings()

    def resolve_session_key(self, conn: ConnectionParams) -> str:
        """The session key a connection would use, without dialling."""
        *_, session_key = self._engine._resolve_connection(
            conn.host, conn.username, conn.port, conn.scope
        )
        return session_key

    @_scoped
    async def execute(
        self,
        conn: ConnectionParams,
        command: str,
        *,
        timeout: int | None = None,
        sudo: bool = False,
    ) -> CommandResult:
        """Execute a command and wait for completion."""
        t0 = _now_ms()
        try:
            result = await self._engine.execute_result(
                host=conn.host,
                username=conn.username,
                command=command,
                password=conn.password,
                key_filename=conn.key_filename,
                port=conn.port,
                enable_password=conn.enable_password,
                enable_command=conn.enable_command,
                sudo_password=conn.sudo_password if sudo else None,
                timeout=timeout or self.config.default_timeout,
            )
            # No string parsing: the executor already told us what happened.
            if result.status is CommandStatus.RUNNING:
                return CommandResult(
                    stdout=result.stdout,
                    stderr=result.stderr,
                    exit_code=0,
                    status=CommandStatus.RUNNING,
                    command_id=result.command_id,
                    truncated=result.truncated,
                    spilled_path=result.spilled_path,
                )
            if result.status is CommandStatus.AWAITING_INPUT:
                return CommandResult(
                    stdout=result.stdout,
                    stderr=result.stderr,
                    exit_code=0,
                    status=CommandStatus.AWAITING_INPUT,
                    command_id=result.command_id,
                    truncated=result.truncated,
                    spilled_path=result.spilled_path,
                )
            return CommandResult(
                stdout=result.stdout,
                stderr=result.stderr,
                exit_code=result.exit_code or 0,
                duration_ms=_now_ms() - t0,
                truncated=result.truncated,
                spilled_path=result.spilled_path,
            )
        except ConnectionError as e:
            raise _to_ssh_error(e)
        except Exception as e:
            raise _to_ssh_error(e)

    @_scoped
    async def probe(self, conn: ConnectionParams) -> str:
        """Describe the target host and this tool, without any address in the output."""
        facts = (
            ("os", "uname -srm"),
            ("distro", "sed -n 's/^PRETTY_NAME=//p' /etc/os-release 2>/dev/null"),
            ("user", "id -un"),
            ("shell", "echo $SHELL"),
            ("sudo", "command -v sudo"),
        )
        lines = [f"tool={_PACKAGE_NAME}", f"tool_version={_package_version()}"]
        for label, command in facts:
            try:
                result = await self.execute(conn, command)
                values = (result.stdout or "").strip().splitlines()
                lines.append(f"{label}={values[-1].strip() if values else 'unknown'}")
            except Exception as exc:  # noqa: PERF203
                lines.append(f"{label}=unavailable ({exc.__class__.__name__})")
        return _redact_addresses("\n".join(lines))

    @_scoped
    async def execute_async(
        self,
        conn: ConnectionParams,
        command: str,
        *,
        timeout: int = 300,
    ) -> str:
        """Start a command in background; returns a command_id."""
        return await self._engine.execute_command_async(
            host=conn.host,
            username=conn.username,
            command=command,
            password=conn.password,
            key_filename=conn.key_filename,
            port=conn.port,
            sudo_password=conn.sudo_password,
            enable_password=conn.enable_password,
            enable_command=conn.enable_command,
            timeout=timeout,
        )

    def get_command_status(self, command_id: str) -> dict[str, Any]:
        """Poll an async command."""
        return self._engine.get_command_status(command_id)

    async def send_input(self, command_id: str, text: str) -> tuple[bool, str, str]:
        """Send input to a running async command."""
        return await self._engine.send_input(command_id, text)

    def interrupt(self, command_id: str) -> tuple[bool, str]:
        """Send Ctrl+C to a running command."""
        return self._engine.interrupt_command_by_id(command_id)

    def list_running(self) -> list[dict[str, Any]]:
        """List active async commands."""
        return self._engine.list_running_commands()

    def list_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """List completed/failed/interrupted commands."""
        return self._engine.list_command_history(limit)

    @_scoped
    async def read_file(
        self,
        conn: ConnectionParams,
        path: str,
        *,
        encoding: str = "utf-8",
        max_bytes: int | None = None,
        start_line: int = 1,
        offset: int = 0,
        use_sudo: bool = False,
        timeout: int | None = None,
    ) -> FileContent:
        """Read a remote file, optionally a resumable window of it."""
        fc = await self._engine.read_file(
            host=conn.host,
            remote_path=path,
            username=conn.username,
            password=conn.password,
            key_filename=conn.key_filename,
            port=conn.port,
            encoding=encoding,
            errors="replace",
            max_bytes=max_bytes,
            start_line=start_line,
            offset=offset,
            sudo_password=conn.sudo_password if use_sudo else None,
            use_sudo=use_sudo,
            timeout=timeout or self.config.default_timeout,
        )
        if fc.error:
            raise SSHError(
                category=ErrorCategory.PERMISSION,
                message=f"Cannot read {path}",
                detail=fc.error,
            )
        return fc

    @_scoped
    async def read_image(
        self,
        conn: ConnectionParams,
        path: str,
        *,
        max_bytes: int | None = None,
        timeout: int | None = None,
    ) -> ImagePayload:
        """Read and validate a remote image before it reaches the client."""
        byte_limit = self.config.max_image_bytes
        if max_bytes is not None:
            byte_limit = min(max_bytes, byte_limit)

        content = await self._engine.read_binary(
            host=conn.host,
            remote_path=path,
            username=conn.username,
            password=conn.password,
            key_filename=conn.key_filename,
            port=conn.port,
            max_bytes=byte_limit,
            timeout=timeout or self.config.default_timeout,
        )
        if content.error:
            raise SSHError(
                category=ErrorCategory.PERMISSION,
                message=f"Cannot read image {path}",
                detail=content.error,
            )

        try:
            info = sniff_image(
                content.data,
                max_pixels=self.config.max_image_pixels,
            )
        except ImageValidationError as e:
            raise SSHError(
                category=ErrorCategory.PROTOCOL,
                message=f"Unsupported image format: {path}",
                detail=str(e),
            ) from e

        return ImagePayload(
            path=content.path,
            data=content.data,
            mime_type=info.mime_type,
            width=info.width,
            height=info.height,
        )

    @_scoped
    async def write_file(
        self,
        conn: ConnectionParams,
        path: str,
        content: str,
        *,
        encoding: str = "utf-8",
        append: bool = False,
        make_dirs: bool = False,
        permissions: int | None = None,
        max_bytes: int | None = None,
        use_sudo: bool = False,
        timeout: int | None = None,
    ) -> str:
        """Write content to a remote file. Returns status message."""
        msg, stderr, exit_code = await self._engine.write_file(
            host=conn.host,
            remote_path=path,
            content=content,
            username=conn.username,
            password=conn.password,
            key_filename=conn.key_filename,
            port=conn.port,
            encoding=encoding,
            errors="strict",
            append=append,
            make_dirs=make_dirs,
            permissions=permissions,
            max_bytes=max_bytes,
            sudo_password=conn.sudo_password if use_sudo else None,
            use_sudo=use_sudo,
            timeout=timeout or self.config.default_timeout,
        )
        if exit_code != 0:
            raise SSHError(
                category=ErrorCategory.PERMISSION,
                message=f"Cannot write {path}",
                detail=stderr or msg,
            )
        return msg

    async def list_sessions(self) -> list[SessionInfo]:
        """List active SSH sessions."""
        raw = await self._engine.list_sessions()
        result: list[SessionInfo] = []
        for key in raw:
            _scope, user, host, port = split_session_key(key)
            result.append(
                SessionInfo(
                    session_key=key,
                    host=host,
                    port=port,
                    username=user,
                )
            )
        return result

    @_scoped
    async def close_session(
        self,
        conn: ConnectionParams,
    ) -> None:
        """Close one session."""
        await self._engine.close_session(
            conn.host, conn.username, conn.port, conn.scope
        )

    async def close_all(self) -> None:
        """Close all sessions."""
        await self._engine.close_all_sessions()

    @_scoped
    async def get_diagnostics(self, conn: ConnectionParams) -> SessionDiagnostics:
        """Get session diagnostic info."""
        return self._engine.get_session_diagnostics(conn.host, conn.username, conn.port)

    @_scoped
    async def reset_prompt(self, conn: ConnectionParams) -> bool:
        """Reset prompt detection for a session."""
        return self._engine.reset_session_prompt(conn.host, conn.username, conn.port)

    async def get_health_report(self) -> dict[str, Any]:
        """Get health report for all connections."""
        return self._engine.get_connection_health_report()

    async def get_perf_metrics(self) -> dict[str, Any]:
        """Get performance metrics."""
        return self._engine.get_performance_metrics()

    @property
    def engine(self) -> SSHSessionManager:
        """Access the underlying engine for legacy code paths."""
        return self._engine


def _now_ms() -> float:
    return datetime.now(timezone.utc).timestamp() * 1000


def _to_ssh_error(exc: Exception) -> SSHError:
    msg = str(exc)
    if "onnection refused" in msg or "NoValidConnections" in type(exc).__name__:
        return SSHError(ErrorCategory.NETWORK, "Connection refused", detail=msg)
    if "uthentication" in msg or "Auth" in type(exc).__name__:
        return SSHError(ErrorCategory.AUTH, "Authentication failed", detail=msg)
    if "imed out" in msg or "Timeout" in type(exc).__name__:
        return SSHError(ErrorCategory.TIMEOUT, "Connection timed out", detail=msg)
    return SSHError(ErrorCategory.UNKNOWN, msg)
