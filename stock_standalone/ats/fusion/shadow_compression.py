# -*- coding: utf-8 -*-
"""ats/fusion/shadow_compression.py — 统一无损 Zstd / Gzip 压缩、魔数自适应解压与校验转储工具。"""
from __future__ import annotations

from contextlib import contextmanager
import gzip
import hashlib
import io
import os
import tempfile
import zlib
from typing import Any, Dict, Iterator

try:
    import zstandard as zstd
    HAS_ZSTD = True
except ImportError:
    zstd = None  # type: ignore[assignment]
    HAS_ZSTD = False

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
GZIP_MAGIC = b"\x1f\x8b"
_CHUNK = 1024 * 1024

DECOMPRESS_ERRORS: tuple = (
    OSError,
    EOFError,
    UnicodeError,
    zlib.error,
    *((zstd.ZstdError,) if HAS_ZSTD else ()),
)


def preferred_ext() -> str:
    return ".zst" if HAS_ZSTD else ".gz"


def detect_compression(path: str) -> str:
    """读取文件头魔数并返回 'zst' | 'gz' | 'raw'。"""
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        head = b""
    if head.startswith(ZSTD_MAGIC):
        return "zst"
    if head.startswith(GZIP_MAGIC):
        return "gz"
    low = str(path).lower()
    if not head:
        if low.endswith(".zst"):
            return "zst"
        if low.endswith(".gz"):
            return "gz"
    return "raw"


@contextmanager
def open_text_auto(path: str, encoding: str = "utf-8-sig") -> Iterator[Any]:
    """根据魔数自动打开 Zstd / Gzip / 明文文本流。"""
    kind = detect_compression(path)
    if kind == "zst":
        if not HAS_ZSTD:
            raise RuntimeError(f"缺少 zstandard 依赖，无法读取 {path}")
        dctx = zstd.ZstdDecompressor()
        with open(path, "rb") as raw:
            with dctx.stream_reader(raw, closefd=False) as reader:
                text_stream = io.TextIOWrapper(reader, encoding=encoding, errors="strict")
                try:
                    yield text_stream
                finally:
                    text_stream.detach()
        return
    if kind == "gz":
        with gzip.open(path, "rt", encoding=encoding) as stream:
            yield stream
        return
    with open(path, "rt", encoding=encoding) as stream:
        yield stream


def read_bytes_auto(path: str) -> bytes:
    """根据魔数自动读取并完整解压文件字节（损坏或截断直接抛异常）。"""
    kind = detect_compression(path)
    if kind == "zst":
        if not HAS_ZSTD:
            raise RuntimeError(f"缺少 zstandard 依赖，无法解压 {path}")
        dctx = zstd.ZstdDecompressor()
        with open(path, "rb") as raw:
            with dctx.stream_reader(raw, closefd=False) as reader:
                chunks = []
                while True:
                    part = reader.read(_CHUNK)
                    if not part:
                        break
                    chunks.append(part)
                return b"".join(chunks)
    if kind == "gz":
        with gzip.open(path, "rb") as stream:
            return stream.read()
    with open(path, "rb") as stream:
        return stream.read()


def load_pickle_stream(fileobj: Any) -> Any:
    """根据已打开二进制流的文件头魔数自动解压（Zstd / Gzip / 明文）并反序列化 pickle。"""
    import pickle

    head = fileobj.read(4)
    fileobj.seek(0)
    if head.startswith(ZSTD_MAGIC):
        if not HAS_ZSTD:
            raise RuntimeError("缺少 zstandard 依赖，无法解压 Zstd pickle 流")
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(fileobj, closefd=False) as reader:
            return pickle.load(reader)
    if head.startswith(GZIP_MAGIC):
        with gzip.GzipFile(fileobj=fileobj, mode="rb") as gz:
            return pickle.load(gz)
    return pickle.load(fileobj)


def load_pickle_auto(path: str | os.PathLike) -> Any:
    """按文件头魔数自动读取并反序列化 Zstd / Gzip / 明文 pickle 文件。"""
    with open(path, "rb") as raw:
        return load_pickle_stream(raw)


def write_bytes_compressed(
    path: str,
    data: bytes,
    *,
    use_zstd: bool = True,
    level: int = 3,
) -> int:
    """原子写入压缩字节（临时文件 + fsync + os.replace），返回落盘字节数。"""
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cmp-", suffix=".tmp", dir=target_dir)
    try:
        want_zst = bool(use_zstd and HAS_ZSTD)
        with os.fdopen(fd, "wb") as raw:
            if want_zst:
                cctx = zstd.ZstdCompressor(level=max(1, int(level)))
                with cctx.stream_writer(raw, closefd=False) as writer:
                    writer.write(data)
            else:
                with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=max(1, min(9, int(level))), mtime=0) as writer:
                    writer.write(data)
            raw.flush()
            os.fsync(raw.fileno())
        from ats.persistence_lock import replace_with_retry
        replace_with_retry(tmp, path)
        tmp = None
        return os.path.getsize(path)
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def compress_file_verified(
    source: str,
    target: str,
    *,
    use_zstd: bool = True,
    level: int = 3,
) -> Dict[str, Any]:
    """流式压缩并回读核验 SHA-256 与源文件一致性后再原子发布，保障零丢数。"""
    target_dir = os.path.dirname(os.path.abspath(target))
    os.makedirs(target_dir, exist_ok=True)
    before = os.stat(source)
    digest = hashlib.sha256()
    want_zst = bool((use_zstd and HAS_ZSTD) or str(target).lower().endswith(".zst"))
    if want_zst and not HAS_ZSTD:
        raise RuntimeError("zstandard unavailable for .zst archive")

    fd, tmp = tempfile.mkstemp(prefix=".offload-", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "wb") as raw:
            if want_zst:
                cctx = zstd.ZstdCompressor(level=max(1, int(level)))
                with cctx.stream_writer(raw, closefd=False) as writer:
                    with open(source, "rb") as src:
                        for chunk in iter(lambda: src.read(_CHUNK), b""):
                            digest.update(chunk)
                            writer.write(chunk)
            else:
                with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=max(1, min(9, int(level))), mtime=0) as writer:
                    with open(source, "rb") as src:
                        for chunk in iter(lambda: src.read(_CHUNK), b""):
                            digest.update(chunk)
                            writer.write(chunk)
            raw.flush()
            os.fsync(raw.fileno())

        # 回读核验 SHA-256
        verified = hashlib.sha256()
        if want_zst:
            dctx = zstd.ZstdDecompressor()
            with open(tmp, "rb") as raw:
                with dctx.stream_reader(raw, closefd=False) as reader:
                    while True:
                        part = reader.read(_CHUNK)
                        if not part:
                            break
                        verified.update(part)
        else:
            with gzip.open(tmp, "rb") as reader:
                for part in iter(lambda: reader.read(_CHUNK), b""):
                    verified.update(part)

        after = os.stat(source)
        if digest.digest() != verified.digest() or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise OSError("源文件在压缩期间变化或校验不一致")

        from ats.persistence_lock import replace_with_retry
        replace_with_retry(tmp, target)
        tmp = None
        return {
            "source_bytes": int(before.st_size),
            "archive_bytes": int(os.path.getsize(target)),
            "sha256": digest.hexdigest(),
            "codec": "zst" if want_zst else "gz",
        }
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
