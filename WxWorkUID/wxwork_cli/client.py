"""wecom-cli 异步并发子进程客户端（读写隔离、按资源排队、隔离下载目录、绝不阻塞主进程）。"""

from __future__ import annotations

import os
import json
import uuid
import asyncio
from pathlib import Path
from datetime import datetime, timedelta
from collections.abc import Sequence

import msgspec

from gsuid_core.logger import logger

from .binary import install_wecom_cli, resolve_wecom_cli
from .models import (
    SchemaMethod,
    CliCallResult,
    SchemaService,
    WeComCliError,
    CliErrorDetail,
    CapabilityProbeItem,
)
from .security import UnsafePathError, redact_cli_argv, validate_safe_host_file
from .concurrency import AsyncRWLock, KeyedSerialQueue, ConcurrencyLimiter
from ..wxwork_config.config import DOWNLOADS_DIR, cli_upload_allowed_dirs
from ..wxwork_protocol.models import JsonValue, JsonObject, to_json_value

_META_KEYS = frozenset({"security_notice", "extra_identity_context"})
_READ_ONLY_VERBS = frozenset({"list", "get", "search", "whoami", "calculate", "download", "status"})
_PROFILE_EXCLUSIVE_ROOTS = frozenset({"auth", "cache"})
_OFFLOAD_JSON_THRESHOLD = 131072


