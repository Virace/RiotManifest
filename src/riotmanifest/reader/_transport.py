"""只接收目标 Bundle 字节，按需读取不允许回退到整包."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from os import PathLike
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import urllib3

from riotmanifest.errors import ManifestError
from riotmanifest.reader._ranges import PART_OVERHEAD, multipart_type, parse_multipart, validate_response
from riotmanifest.utils.http_client import DEFAULT_USER_AGENT

RangeSource = Callable[[int, int, int], bytes] | str | PathLike[str]
Regions = tuple[tuple[int, int], ...]


@runtime_checkable
class MultiRangeSource(Protocol):
    """同时支持单段和多段的同步区间源，两种入口均可能并发调用."""

    def __call__(self, bundle_id: int, offset: int, length: int, /) -> bytes:
        """按单段约定返回精确压缩字节."""
        ...

    def read_ranges(self, bundle_id: int, ranges: tuple[tuple[int, int], ...], /) -> Iterable[tuple[int, bytes]]:
        """接收同包的 (偏移, 长度)，逐段返回 (偏移, 压缩字节)，可乱序."""
        ...


def _source_error(error: Exception) -> ManifestError:
    """自定义源异常可能含签名 URL 或文件正文，只保留异常类型."""
    return ManifestError(
        "timeout" if isinstance(error, TimeoutError) else "source_error",
        "fetch",
        retryable=isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, PermissionError)),
        reason=type(error).__name__,
    )


def _exact(payload: bytes, length: int) -> bytes:
    """保留实际读量，避免把截断或超长的范围交给解压器."""
    if len(payload) != length:
        raise ManifestError(
            "short_read",
            "fetch",
            retryable=True,
            expected=length,
            actual=len(payload),
            transferred_bytes=len(payload),
        )
    return payload


def read_source(source: RangeSource, bundle_id: int, offset: int, length: int) -> bytes:
    """读取本地 Bundle 目录或调用方提供的同步区间源.

    Args:
        source: 包含十六进制文件名的目录，或接收 Bundle ID、偏移、长度的函数。
        bundle_id: 物理 Bundle 标识。
        offset: 压缩起点。
        length: 压缩字节数。

    Returns:
        对应的精确压缩区间。

    Raises:
        ManifestError: 数据源失败或返回的长度不符合请求。
    """
    context = {"bundle_id": bundle_id, "compressed_offset": offset, "compressed_length": length}
    if offset < 0 or length < 0:
        raise ManifestError("invalid_range", "plan", **context)
    if not length:
        return b""
    try:
        if callable(source):
            payload = source(bundle_id, offset, length)
        else:
            path = Path(source) / f"{bundle_id:016X}.bundle"
            with path.open("rb") as stream:
                stream.seek(offset)
                payload = stream.read(length)
    except Exception as error:
        raise _source_error(error).with_context(**context) from None
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ManifestError("source_error", "fetch", reason="invalid_result", **context)
    try:
        return _exact(bytes(payload), length)
    except ManifestError as error:
        raise error.with_context(**context) from None


def read_ranges(source: MultiRangeSource, bundle_id: int, regions: Regions) -> list[bytes]:
    """核对响应偏移和长度，拒绝重复、缺失和额外段，按请求顺序返回."""
    ranges = tuple((start, stop - start) for start, stop in regions)
    lengths = dict(ranges)
    parts: dict[int, bytes] = {}
    received = 0
    try:
        results = iter(source.read_ranges(bundle_id, ranges))
    except Exception as error:
        raise _source_error(error) from None
    while True:
        try:
            item = next(results)
        except StopIteration:
            break
        except Exception as error:
            raise _source_error(error).with_context(transferred_bytes=received) from None
        if not isinstance(item, tuple) or len(item) != 2 or type(item[0]) is not int or type(item[1]) is not bytes:
            raise ManifestError("source_error", "fetch", reason="invalid_result", transferred_bytes=received)
        offset, data = item
        received += len(data)
        if offset not in lengths or offset in parts:
            raise ManifestError("range_mismatch", "fetch", reason="unexpected_part", transferred_bytes=received)
        if len(data) != lengths[offset]:
            raise ManifestError(
                "short_read", "fetch", retryable=True, expected=lengths[offset], actual=len(data),
                compressed_offset=offset, transferred_bytes=received,
            )
        parts[offset] = data
    if len(parts) != len(ranges):
        raise ManifestError(
            "range_mismatch", "fetch", reason="missing_part", expected=len(ranges), actual=len(parts),
            transferred_bytes=received,
        )
    return [parts[offset] for offset, _ in ranges]


def fetch_remote(
    pool: urllib3.PoolManager,
    base_url: str,
    bundle_id: int,
    regions: Regions,
    timeout: float,
) -> tuple[list[bytes], int]:
    """请求一个或多个压缩区间，错误只保留可公开的原因.

    Args:
        pool: 当前清单的连接池。
        base_url: 选定镜像的 Bundle URL 前缀。
        bundle_id: 物理 Bundle 标识。
        regions: 左闭右开的压缩区间，按物理偏移排序。
        timeout: 连接和读取各自的超时秒数。

    Returns:
        按请求顺序排列的压缩字节及实际正文长度，后者含 multipart 开销。

    Raises:
        ManifestError: 请求失败、范围不匹配或响应体截断。
    """
    length = sum(stop - start for start, stop in regions)
    limit = length + (len(regions) + 1) * PART_OVERHEAD if len(regions) > 1 else length
    received: int | None = None
    try:
        parts = urlsplit(base_url)
        url = parts._replace(path=f"{parts.path.rstrip('/')}/{bundle_id:016X}.bundle", fragment="").geturl()
        response = pool.request(
            "GET",
            url,
            headers={
                "Accept-Encoding": "identity",
                "User-Agent": DEFAULT_USER_AGENT,
                "Range": "bytes=" + ",".join(f"{start}-{stop - 1}" for start, stop in regions),
            },
            preload_content=False,
            decode_content=False,
            redirect=False,
            retries=False,
            timeout=urllib3.Timeout(connect=timeout, read=timeout),
        )
        try:
            with response:
                if len(regions) == 1:
                    validate_response(response.status, response.headers, regions[0][0], length)
                else:
                    content_type = multipart_type(response.status, response.headers, limit)
                # 无 Content-Length 的响应最多多读 1 字节即可判定超长。
                try:
                    data = response.read(limit + 1, decode_content=False)
                finally:
                    received = response.tell()
                if len(regions) == 1:
                    return [_exact(data, length)], len(data)
                if len(data) > limit:
                    raise ManifestError("short_read", "fetch", retryable=True, expected=limit, actual=len(data))
                return parse_multipart(data, content_type, regions), len(data)
        finally:
            # 头部校验失败时先关闭，禁止 drain_conn 偷读完整 Bundle。
            response.release_conn()
    except ManifestError as error:
        raise error.with_context(transferred_bytes=received or 0) from None
    except (urllib3.exceptions.HTTPError, OSError, ValueError) as error:
        if isinstance(error, urllib3.exceptions.ProtocolError) and received is not None and received < length:
            raise ManifestError(
                "short_read",
                "fetch",
                retryable=True,
                expected=length,
                actual=received,
                transferred_bytes=received,
                reason=type(error).__name__,
            ) from None
        # urllib3 的 NewConnectionError 也继承 TimeoutError，拒绝连接和 DNS 错误需单独区分。
        timed_out = isinstance(error, (urllib3.exceptions.TimeoutError, TimeoutError)) and not isinstance(
            error, urllib3.exceptions.NewConnectionError
        )
        raise ManifestError(
            "timeout" if timed_out else "transport_error",
            "fetch",
            retryable=not isinstance(error, ValueError),
            reason=type(error).__name__,
            transferred_bytes=received or 0,
        ) from None
