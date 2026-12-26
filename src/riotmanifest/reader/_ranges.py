"""按需与批量读取共用的 HTTP 区间校验，所有内部端点均为左闭右开."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from riotmanifest.errors import ManifestError

PART_OVERHEAD = 16 << 10
_RANGE = re.compile(
    r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20}|\*)",
    re.IGNORECASE,
)


def _headers(status: int, headers: Mapping[str, str], *, multipart: bool = False) -> dict[str, str]:
    """读正文前拒绝整包、重复范围字段和非原始编码."""
    if status != 206:
        raise ManifestError(
            "range_ignored" if status == 200 else "http_status",
            "fetch",
            retryable=status in {200, 408, 429} or status >= 500,
            expected=206,
            actual=status,
        )

    fields: dict[str, str] = {}
    for key, value in headers.items():
        name = key.lower()
        if name not in {"content-range", "content-length", "content-encoding"} and not (multipart and name == "content-type"):
            continue
        if name in fields:
            raise ManifestError("range_mismatch", "fetch", retryable=True, reason="duplicate_header")
        fields[name] = value.strip()
    if fields.get("content-encoding", "identity").lower() != "identity":
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="invalid_header")
    return fields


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
    fields = _headers(status, headers)
    match = _RANGE.fullmatch(fields.get("content-range", ""))
    if match is None:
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


def multipart_type(status: int, headers: Mapping[str, str], limit: int) -> str:
    """按需多段请求只接收带边界的 206，读取正文前检查声明的大小."""
    fields = _headers(status, headers, multipart=True)
    content_type = fields.get("content-type", "")
    if "content-range" in fields or not content_type.lower().startswith("multipart/"):
        raise ManifestError("range_mismatch", "fetch", retryable=True, reason="expected_multipart")
    _marker(content_type)
    if "content-length" in fields:
        value = fields["content-length"]
        declared = int(value) if re.fullmatch(r"[0-9]{1,20}", value) else None
        if declared is None or declared > limit:
            raise ManifestError("short_read", "fetch", retryable=True, expected=limit, actual=declared)
    return content_type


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


def _marker(content_type: str) -> bytes:
    """只在收到多段响应时加载 MIME 解析器."""
    from aiohttp.helpers import parse_mimetype

    mime = parse_mimetype(content_type)
    boundary = mime.parameters.get("boundary", "")
    if (
        mime.type != "multipart"
        or mime.subtype != "byteranges"
        or len(mime.parameters.getall("boundary", [])) != 1
        or not re.fullmatch(r"[\x20-\x7e]{1,70}", boundary)
    ):
        raise ManifestError("invalid_multipart", "fetch", retryable=True, reason="boundary")
    return b"--" + boundary.encode("ascii")


def parse_multipart(body: bytes, content_type: str, ranges: Sequence[tuple[int, int]]) -> list[bytes]:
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
    marker = _marker(content_type)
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
        end = body.find(b"\r\n\r\n", cursor, cursor + PART_OVERHEAD)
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
