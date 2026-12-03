"""Explicit, lazy transport for the Core identity-repair executor role."""

from __future__ import annotations

import importlib
import shlex
from typing import Any
from urllib.parse import urlsplit


_import_module = importlib.import_module
CONNECT_TIMEOUT_SECONDS = 3
STATEMENT_TIMEOUT_MS = 10_000
LOCK_TIMEOUT_MS = 2_000
_LIBPQ_KEYWORDS = frozenset(
    {
        "application_name",
        "channel_binding",
        "connect_timeout",
        "dbname",
        "gssencmode",
        "gsslib",
        "host",
        "hostaddr",
        "keepalives",
        "keepalives_count",
        "keepalives_idle",
        "keepalives_interval",
        "krbsrvname",
        "load_balance_hosts",
        "options",
        "password",
        "port",
        "replication",
        "sslcert",
        "sslcrl",
        "sslcrldir",
        "sslkey",
        "sslmode",
        "sslrootcert",
        "ssl_max_protocol_version",
        "ssl_min_protocol_version",
        "sslsni",
        "target_session_attrs",
        "tcp_user_timeout",
        "user",
    }
)


class IdentityRepairExecutorUnavailable(RuntimeError):
    """Raised when this optional capability is disabled."""


class IdentityRepairExecutorTransport:
    """Open a fresh executor-role connection only when ``execute`` is called."""

    def __init__(
        self,
        executor_dsn: str | None = None,
    ) -> None:
        self.disabled_reason: str | None = None
        self._dsn = executor_dsn
        if type(executor_dsn) is not str or not executor_dsn.strip():
            self.disabled_reason = "executor DSN is absent"
        elif not self._valid_dsn(executor_dsn):
            self.disabled_reason = "executor DSN is malformed"
        self._sdk = None
        if self.disabled_reason is None:
            try:
                self._sdk = _import_module("sdk.identity_repair_executor")
            except ImportError:
                self.disabled_reason = "identity-repair Core SDK is unavailable"
            if not self._valid_sdk(self._sdk):
                self._sdk = None
                self.disabled_reason = "identity-repair Core SDK is incompatible"

    @staticmethod
    def _valid_dsn(dsn: str) -> bool:
        value = dsn.strip()
        if "://" in value:
            if any(
                char.isspace() or ord(char) < 32 or ord(char) == 127
                for char in value
            ):
                return False
            scheme = value.split(":", 1)[0]
            if scheme not in {"postgresql", "postgres"}:
                return False
            try:
                parsed = urlsplit(value)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError:
                return False
            if not hostname or not hostname.strip():
                return False
            if port is not None and not 0 < port <= 65535:
                return False
            return True
        try:
            fields = shlex.split(value, posix=True)
        except ValueError:
            return False
        if not fields:
            return False
        seen: set[str] = set()
        for field in fields:
            if "=" not in field:
                return False
            key, field_value = field.split("=", 1)
            if key not in _LIBPQ_KEYWORDS or key in seen or not field_value:
                return False
            seen.add(key)
        return True

    @staticmethod
    def _valid_sdk(sdk: Any) -> bool:
        return all(
            (
                isinstance(getattr(sdk, "IdentityRepairApplyRequest", None), type),
                callable(getattr(sdk, "apply_identity_repair", None)),
                isinstance(
                    getattr(sdk, "ClaimIdentityRepairCommandRequest", None), type
                ),
                callable(getattr(sdk, "claim_identity_repair_command", None)),
                isinstance(
                    getattr(sdk, "ClaimIdentityRepairVerificationRequest", None), type
                ),
                callable(getattr(sdk, "claim_identity_repair_verification", None)),
                isinstance(
                    getattr(sdk, "FinalizeIdentityRepairVerificationRequest", None), type
                ),
                callable(getattr(sdk, "finalize_identity_repair_verification", None)),
                isinstance(
                    getattr(sdk, "RecoverIdentityRepairCommandRequest", None), type
                ),
                callable(getattr(sdk, "recover_identity_repair_command", None)),
            )
        )

    @property
    def enabled(self) -> bool:
        return self.disabled_reason is None

    def _disable(self, reason: str) -> None:
        self.disabled_reason = reason

    def _call(self, request: Any, request_type_name: str, operation_name: str) -> Any:
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request_type = getattr(self._sdk, request_type_name)
        if type(request) is not request_type:
            raise TypeError(f"request must be an exact {request_type_name}")
        try:
            psycopg2 = _import_module("psycopg2")
            conn = psycopg2.connect(
                self._dsn,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                options=(
                    f"-c statement_timeout={STATEMENT_TIMEOUT_MS} "
                    f"-c lock_timeout={LOCK_TIMEOUT_MS}"
                ),
            )
        except Exception as exc:
            self._disable("executor database connection unavailable")
            raise IdentityRepairExecutorUnavailable(self.disabled_reason) from exc
        try:
            conn.autocommit = False
            return getattr(self._sdk, operation_name)(conn, request)
        except Exception as exc:
            sqlstate = getattr(exc, "pgcode", None) or getattr(
                getattr(exc, "diag", None), "sqlstate", None
            )
            try:
                conn.rollback()
            except Exception:
                pass
            if sqlstate == "42883":
                self._disable("identity-repair migration function unavailable")
            elif sqlstate == "42501":
                self._disable("executor role lacks identity-repair permission")
            if self.disabled_reason is not None:
                raise IdentityRepairExecutorUnavailable(self.disabled_reason) from exc
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def execute(self, request: Any) -> Any:
        return self._call(
            request,
            "IdentityRepairApplyRequest",
            "apply_identity_repair",
        )

    def claim(self, request: Any) -> Any:
        return self._call(
            request,
            "ClaimIdentityRepairCommandRequest",
            "claim_identity_repair_command",
        )

    def claim_command(
        self,
        *,
        command_id: int,
        lease_id: str,
        lease_seconds: float | int,
    ) -> Any:
        """Construct the Core claim request without exposing the SDK to callers."""
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request = self._sdk.ClaimIdentityRepairCommandRequest(
            command_id=command_id,
            lease_id=lease_id,
            lease_seconds=lease_seconds,
        )
        return self.claim(request)

    def execute_apply(self, **request_fields: Any) -> Any:
        """Construct and execute the exact Core apply request."""
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request = self._sdk.IdentityRepairApplyRequest(**request_fields)
        return self.execute(request)

    def claim_verification(
        self,
        *,
        command_id: int,
        lease_id: str,
        lease_seconds: float | int,
    ) -> Any:
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request = self._sdk.ClaimIdentityRepairVerificationRequest(
            command_id=command_id,
            lease_id=lease_id,
            lease_seconds=lease_seconds,
        )
        return self._call(
            request,
            "ClaimIdentityRepairVerificationRequest",
            "claim_identity_repair_verification",
        )

    def finalize_verification(
        self,
        *,
        command_id: int,
        lease_id: str,
        verification_attempt: int,
        outcome: str,
        readiness_receipt: dict[str, Any],
        error_detail: str = "",
    ) -> Any:
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request = self._sdk.FinalizeIdentityRepairVerificationRequest(
            command_id=command_id,
            lease_id=lease_id,
            verification_attempt=verification_attempt,
            outcome=outcome,
            readiness_receipt=readiness_receipt,
            error_detail=error_detail,
        )
        return self._call(
            request,
            "FinalizeIdentityRepairVerificationRequest",
            "finalize_identity_repair_verification",
        )

    def recover_command(self, *, command_id: int) -> Any:
        if not self.enabled:
            raise IdentityRepairExecutorUnavailable(self.disabled_reason)
        request = self._sdk.RecoverIdentityRepairCommandRequest(command_id=command_id)
        return self._call(
            request,
            "RecoverIdentityRepairCommandRequest",
            "recover_identity_repair_command",
        )
