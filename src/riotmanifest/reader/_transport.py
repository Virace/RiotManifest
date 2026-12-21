"""只接收目标 Bundle 字节，按需读取不允许回退到整包."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from os import PathLike
from pathlib import Path
from urllib.parse import urlsplit

import urllib3

from riotmanifest.errors import ManifestError
from riotmanifest.utils.http_client import DEFAULT_USER_AGENT

RangeSource = Callable[[int, int, int], bytes] | str | PathLike[str]

_RANGE = re.compile(
    r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20}|\*)",
    re.IGNORECASE,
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
    except TimeoutError as error:
        raise ManifestError("timeout", "fetch", retryable=True, reason=type(error).__name__, **context) from None
    except Exception as error:
        # 自定义源抛出的文本可能包含签名 URL、本地路径或文件正文。
        raise ManifestError(
            "source_error",
            "fetch",
            retryable=isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, PermissionError)),
            reason=type(error).__name__,
            **context,
        ) from None
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ManifestError("source_error", "fetch", reason="invalid_result", **context)
    try:
        return _exact(bytes(payload), length)
    except ManifestError as error:
        raise error.with_context(**context) from None


def validate_response(status: int, headers: Mapping[str, str], offset: int, length: int) -> None:
    """在接收正文前校验单段 HTTP 响应.

    Args:
        status: HTTP 状态码。
        headers: 未剥离 Content-Range 的响应头。
        offset: 压缩区间的起点。
        length: 请求字节数。

    Raises:
        ManifestError: 服务端忽略区间、返回错误范围或改变编码和长度。
    """
    if status != 206:
        raise ManifestError(
            "range_ignored" if status == 200 else "http_status",
            "fetch",
            retryable=status in {200, 408, 429} or status >= 500,
            expected=206,
            actual=status,
        )

    # 仅接受单个响应区间。重复的元数据即使首个值正确也不能说明整个响应可用。
    fields: dict[str, str] = {}
    for key, value in headers.items():
        name = key.lower()
        if name not in {"content-range", "content-length", "content-encoding"}:
            continue
        if name in fields:
            raise ManifestError("range_mismatch", "fetch", retryable=True, reason="duplicate_header")
        fields[name] = value.strip()
    match = _RANGE.fullmatch(fields.get("content-range", ""))
    if match is None or fields.get("content-encoding", "identity").lower() != "identity":
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="invalid_header")

    # HTTP 末位包含在范围内。总长度可以未知，已给出时必须容得下末位。
    start, end = int(match[1]), int(match[2])
    if start != offset or end != offset + length - 1:
        raise ManifestError(
            "range_mismatch",
            "fetch",
            retryable=True,
            expected=offset if start != offset else offset + length - 1,
            actual=start if start != offset else end,
        )
    if match[3] != "*" and int(match[3]) <= end:
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="invalid_total")
    if "content-length" in fields:
        value = fields["content-length"]
        declared = int(value) if re.fullmatch(r"[0-9]{1,20}", value) else None
        if declared != length:
            raise ManifestError(
                "short_read",
                "fetch",
                retryable=True,
                expected=length,
                actual=declared,
                transferred_bytes=0,
            )


def fetch_remote(
    pool: urllib3.PoolManager,
    base_url: str,
    bundle_id: int,
    offset: int,
    length: int,
    timeout: float,
) -> bytes:
    """请求一个连续的压缩区间，错误只保留可公开的原因.

    Args:
        pool: 当前清单的连接池。
        base_url: 选定镜像的 Bundle URL 前缀。
        bundle_id: 物理 Bundle 标识。
        offset: 压缩区间起点。
        length: 请求的压缩字节数。
        timeout: 连接和读取各自的超时秒数。

    Returns:
        通过 HTTP 区间与长度检查的压缩字节。

    Raises:
        ManifestError: 请求失败、范围不匹配或响应体截断。
    """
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
                "Range": f"bytes={offset}-{offset + length - 1}",
            },
            preload_content=False,
            decode_content=False,
            redirect=False,
            retries=False,
            timeout=urllib3.Timeout(connect=timeout, read=timeout),
        )
        try:
            with response:
                validate_response(response.status, response.headers, offset, length)
                # 无 Content-Length 的响应最多多读 1 字节即可判定超长。
                try:
                    return _exact(response.read(length + 1, decode_content=False), length)
                finally:
                    received = response.tell()
        finally:
            # 头部校验失败时先关闭，禁止 drain_conn 偷读完整 Bundle。
            response.release_conn()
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
