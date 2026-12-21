"""按原生计划获取 Bundle 压缩区间，传输层不接触分片或写入目标."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from riotmanifest.diagnostics import emit
from riotmanifest.downloader.progress import Diagnostics
from riotmanifest.downloader.staging import run_blocking
from riotmanifest.errors import ManifestError
from riotmanifest.reader import RangeSource, read_source, validate_response

# 限制无 Content-Length 响应的额外开销。Bundle 尾部可能包含索引和签名。
_PART_OVERHEAD = 16 << 10
_FOOTER_ALLOWANCE = 1 << 20
_RANGE = re.compile(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20}|\*)", re.I)


@dataclass(frozen=True, slots=True)
class BundleJob:
    """一个物理请求，ranges 使用左闭右开区间."""

    index: int
    bundle_id: int
    full_bundle: bool
    ranges: list[tuple[int, int]]
    total_bytes: int


@dataclass(slots=True)
class Transfer:
    """同一作业的所有尝试共享统计与诊断上下文."""

    diagnostics: Diagnostics
    manifest_id: int
    group: int
    job: BundleJob
    timeout: float
    requests: int = 0
    transferred_bytes: int = 0
    retries: int = 0
    request_id: str = ""

    def debug(self, event: str, **fields: object) -> None:
        """排入带当前作业和实际请求标识的 DEBUG 事件.

        Args:
            event: 诊断事件名。
            **fields: 额外字段。
        """
        if not self.diagnostics.enabled:
            return
        self.diagnostics.debug(
            event,
            manifest_id=self.manifest_id,
            bundle_id=self.job.bundle_id,
            job_index=self.job.index,
            request_id=self.request_id,
            attempt=self.retries + 1,
            stage=fields.pop("stage", "fetch"),
            **fields,
        )

    def begin(self, ranges: list[tuple[int, int]], mirror: int | None) -> None:
        """标记一次实际读取，区分重试与多段回退.

        Args:
            ranges: Bundle 的压缩区间。
            mirror: 镜像下标，本地源为 None。
        """
        self.requests += 1
        self.request_id = f"{self.group}.{self.job.index}.{self.requests}"
        if self.diagnostics.enabled:
            self.debug("request", compressed_ranges=tuple(ranges), mirror=mirror)


def dynamic_request_timeout(
    *,
    total_bytes: int,
    base_timeout_seconds: float,
    min_transfer_speed_bytes: int = 50 * 1024,
    max_timeout_seconds: float = 180,
    sock_read_timeout_seconds: float = 45,
) -> aiohttp.ClientTimeout:
    """由请求体积估算总超时，单次读取停顿仍单独受限.

    Args:
        total_bytes: 预计响应字节数。
        base_timeout_seconds: 启动和连接预算。
        min_transfer_speed_bytes: 估算用的最低字节速率。
        max_timeout_seconds: 总超时上限。
        sock_read_timeout_seconds: 两次读取之间允许的最长时间。

    Returns:
        aiohttp 单请求超时设置。
    """
    estimate = base_timeout_seconds + math.ceil(total_bytes / min_transfer_speed_bytes)
    total = min(estimate, max(max_timeout_seconds, base_timeout_seconds))
    return aiohttp.ClientTimeout(
        total=total,
        sock_connect=base_timeout_seconds,
        sock_read=min(sock_read_timeout_seconds, total),
    )


def _part_range(header: bytes) -> tuple[int, int, str]:
    """解析单段的实际起止和声明的总长，拒绝重复头、压缩编码和错误长度."""
    headers: dict[str, str] = {}
    for line in header.split(b"\r\n"):
        key, colon, value = line.partition(b":")
        name = key.strip().lower().decode("latin-1")
        if not colon or name in headers:
            raise ManifestError("range_mismatch", "fetch", retryable=True, reason="part_header")
        headers[name] = value.decode("latin-1").strip()
    match = _RANGE.fullmatch(headers.get("content-range", ""))
    if match is None:
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="missing_content_range")
    start, stop = int(match[1]), int(match[2]) + 1
    if start >= stop:
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="part_bounds")
    validate_response(206, headers, start, stop - start)
    return start, stop, match[3]


def parse_multipart(body: bytes, content_type: str, ranges: list[tuple[int, int]]) -> list[bytes]:
    """校验 multipart 各段并按请求顺序还原载荷.

    Args:
        body: 完整响应正文，已在读取时限制总长度。
        content_type: 含 boundary 参数的 Content-Type。
        ranges: 原始压缩区间。

    Returns:
        与请求区间逐一对应的压缩字节。

    Raises:
        ManifestError: 分隔无效、段缺失、范围错误或长度不符。
    """
    mime = aiohttp.helpers.parse_mimetype(content_type)
    boundary = mime.parameters.get("boundary", "")
    if (
        mime.type != "multipart"
        or mime.subtype != "byteranges"
        or not re.fullmatch(r"[\x20-\x7e]{1,70}", boundary)
    ):
        raise ManifestError("invalid_multipart", "fetch", retryable=True, reason="boundary")
    marker = b"--" + boundary.encode("ascii")
    needed = set(ranges)
    parts: dict[tuple[int, int], bytes] = {}
    total: str | None = None
    cursor = 2 if body.startswith(b"\r\n") else 0
    while body.startswith(marker, cursor):
        cursor += len(marker)
        if body.startswith(b"--", cursor):
            if len(parts) != len(ranges):
                raise ManifestError(
                    "range_mismatch",
                    "fetch",
                    retryable=True,
                    expected=len(ranges),
                    actual=len(parts),
                )
            return [parts[key] for key in ranges]
        if not body.startswith(b"\r\n", cursor):
            break
        cursor += 2
        end = body.find(b"\r\n\r\n", cursor, cursor + _PART_OVERHEAD)
        if end < 0:
            break
        start, stop, size = _part_range(body[cursor:end])
        key = (start, stop)
        if key not in needed or key in parts or (total is not None and size != total):
            raise ManifestError("range_mismatch", "fetch", retryable=True, reason="unexpected_part")
        total = size

        # 分片正文是二进制数据，恰好包含分隔符字节时仍应按区间长度读取。
        cursor = end + 4
        next_part = cursor + (stop - start)
        if not body.startswith(b"\r\n", next_part):
            break
        parts[key] = body[cursor:next_part]
        cursor = next_part + 2
    raise ManifestError("invalid_multipart", "fetch", retryable=True, reason="framing")


async def _body(response: aiohttp.ClientResponse, limit: int, transfer: Transfer) -> bytes:
    """从流中取有限字节，含 chunked 响应，超长时不再消费剩余正文."""
    length = response.content_length
    if length is not None and length > limit:
        raise ManifestError("short_read", "fetch", retryable=True, expected=limit, actual=length)
    try:
        if length is not None:
            payload = await response.read()
        else:
            payload = await response.content.readexactly(limit + 1)
    except asyncio.IncompleteReadError as exc:
        payload = exc.partial
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        # 即便正文在半途超时或断开，也要计入本次已经接收的流量。
        actual = response.content.total_bytes
        transfer.transferred_bytes += actual
        if isinstance(exc, aiohttp.ClientPayloadError):
            raise ManifestError(
                "short_read",
                "fetch",
                retryable=True,
                reason=type(exc).__name__,
                expected=length,
                actual=actual,
            ) from None
        raise
    transfer.transferred_bytes += len(payload)
    if len(payload) > limit:
        raise ManifestError("short_read", "fetch", retryable=True, expected=limit, actual=len(payload))
    return payload


async def _request(
    session: aiohttp.ClientSession,
    url: str,
    mirror: int,
    ranges: list[tuple[int, int]],
    transfer: Transfer,
) -> list[bytes] | None:
    """请求一组压缩区间，遇到多段请求被降为单段 206 时通知调用方逐段重发."""
    expected = sum(end - start for start, end in ranges)
    headers = {"Accept-Encoding": "identity"}
    if not transfer.job.full_bundle:
        headers["Range"] = "bytes=" + ",".join(f"{start}-{end - 1}" for start, end in ranges)
    timeout = dynamic_request_timeout(
        total_bytes=expected,
        base_timeout_seconds=transfer.timeout,
        sock_read_timeout_seconds=transfer.timeout,
    )
    transfer.begin(ranges, mirror)
    started = time.perf_counter()
    async with session.get(url, headers=headers, timeout=timeout, allow_redirects=False) as response:
        transfer.debug("response", status=response.status, header_seconds=time.perf_counter() - started)
        if transfer.job.full_bundle:
            if response.status != 200:
                raise ManifestError(
                    "http_status",
                    "fetch",
                    retryable=True,
                    expected=200,
                    actual=response.status,
                )
        elif response.status != 206:
            # 只允许主动规划的整包 GET 消费 200 正文。错误响应在读头后立即关闭。
            validate_response(response.status, response.headers, ranges[0][0], expected)
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ManifestError("range_mismatch", "fetch", retryable=True, reason="encoding")
        if transfer.job.full_bundle:
            payload = await _body(response, expected + _FOOTER_ALLOWANCE, transfer)
            if len(payload) < expected:
                raise ManifestError(
                    "short_read", "fetch", retryable=True, expected=expected, actual=len(payload)
                )
            return [payload]
        content_type = response.headers.get("Content-Type", "")
        if content_type.lower().startswith("multipart/"):
            limit = expected + (len(ranges) + 1) * _PART_OVERHEAD
            body = await _body(response, limit, transfer)
            return parse_multipart(body, content_type, ranges)
        if len(ranges) != 1:
            return None
        validate_response(response.status, response.headers, ranges[0][0], expected)
        payload = await _body(response, expected, transfer)
        if len(payload) != expected:
            raise ManifestError("short_read", "fetch", retryable=True, expected=expected, actual=len(payload))
        return [payload]


async def fetch_job(
    session: aiohttp.ClientSession,
    urls: Sequence[str],
    job: BundleJob,
    attempt: int,
    transfer: Transfer,
) -> list[bytes]:
    """在给定镜像获取作业载荷，重试序号决定镜像轮转.

    Args:
        session: 当前批次的共享会话。
        urls: 清单的等价 Bundle 地址。
        job: 原生计划给出的作业。
        attempt: 从零计数的尝试序号。
        transfer: 累计请求统计和排错标识。

    Returns:
        每个压缩区间的原始字节，整包 GET 返回单元素列表。

    Raises:
        ManifestError: 响应无效、超时或传输失败。
    """
    mirror = (job.bundle_id + attempt) % len(urls)
    try:
        base = urlsplit(urls[mirror])
        url = base._replace(path=f"{base.path.rstrip('/')}/{job.bundle_id:016X}.bundle", fragment="").geturl()
        result = await _request(session, url, mirror, job.ranges, transfer)
        if result is not None:
            return result

        # 先退出原响应的上下文，再复用连接逐段重发，避免并发达到上限时互等。
        await run_blocking(
            emit,
            "downloader",
            logging.WARNING,
            "single_range_fallback",
            operation_id=transfer.diagnostics.operation_id,
            stage="fetch",
            manifest_id=transfer.manifest_id,
            bundle_id=job.bundle_id,
            request_id=transfer.request_id,
            ranges=len(job.ranges),
        )
        parts = []
        for region in job.ranges:
            segment = await _request(session, url, mirror, [region], transfer)
            if segment is None:
                raise ManifestError("range_mismatch", "fetch", retryable=True)
            parts.extend(segment)
        return parts
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise ManifestError("timeout", "fetch", retryable=True, reason=type(exc).__name__) from None
    except aiohttp.ClientPayloadError as exc:
        raise ManifestError("short_read", "fetch", retryable=True, reason=type(exc).__name__) from None
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        raise ManifestError(
            "transport_error",
            "fetch",
            retryable=not isinstance(exc, ValueError),
            reason=type(exc).__name__,
        ) from None


async def fetch_source(source: RangeSource, job: BundleJob, transfer: Transfer) -> list[bytes]:
    """从调用方区间源或本地目录读取同一份计划.

    Args:
        source: 可注入的同步区间源或 Bundle 目录。
        job: 作业的物理区间。
        transfer: 作业累计统计。

    Returns:
        按计划顺序排列的压缩区间。

    Raises:
        ManifestError: 本地源无法返回完整区间。
    """
    payloads = []
    for start, stop in job.ranges:
        transfer.begin([(start, stop)], None)
        try:
            data = await run_blocking(read_source, source, job.bundle_id, start, stop - start)
        except ManifestError as exc:
            transfer.transferred_bytes += exc.context.get("transferred_bytes", 0)
            raise
        transfer.transferred_bytes += len(data)
        payloads.append(data)
    return payloads
