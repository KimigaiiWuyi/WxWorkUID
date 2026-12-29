"""企业微信长连接多媒体 AES-256-CBC 解密、图片格式规范化与 UTF-8 分片。"""

from __future__ import annotations

import io
import re
import base64
import asyncio
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import httpx
from PIL import Image
from cryptography.hazmat.primitives.ciphers import Cipher, modes, algorithms

MAX_MARKDOWN_BYTES = 20480
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_VOICE_BYTES = 2 * 1024 * 1024
MAX_VIDEO_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_INBOUND_DOWNLOAD_BYTES = 100 * 1024 * 1024

_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)")
_FILENAME_PLAIN_RE = re.compile(r'filename\s*=\s*"?([^";]+)"?')


class MediaDecryptError(ValueError):
    """多媒体解密或下载校验失败。"""


@dataclass(frozen=True)
class DownloadedMedia:
    data: bytes
    filename: str
    content_type: str


@dataclass(frozen=True)
class PreparedMedia:
    data: bytes
    filename: str


def _resolve_aes_key(aeskey: str) -> bytes:
    cleaned = aeskey.strip()
    raw = cleaned.encode("utf-8")
    if len(raw) == 32:
        return raw
    # 兼容 Base64 编码的 32 字节密钥形态（如 43 位无填充 EncodingAESKey）。
    if len(cleaned) in (43, 44):
        padded = cleaned + "=" * ((4 - len(cleaned) % 4) % 4)
        try:
            decoded = base64.b64decode(padded, validate=True)
        except ValueError as exc:
            raise MediaDecryptError(f"无效的 aeskey Base64 格式: {exc}") from exc
        if len(decoded) == 32:
            return decoded
    raise MediaDecryptError(f"aeskey 长度非法：期望 32 字节，实际 {len(raw)} 字节")


def decrypt_media(aeskey: str, encrypted_data: bytes) -> bytes:
    """按企业微信长连接规范（AES-256-CBC + 32 字节块 PKCS#7）解密媒体数据。"""
    if not encrypted_data:
        raise MediaDecryptError("加密媒体内容为空")
    if len(encrypted_data) % 16 != 0:
        raise MediaDecryptError(f"密文长度 {len(encrypted_data)} 不是 AES 块长 16 的倍数")

    key = _resolve_aes_key(aeskey)
    iv = key[:16]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    decrypted = decryptor.update(encrypted_data) + decryptor.finalize()
    if not decrypted:
        raise MediaDecryptError("解密结果为空")

    pad_len = decrypted[-1]
    if pad_len < 1 or pad_len > 32 or pad_len > len(decrypted):
        raise MediaDecryptError(f"PKCS#7 填充长度非法: {pad_len}")
    if any(byte != pad_len for byte in decrypted[-pad_len:]):
        raise MediaDecryptError("PKCS#7 填充字节校验失败")
    return decrypted[:-pad_len]


def detect_media_extension(data: bytes, default_ext: str = "bin") -> str:
    """根据魔数推断常见媒体后缀。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"#!AMR"):
        return "amr"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "mp4"
    return default_ext


def _extract_filename(content_disposition: str, url: str, data: bytes, default_stem: str) -> str:
    if content_disposition:
        star_match = _FILENAME_STAR_RE.search(content_disposition)
        if star_match is not None:
            candidate = unquote(star_match.group(1)).strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            if candidate:
                return candidate
        plain_match = _FILENAME_PLAIN_RE.search(content_disposition)
        if plain_match is not None:
            candidate = unquote(plain_match.group(1)).strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            if candidate:
                return candidate

    path_name = unquote(urlsplit(url).path).rsplit("/", 1)[-1].strip()
    if path_name and "." in path_name and len(path_name) <= 128:
        return path_name

    ext = detect_media_extension(data, "bin")
    return f"{default_stem}.{ext}"


async def download_and_decrypt_media(
    url: str,
    aeskey: str,
    *,
    default_stem: str = "media",
    max_bytes: int = MAX_INBOUND_DOWNLOAD_BYTES,
    timeout: float = 30.0,
) -> DownloadedMedia:
    """下载企业微信长连接加密媒体链接并解密。"""
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise MediaDecryptError(f"媒体下载失败（HTTP {resp.status_code}），链接可能已过期")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise MediaDecryptError(f"媒体体积超过上限 {max_bytes} 字节")
                chunks.append(chunk)
            encrypted = b"".join(chunks)
            disposition = resp.headers["content-disposition"] if "content-disposition" in resp.headers else ""
            content_type = resp.headers["content-type"] if "content-type" in resp.headers else ""

    if aeskey.strip():
        plain = await asyncio.to_thread(decrypt_media, aeskey, encrypted)
    else:
        plain = encrypted
    filename = _extract_filename(disposition, url, plain, default_stem)
    return DownloadedMedia(data=plain, filename=filename, content_type=content_type)


def _convert_image_sync(raw: bytes, filename: str) -> PreparedMedia:
    ext = detect_media_extension(raw, "")
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    stem = stem.strip() or "image"

    if ext in ("png", "jpg", "gif") and len(raw) <= MAX_IMAGE_BYTES:
        return PreparedMedia(data=raw, filename=f"{stem}.{ext}")

    with Image.open(io.BytesIO(raw)) as img:
        if ext not in ("png", "jpg", "gif"):
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            if len(png_bytes) <= MAX_IMAGE_BYTES:
                return PreparedMedia(data=png_bytes, filename=f"{stem}.png")
        rgb = img.convert("RGB")
        for quality in (90, 80, 68, 55):
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            jpg_bytes = buf.getvalue()
            if len(jpg_bytes) <= MAX_IMAGE_BYTES:
                return PreparedMedia(data=jpg_bytes, filename=f"{stem}.jpg")

    raise MediaDecryptError(f"图片压缩后仍超过企业微信 10MB 上限（原始 {len(raw)} 字节）")


async def prepare_image_for_upload(raw: bytes, filename: str = "image.png") -> PreparedMedia:
    """将图片规范化为企业微信支持的 png/jpg/gif 且不超过 10MB。"""
    return await asyncio.to_thread(_convert_image_sync, raw, filename)


def split_utf8_chunks(text: str, max_bytes: int = MAX_MARKDOWN_BYTES) -> list[str]:
    """按 UTF-8 字节上限切分文本，优先在换行处断开。"""
    if not text:
        return []
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_bytes = 0

    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > max_bytes:
            if current_lines:
                chunks.append("".join(current_lines))
                current_lines = []
                current_bytes = 0
            chunks.extend(_split_long_line(line, max_bytes))
            continue
        if current_bytes + line_bytes > max_bytes:
            chunks.append("".join(current_lines))
            current_lines = [line]
            current_bytes = line_bytes
        else:
            current_lines.append(line)
            current_bytes += line_bytes

    if current_lines:
        chunks.append("".join(current_lines))
    return chunks


def _split_long_line(line: str, max_bytes: int) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for ch in line:
        ch_size = len(ch.encode("utf-8"))
        if size + ch_size > max_bytes and buf:
            parts.append("".join(buf))
            buf = [ch]
            size = ch_size
        else:
            buf.append(ch)
            size += ch_size
    if buf:
        parts.append("".join(buf))
    return parts
