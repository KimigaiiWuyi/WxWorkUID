"""wecom-cli 原生二进制探测与并发安全安装工具。"""

from __future__ import annotations

import os
import sys
import shutil
import asyncio
import platform
from pathlib import Path

from gsuid_core.logger import logger

_INSTALL_LOCK = asyncio.Lock()


def _platform_package_name() -> str | None:
    arch = platform.machine().lower()
    if arch in ("amd64", "x86_64"):
        norm_arch = "x64"
    elif arch in ("arm64", "aarch64"):
        norm_arch = "arm64"
    else:
        return None

    if sys.platform == "win32" and norm_arch == "x64":
        return "cli-win32-x64"
    if sys.platform == "darwin":
        return f"cli-darwin-{norm_arch}"
    if sys.platform.startswith("linux"):
        return f"cli-linux-{norm_arch}"
    return None


def _candidate_binary_paths(explicit_path: str) -> list[Path]:
    candidates: list[Path] = []
    if explicit_path.strip():
        candidates.append(Path(explicit_path.strip()))

    bin_name = "wecom-cli.exe" if sys.platform == "win32" else "wecom-cli"
    pkg_name = _platform_package_name()

    npm_roots: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ["APPDATA"] if "APPDATA" in os.environ else ""
        if appdata:
            npm_roots.append(Path(appdata) / "npm" / "node_modules")
        local_appdata = os.environ["LOCALAPPDATA"] if "LOCALAPPDATA" in os.environ else ""
        if local_appdata:
            npm_roots.append(Path(local_appdata) / "npm" / "node_modules")
    else:
        home = Path.home()
        npm_roots.extend(
            [
                Path("/usr/local/lib/node_modules"),
                Path("/usr/lib/node_modules"),
                home / ".npm-global" / "lib" / "node_modules",
                home / ".local" / "lib" / "node_modules",
            ]
        )

    if pkg_name is not None:
        for root in npm_roots:
            # 优先直调 Rust 原生二进制，避免 Windows .cmd 包装器的引号转义问题。
            candidates.append(root / "@wecom" / "cli" / "node_modules" / "@wecom" / pkg_name / "bin" / bin_name)
            candidates.append(root / "@wecom" / pkg_name / "bin" / bin_name)

    which_hit = shutil.which("wecom-cli")
    if which_hit:
        candidates.append(Path(which_hit))

    if sys.platform == "win32":
        appdata = os.environ["APPDATA"] if "APPDATA" in os.environ else ""
        if appdata:
            candidates.append(Path(appdata) / "npm" / "wecom-cli.cmd")

    return candidates


def resolve_wecom_cli_sync(explicit_path: str = "") -> Path | None:
    """同步查找可用的 wecom-cli 可执行文件路径。"""
    for candidate in _candidate_binary_paths(explicit_path):
        if candidate.is_file():
            return candidate
    return None


async def resolve_wecom_cli(explicit_path: str = "") -> Path | None:
    """异步查找可用的 wecom-cli 可执行文件路径（不阻塞主事件循环）。"""
    return await asyncio.to_thread(resolve_wecom_cli_sync, explicit_path)


async def install_wecom_cli(timeout: float = 180.0) -> tuple[bool, str]:
    """串行排队执行 npm install -g @wecom/cli，并发触发只安装一次且不阻塞主进程。"""
    async with _INSTALL_LOCK:
        existing = await resolve_wecom_cli()
        if existing is not None:
            return True, f"已就绪：{existing}"

        npm_name = "npm.cmd" if sys.platform == "win32" else "npm"
        npm_cmd = await asyncio.to_thread(shutil.which, npm_name)
        if npm_cmd is None:
            return False, "未检测到 npm，请先安装 Node.js >= 18 后再执行 npm install -g @wecom/cli"

        logger.info("[WxWorkUID] 正在执行 npm install -g @wecom/cli ...")
        proc = await asyncio.create_subprocess_exec(
            npm_cmd,
            "install",
            "-g",
            "@wecom/cli",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return False, f"安装 @wecom/cli 超时（>{timeout:.0f}s）"

        stdout = raw_out.decode("utf-8", errors="replace").strip()
        stderr = raw_err.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = stderr or stdout or f"退出码 {proc.returncode}"
            return False, f"安装 @wecom/cli 失败: {detail[:400]}"

        found = await resolve_wecom_cli()
        if found is None:
            return False, "npm 安装成功，但仍未找到 wecom-cli 可执行文件，请检查 PATH"
        return True, f"安装成功：{found}"
