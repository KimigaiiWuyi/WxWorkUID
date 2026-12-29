"""WxWorkUID 运行时安全守卫：敏感路径上传拦截、敏感参数/Token 脱敏与临时缓存 TTL 清理。"""

from __future__ import annotations

import re
import time
import shutil
from pathlib import Path
from urllib.parse import urlsplit
from collections.abc import Sequence

_BLOCKED_EXTENSIONS = frozenset(
    {
        ".db",
        ".sqlite",
        ".sqlite3",
        ".key",
        ".pem",
        ".p12",
        ".pfx",
        ".crt",
        ".cer",
        ".env",
        ".token",
        ".secret",
        ".enc",
    }
)
_BLOCKED_SUFFIXES = (
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
)
_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
_BLOCKED_FILENAMES = frozenset(
    {
        "config.json",
        "core_config.json",
        "credentials",
        "credentials.json",
        "credentials.enc",
        "auth.json",
        "token.json",
        "cookies.json",
        "sessions.json",
        "mcp.json",
        "mcp_servers.json",
        "mcp_config.json",
        "qdrant_configs.json",
        "webconsole_sessions.json",
        "webconsole_github.json",
        "webconsole_github_stars.json",
        "repos.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        ".netrc",
        ".pypirc",
        ".npmrc",
        ".git-credentials",
    }
)
_BLOCKED_JSON_SUFFIXES = ("_config.json", "_configs.json")
_BLOCKED_DIR_PARTS = frozenset(
    {
        "cli_profiles",
        "ai_core",
        "session_logs",
        "logs",
        "memory",
        "http_traces",
        "traces",
        "backup",
        "gscore_backup_path",
        "configs",
        "plugins_configs",
        "webconsole_live_chat",
        "openai_config",
        "anthropic_config",
        "gemini_config",
        "vertex_config",
        "mcp_configs",
        "mem_db",
        "qdrant",
        ".ssh",
        ".aws",
        ".gnupg",
        ".git",
    }
)
_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata.goog",
        "fd00:ec2::254",
    }
)
_SECRET_FLAGS = frozenset({"--secret", "--token", "--password"})
_TOKEN_QUERY_RE = re.compile(r"([?&](?:token|secret|access_token)=)([^&\s'\"]+)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._-]+)", re.IGNORECASE)


class UnsafePathError(ValueError):
    """拒绝读取或上传受保护的宿主敏感路径。"""


def _is_under_dir(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _is_system_sensitive_path(resolved: Path) -> bool:
    parts_low = tuple(part.lower() for part in resolved.parts)
    if len(parts_low) >= 2 and parts_low[0] == "/" and parts_low[1] in ("etc", "proc", "sys"):
        return True
    if len(parts_low) >= 3 and parts_low[1] == "windows" and parts_low[2] in ("system32", "syswow64"):
        return True
    return False


def validate_safe_host_file(
    raw_path: str | Path,
    *,
    allowed_roots: Sequence[Path] = (),
    extra_allowed_roots: Sequence[Path] = (),
) -> Path:
    """校验待上传/读取的本地文件路径，阻断宿主密钥、数据库与配置文件外泄。"""
    cleaned = str(raw_path).strip()
    if not cleaned:
        raise UnsafePathError("文件路径不能为空")
    try:
        resolved = Path(cleaned).resolve()
    except OSError as exc:
        raise UnsafePathError(f"无法解析文件路径: {exc}") from exc

    name_low = resolved.name.lower()
    if name_low not in _SAFE_ENV_TEMPLATES:
        if (
            name_low == ".env"
            or name_low.startswith(".env.")
            or resolved.suffix.lower() in _BLOCKED_EXTENSIONS
            or any(name_low.endswith(s) for s in _BLOCKED_SUFFIXES)
        ):
            raise UnsafePathError(f"出于安全策略禁止上传敏感类型文件: {resolved.name}")
        if name_low in _BLOCKED_FILENAMES or any(name_low.endswith(s) for s in _BLOCKED_JSON_SUFFIXES):
            raise UnsafePathError(f"出于安全策略禁止上传宿主配置文件: {resolved.name}")

    if _is_system_sensitive_path(resolved):
        raise UnsafePathError("出于安全策略禁止访问系统敏感目录")

    parent_parts_low = {part.lower() for part in resolved.parent.parts}
    blocked_hit = parent_parts_low & _BLOCKED_DIR_PARTS
    if blocked_hit:
        raise UnsafePathError(f"出于安全策略禁止访问受保护目录（{sorted(blocked_hit)[0]}）")

    if allowed_roots:
        permitted: list[Path] = []
        for root in (*allowed_roots, *extra_allowed_roots):
            try:
                permitted.append(root.resolve())
            except OSError:
                continue
        if not any(_is_under_dir(resolved, root) for root in permitted):
            raise UnsafePathError("文件路径不在允许上传的白名单目录内（可在 cli_upload_allowed_dirs 中配置）")

    return resolved


def redact_cli_argv(argv: Sequence[str]) -> tuple[str, ...]:
    """对 CLI 参数中的 --secret / --token / --password 脱敏，避免异常或日志泄漏明文。"""
    out: list[str] = []
    mask_next = False
    for token in argv:
        if mask_next:
            out.append("***")
            mask_next = False
            continue
        low = token.lower()
        if low in _SECRET_FLAGS:
            out.append(token)
            mask_next = True
            continue
        matched_eq = False
        for flag in _SECRET_FLAGS:
            prefix = f"{flag}="
            if low.startswith(prefix):
                out.append(f"{token[: len(prefix)]}***")
                matched_eq = True
                break
        if not matched_eq:
            out.append(token)
    return tuple(out)


def redact_url_tokens(text: str) -> str:
    """打码 URL 查询参数与异常文本中的 token/secret/Bearer 凭据。"""
    if not text:
        return text
    masked = _TOKEN_QUERY_RE.sub(r"\1***", text)
    return _BEARER_RE.sub(r"\1***", masked)


def is_blocked_metadata_url(url: str) -> bool:
    """阻断云元数据内网地址，防出站媒体拉取触发元数据 SSRF。"""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host in _BLOCKED_METADATA_HOSTS


def cleanup_expired_temp_paths(roots: Sequence[Path], *, max_age_hours: int) -> int:
    """清理下载目录与解密媒体缓存中超过 TTL 的过期文件/子目录，返回清理条目数。"""
    if max_age_hours <= 0:
        return 0
    cutoff = time.time() - float(max_age_hours) * 3600.0
    removed = 0
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed += 1
            except OSError:
                continue
    return removed
