"""wecom-cli 完整适配子包。"""

from .binary import install_wecom_cli, resolve_wecom_cli, resolve_wecom_cli_sync
from .client import WeComCliClient, derive_resource_queue_key
from .models import (
    SchemaMethod,
    CliCallResult,
    SchemaService,
    WeComCliError,
    WeComIdentity,
    CliErrorDetail,
    CapabilityProbeItem,
    parse_identity_context,
)
from .security import (
    UnsafePathError,
    redact_cli_argv,
    redact_url_tokens,
    is_blocked_metadata_url,
    validate_safe_host_file,
    cleanup_expired_temp_paths,
)
from .services import WeComCliService
from .concurrency import AsyncRWLock, KeyedSerialQueue, ConcurrencyLimiter

__all__ = [
    "AsyncRWLock",
    "CapabilityProbeItem",
    "CliCallResult",
    "CliErrorDetail",
    "ConcurrencyLimiter",
    "KeyedSerialQueue",
    "SchemaMethod",
    "SchemaService",
    "UnsafePathError",
    "WeComCliClient",
    "WeComCliError",
    "WeComCliService",
    "WeComIdentity",
    "cleanup_expired_temp_paths",
    "derive_resource_queue_key",
    "install_wecom_cli",
    "is_blocked_metadata_url",
    "parse_identity_context",
    "redact_cli_argv",
    "redact_url_tokens",
    "resolve_wecom_cli",
    "resolve_wecom_cli_sync",
    "validate_safe_host_file",
]