class WeComCliClient:
    """封装单个企业微信机器人的高并发 wecom-cli 执行器。

    并发策略：
    - 只读操作与跨资源写操作并发执行，受 `ConcurrencyLimiter` 限制上限并 FIFO 排队。
    - 同一文档/会话/日程/待办/文件的写操作通过 `KeyedSerialQueue` 严格 FIFO 排队防冲突。
    - 凭据初始化、853004 令牌刷新、`cache clear` 与 `doctor` 获取 `AsyncRWLock` 写锁独占执行。
    - 全程使用异步子进程与 `asyncio.to_thread`，绝不阻塞主进程事件循环。
    """

    def __init__(
        self,
        *,
        bot_id: str,
        secret: str,
        config_dir: Path,
        binary_path: str = "",
        auto_install: bool = False,
        default_timeout: float = 60.0,
        max_concurrency: int = 8,
    ) -> None:
        self._bot_id = bot_id
        self._secret = secret
        self._config_dir = config_dir
        self._binary_override = binary_path
        self._auto_install = auto_install
        self._default_timeout = max(5.0, default_timeout)
        self._profile_rw = AsyncRWLock()
        self._resource_queue = KeyedSerialQueue()
        self._limiter = ConcurrencyLimiter(max_concurrency)
        self._auth_generation = 0
        self._authorized_cached = False
        self._resolved_binary: Path | None = None
        self._binary_lock = asyncio.Lock()

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def config_dir(self) -> Path:
        return self._config_dir

    def concurrency_stats(self) -> JsonObject:
        return {
            "max_concurrency": self._limiter.limit,
            "in_flight": self._limiter.in_flight,
            "queued": self._limiter.queued,
            "active_resource_queues": self._resource_queue.active_keys,
            "profile_readers": self._profile_rw.active_readers,
            "profile_writer_active": self._profile_rw.writer_active,
        }

    def update_runtime_options(
        self,
        *,
        binary_path: str,
        auto_install: bool,
        default_timeout: float,
        max_concurrency: int = 8,
    ) -> None:
        if binary_path != self._binary_override:
            self._resolved_binary = None
        self._binary_override = binary_path
        self._auto_install = auto_install
        self._default_timeout = max(5.0, default_timeout)
        self._limiter.set_limit(max_concurrency)

    async def resolve_binary(self) -> Path:
        cached = self._resolved_binary
        if cached is not None:
            if await asyncio.to_thread(cached.is_file):
                return cached
        async with self._binary_lock:
            cached = self._resolved_binary
            if cached is not None and await asyncio.to_thread(cached.is_file):
                return cached
            self._resolved_binary = None
            found = await resolve_wecom_cli(self._binary_override)
            if found is None and self._auto_install:
                ok, msg = await install_wecom_cli()
                if ok:
                    found = await resolve_wecom_cli(self._binary_override)
                else:
                    logger.warning(f"[WxWorkUID] 自动安装 wecom-cli 失败: {msg}")
            if found is None:
                raise WeComCliError(
                    ("wecom-cli",),
                    127,
                    CliErrorDetail(
                        code=893299,
                        error_type="BinaryNotFound",
                        message="未找到 wecom-cli 可执行文件",
                        instruction="请先执行 npm install -g @wecom/cli，或在插件配置中填写 wecom-cli 路径。",
                    ),
                )
            self._resolved_binary = found
            return found

    async def version(self) -> str:
        async with self._limiter.slot():
            res = await self._exec_raw(["--version"], timeout=15.0)
        if res.returncode != 0:
            raise WeComCliError(
                ("--version",),
                res.returncode,
                CliErrorDetail(code=res.returncode, error_type="VersionError", message=res.stderr or res.raw_stdout),
            )
        return res.raw_stdout.strip()

    async def auth_status(self) -> str:
        async with self._profile_rw.read():
            async with self._limiter.slot():
                res = await self._exec_raw(["auth", "show", "--status"], timeout=15.0)
        text = res.raw_stdout.strip().lower()
        if res.returncode == 0 and text in ("authorized", "unauthorized"):
            self._authorized_cached = text == "authorized"
            return text
        return "unknown"

    async def ensure_authorized(
        self,
        *,
        force_reinit: bool = False,
        expected_generation: int | None = None,
    ) -> bool:
        """在写锁保护下初始化凭据；并发刷新按 generation 合并，仅执行一次。"""
        if self._authorized_cached and not force_reinit:
            return True

        async with self._profile_rw.write():
            if expected_generation is not None and self._auth_generation != expected_generation:
                return True
            if self._authorized_cached and not force_reinit:
                return True
            if force_reinit:
                self._authorized_cached = False

            await asyncio.to_thread(self._config_dir.mkdir, parents=True, exist_ok=True)
            if not force_reinit:
                check_res = await self._exec_raw(["auth", "show", "--status"], timeout=15.0)
                if check_res.returncode == 0 and check_res.raw_stdout.strip().lower() == "authorized":
                    self._authorized_cached = True
                    return True

            if not self._bot_id or not self._secret:
                raise WeComCliError(
                    ("auth", "init"),
                    1,
                    CliErrorDetail(
                        code=893201,
                        error_type="AuthError",
                        message="缺少 BotID 或 Secret，无法初始化 wecom-cli 凭据",
                    ),
                )

            init_res = await self._exec_raw(
                ["auth", "init", "--bot-id", self._bot_id, "--secret", self._secret],
                timeout=30.0,
            )
            if not init_res.ok:
                init_res.require_ok()

            verify_res = await self._exec_raw(["auth", "show", "--status"], timeout=15.0)
            status = verify_res.raw_stdout.strip().lower()
            if verify_res.returncode != 0 or status != "authorized":
                raise WeComCliError(
                    ("auth", "show", "--status"),
                    1,
                    CliErrorDetail(
                        code=893201,
                        error_type="AuthError",
                        message=f"wecom-cli 授权初始化后状态异常: {status or 'unknown'}",
                    ),
                )
            self._authorized_cached = True
            self._auth_generation += 1
            # 预热冷目录的 discovery 缓存，避免首批并发调用在 Windows 上争写缓存文件。
            cache_dir = self._config_dir / "cache"
            if not await asyncio.to_thread(cache_dir.exists):
                await self._exec_raw(["schema", "list"], timeout=20.0)
            logger.info(f"[WxWorkUID] wecom-cli 凭据已就绪（bot_id={self._bot_id}）")
            return True

    async def call(
        self,
        command_path: Sequence[str],
        payload: JsonObject | None = None,
        *,
        extra_args: Sequence[str] = (),
        output_dir: Path | None = None,
        output_file: Path | None = None,
        dry_run: bool = False,
        page_count: int | None = None,
        page_delay_ms: int | None = None,
        timeout: float | None = None,
        require_auth: bool = True,
        isolate_download_dir: bool = False,
    ) -> CliCallResult:
        """并发执行任意 wecom-cli 子命令：读与跨资源写全并发，同资源写严格 FIFO 排队。"""
        parts = [part.strip() for part in command_path if part.strip()]
        if not parts:
            raise ValueError("command_path 不能为空")

        effective_output_dir = output_dir
        if effective_output_dir is not None and isolate_download_dir:
            effective_output_dir = effective_output_dir / f"dl_{uuid.uuid4().hex[:12]}"

        argv: list[str] = list(parts)
        if payload is not None:
            argv.extend(["--json", json.dumps(payload, ensure_ascii=False)])
        if extra_args:
            argv.extend(extra_args)
        if dry_run:
            argv.append("--dry-run")
        if page_count is not None and page_count > 0:
            argv.extend(["--page-count", str(page_count)])
        if page_delay_ms is not None and page_delay_ms >= 0:
            argv.extend(["--page-delay", str(page_delay_ms)])
        if effective_output_dir is not None:
            argv.extend(["--output-dir", str(effective_output_dir)])
        if output_file is not None:
            argv.extend(["--output", str(output_file)])

        # 上传/导入类命令在切工作目录前强制过宿主敏感路径守卫，阻断凭据/配置外泄。
        try:
            proc_cwd = await _resolve_subprocess_cwd_async(
                output_dir=effective_output_dir,
                output_file=output_file,
                payload=payload,
                allowed_upload_dirs=cli_upload_allowed_dirs(),
            )
        except UnsafePathError as exc:
            raise WeComCliError(
                redact_cli_argv(argv),
                1,
                CliErrorDetail(
                    code=893006,
                    error_type="UnsafePathBlocked",
                    message=str(exc),
                ),
            ) from exc

        run_timeout = timeout or self._default_timeout
        exclusive_profile = parts[0].lower() in _PROFILE_EXCLUSIVE_ROOTS
        resource_key = None if dry_run or exclusive_profile else derive_resource_queue_key(parts, payload)

        # 最外层先占同资源 FIFO 队列，再进入异步准备与读写锁，保证同资源写严格按提交顺序执行。
        async with self._resource_queue.hold(resource_key):
            if require_auth:
                await self.ensure_authorized()
            if effective_output_dir is not None:
                await asyncio.to_thread(effective_output_dir.mkdir, parents=True, exist_ok=True)
            if output_file is not None:
                await asyncio.to_thread(output_file.parent.mkdir, parents=True, exist_ok=True)

            async def _run_once() -> tuple[CliCallResult, int]:
                if exclusive_profile:
                    async with self._profile_rw.write():
                        async with self._limiter.slot():
                            gen = self._auth_generation
                            return await self._exec_raw(argv, timeout=run_timeout, cwd=proc_cwd), gen
                async with self._profile_rw.read():
                    async with self._limiter.slot():
                        gen = self._auth_generation
                        return await self._exec_raw(argv, timeout=run_timeout, cwd=proc_cwd), gen

            result, used_gen = await _run_once()
            if not result.ok and result.error is not None and result.error.code in (893201, 853004):
                if require_auth and self._bot_id and self._secret:
                    await self.ensure_authorized(force_reinit=True, expected_generation=used_gen)
                    result, _ = await _run_once()
            return result

    async def doctor(self, phases: str = "env,crypto,net", report_path: Path | None = None) -> CliCallResult:
        target = report_path if report_path is not None else self._config_dir / "doctor.json"
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        extra: list[str] = ["--phase", phases, "--out", str(target)]
        return await self.call(["doctor"], extra_args=extra, require_auth=False, timeout=30.0)

    async def schema_list(self) -> list[SchemaService]:
        res = await self.call(["schema", "list"], require_auth=True, timeout=30.0)
        data = res.require_ok()
        if not isinstance(data, list):
            return []
        services: list[SchemaService] = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            name = str(entry["name"]) if "name" in entry and isinstance(entry["name"], str) else ""
            if not name:
                continue
            desc = str(entry["description"]) if "description" in entry and isinstance(entry["description"], str) else ""
            skills_raw = entry["skills"] if "skills" in entry and isinstance(entry["skills"], list) else []
            skills = tuple(str(s) for s in skills_raw if isinstance(s, str))
            methods_raw = entry["methods"] if "methods" in entry and isinstance(entry["methods"], list) else []
            methods: list[SchemaMethod] = []
            for m in methods_raw:
                if not isinstance(m, dict):
                    continue
                m_name = str(m["name"]) if "name" in m and isinstance(m["name"], str) else ""
                m_desc = str(m["description"]) if "description" in m and isinstance(m["description"], str) else ""
                if m_name:
                    methods.append(SchemaMethod(name=m_name, description=m_desc))
            services.append(SchemaService(name=name, description=desc, skills=skills, methods=tuple(methods)))
        return services

    async def schema_get(self, method_name: str) -> CliCallResult:
        return await self.call(["schema", "get", method_name.strip()], require_auth=True, timeout=30.0)

    async def command_help(self, command_path: Sequence[str] = ()) -> str:
        argv = [*command_path, "--help"]
        async with self._profile_rw.read():
            async with self._limiter.slot():
                res = await self._exec_raw(argv, timeout=20.0)
        return res.raw_stdout or res.stderr

    async def cache_clear(self) -> CliCallResult:
        return await self.call(["cache", "clear"], require_auth=False, timeout=15.0)

    async def probe_capabilities(self) -> list[CapabilityProbeItem]:
        """并发执行只读安全请求，探测各业务能力授权与可用状态。"""
        now = datetime.now()
        begin_str = now.replace(hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
        end_str = (
            (now + timedelta(days=1))
            .replace(hour=23, minute=59, second=59, microsecond=0)
            .strftime("%Y-%m-%d %H:%M:%S")
        )
        probes: list[tuple[str, str, str, list[str], JsonObject | None]] = [
            ("identity", "用户信息", "identity", ["identity", "whoami"], None),
            ("message", "消息", "message", ["message", "aibot", "sessions", "list"], None),
            ("mail", "邮件", "mail", ["mail", "search"], {"limit": 1}),
            ("doc", "文档", "doc", ["doc", "search"], {"keywords": [""], "doc_types": ["doc"], "limit": 1}),
            ("todo", "待办", "todo", ["todo", "list"], {"limit": 1}),
            (
                "calendar",
                "日程",
                "calendar",
                ["calendar", "schedules", "list"],
                {"begin_time": begin_str, "end_time": end_str},
            ),
            ("disk", "微盘", "disk", ["disk", "files", "list"], {"limit": 1}),
            (
                "meeting",
                "会议",
                "meeting",
                ["meeting", "list"],
                {"begin_time": begin_str, "end_time": end_str},
            ),
            ("contact", "通讯录", "contact", ["contact", "users", "search"], {"keywords": "a"}),
        ]

        async def _run_one(
            key: str,
            title: str,
            service: str,
            cmd: list[str],
            payload: JsonObject | None,
        ) -> CapabilityProbeItem:
            res = await self.call(cmd, payload, timeout=20.0)
            if res.ok:
                return CapabilityProbeItem(key=key, title=title, service=service, status="authorized", detail="已授权")
            err = res.error
            if err is not None and err.is_unauthorized:
                return CapabilityProbeItem(
                    key=key,
                    title=title,
                    service=service,
                    status="unauthorized",
                    detail="未授权",
                    help_message=err.help_message,
                )
            if err is not None and err.code in (680218, 640027):
                return CapabilityProbeItem(
                    key=key,
                    title=title,
                    service=service,
                    status="authorized_limited",
                    detail=err.format_user_message(),
                )
            detail = err.format_user_message() if err is not None else "探测失败"
            return CapabilityProbeItem(key=key, title=title, service=service, status="error", detail=detail)

        await self.ensure_authorized()
        return list(await asyncio.gather(*(_run_one(*item) for item in probes)))

    async def _exec_raw(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        cwd: Path | None = None,
    ) -> CliCallResult:
        binary = await self.resolve_binary()
        await asyncio.to_thread(self._config_dir.mkdir, parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WECOM_CLI_CONFIG_DIR"] = str(self._config_dir)
        run_cwd = str(cwd) if cwd is not None and await asyncio.to_thread(cwd.is_dir) else None

        proc = await asyncio.create_subprocess_exec(
            str(binary),
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=run_cwd,
        )
        safe_cmd = redact_cli_argv(argv)
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return CliCallResult(
                ok=False,
                command=safe_cmd,
                returncode=-1,
                data=None,
                raw_stdout="",
                stderr="",
                error=CliErrorDetail(
                    code=893199,
                    error_type="TimeoutError",
                    message=f"wecom-cli 命令执行超时（>{timeout:.0f}s）",
                ),
            )
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        stdout = raw_out.decode("utf-8", errors="replace")
        stderr = raw_err.decode("utf-8", errors="replace").strip()
        returncode = proc.returncode if proc.returncode is not None else -1
        if len(stdout) >= _OFFLOAD_JSON_THRESHOLD:
            return await asyncio.to_thread(_parse_cli_output, safe_cmd, returncode, stdout, stderr)
        return _parse_cli_output(safe_cmd, returncode, stdout, stderr)


def derive_resource_queue_key(parts: Sequence[str], payload: JsonObject | None) -> str | None:
    """仅对同一目标资源的写操作返回串行排队键；只读与跨资源写返回 None（全并发）。"""
    if not parts:
        return None
    root = parts[0].lower()
    if root == "doctor":
        return "doctor:report"
    verb = parts[-1].lower()
    if root in ("identity", "schema", "contact") or verb in _READ_ONLY_VERBS:
        return None
    if payload is None:
        return None

    # 文档全系（doc/sheet/smartsheet/smartpage/slide）按 docid 串行防版本冲突。
    if root in ("doc", "sheet", "smartsheet", "smartpage", "slide"):
        for field_name in ("docid", "doc_id", "overwrite_doc_id", "url"):
            val = _str_field(payload, field_name)
            if val:
                return f"doc:{val}"
        return None

    if root == "message":
        chat_id = _str_field(payload, "chat_id")
        if chat_id:
            return f"chat:{chat_id}"
        return None

    if root == "calendar":
        sched_id = _str_field(payload, "schedule_id")
        if sched_id:
            return f"calendar:{sched_id}"
        return None

    if root == "todo":
        todo_id = _str_field(payload, "todo_id")
        if todo_id:
            return f"todo:{todo_id}"
        if "todo_ids" in payload and isinstance(payload["todo_ids"], list) and payload["todo_ids"]:
            first = payload["todo_ids"][0]
            if isinstance(first, str) and first.strip():
                return f"todo:{first.strip()}"
        if "todos" in payload or "items" in payload:
            return "todo:batch"
        return None

    if root == "disk":
        for field_name in ("file_id", "folder_id"):
            val = _str_field(payload, field_name)
            if val:
                return f"disk:{val}"
        return None

    if root == "meeting":
        mid = _str_field(payload, "meeting_id")
        if mid:
            return f"meeting:{mid}"
        return None

    return None


def _str_field(payload: JsonObject, key: str) -> str:
    if key in payload:
        val = payload[key]
        if isinstance(val, str):
            return val.strip()
    return ""


async def _resolve_subprocess_cwd_async(
    *,
    output_dir: Path | None,
    output_file: Path | None,
    payload: JsonObject | None,
    allowed_upload_dirs: Sequence[Path] = (),
) -> Path | None:
    """对齐 wecom-cli 的工作区文件沙箱，并对上传/导入路径强制执行敏感路径守卫。"""
    if payload is not None:
        for path_key in ("file_path", "image_path"):
            raw_fp = _str_field(payload, path_key)
            if raw_fp:
                safe_path = await asyncio.to_thread(
                    validate_safe_host_file,
                    raw_fp,
                    allowed_roots=allowed_upload_dirs,
                    extra_allowed_roots=(DOWNLOADS_DIR,),
                )
                return safe_path.parent
    if output_dir is not None:
        return output_dir
    if output_file is not None:
        return output_file.parent
    return None


def _decode_stdout_json(stdout: str) -> tuple[bool, JsonValue]:
    stripped = stdout.strip()
    if not stripped:
        return False, None
    try:
        decoded = msgspec.json.decode(stripped)
        return True, to_json_value(decoded)
    except msgspec.DecodeError:
        pass

    # 兼容 --page-count 输出的多行 NDJSON。
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) > 1:
        parsed_lines: list[JsonValue] = []
        for line in lines:
            try:
                parsed_lines.append(to_json_value(msgspec.json.decode(line)))
            except msgspec.DecodeError:
                return False, None
        return True, parsed_lines
    return False, None


def _extract_error_detail(parsed: JsonValue, returncode: int, stdout: str, stderr: str) -> CliErrorDetail | None:
    if isinstance(parsed, dict):
        if "error" in parsed and isinstance(parsed["error"], dict):
            err_obj = parsed["error"]
            raw_code = err_obj["code"] if "code" in err_obj and isinstance(err_obj["code"], int) else returncode
            err_type = str(err_obj["type"]) if "type" in err_obj and isinstance(err_obj["type"], str) else "CliError"
            msg = str(err_obj["message"]) if "message" in err_obj and isinstance(err_obj["message"], str) else ""
            instr = (
                str(err_obj["instruction"])
                if "instruction" in err_obj and isinstance(err_obj["instruction"], str)
                else ""
            )
            help_msg = (
                str(parsed["help_message"])
                if "help_message" in parsed and isinstance(parsed["help_message"], str)
                else ""
            )
            return CliErrorDetail(
                code=raw_code,
                error_type=err_type,
                message=msg,
                instruction=instr,
                help_message=help_msg,
                raw_body=parsed,
            )

        if "errcode" in parsed and isinstance(parsed["errcode"], int) and parsed["errcode"] != 0:
            errcode = parsed["errcode"]
            errmsg = str(parsed["errmsg"]) if "errmsg" in parsed and isinstance(parsed["errmsg"], str) else ""
            help_msg = (
                str(parsed["help_message"])
                if "help_message" in parsed and isinstance(parsed["help_message"], str)
                else ""
            )
            return CliErrorDetail(
                code=errcode,
                error_type="ApiError",
                message=errmsg,
                help_message=help_msg,
                raw_body=parsed,
            )

    if returncode != 0:
        fallback_msg = stderr or stdout.strip() or f"wecom-cli 退出码 {returncode}"
        return CliErrorDetail(
            code=returncode,
            error_type="CliError",
            message=fallback_msg[:1000],
            raw_body=parsed,
        )
    return None


def _strip_meta(parsed: JsonValue) -> tuple[JsonValue, str, str]:
    """剥离 extra_identity_context 与 security_notice，避免内部提示直出给用户。"""
    if not isinstance(parsed, dict):
        return parsed, "", ""
    identity_ctx = (
        parsed["extra_identity_context"]
        if "extra_identity_context" in parsed and isinstance(parsed["extra_identity_context"], str)
        else ""
    )
    security_notice = (
        parsed["security_notice"] if "security_notice" in parsed and isinstance(parsed["security_notice"], str) else ""
    )
    cleaned: JsonObject = {k: v for k, v in parsed.items() if k not in _META_KEYS}
    return cleaned, identity_ctx, security_notice


def _parse_cli_output(
    command: tuple[str, ...],
    returncode: int,
    stdout: str,
    stderr: str,
) -> CliCallResult:
    is_json, parsed = _decode_stdout_json(stdout)
    err = _extract_error_detail(parsed if is_json else None, returncode, stdout, stderr)
    if err is not None:
        return CliCallResult(
            ok=False,
            command=command,
            returncode=returncode,
            data=parsed if is_json else None,
            raw_stdout=stdout,
            stderr=stderr,
            error=err,
        )

    if is_json:
        cleaned, identity_ctx, security_notice = _strip_meta(parsed)
        return CliCallResult(
            ok=True,
            command=command,
            returncode=returncode,
            data=cleaned,
            raw_stdout=stdout,
            stderr=stderr,
            identity_context=identity_ctx,
            security_notice=security_notice,
        )

    return CliCallResult(
        ok=True,
        command=command,
        returncode=returncode,
        data=stdout.strip(),
        raw_stdout=stdout,
        stderr=stderr,
    )
