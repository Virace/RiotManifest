"""为区间、调度和文件保护测试组装可控数据，格式兼容性另用实际清单验证."""

from __future__ import annotations

import hashlib
import hmac
import struct
import sys

import blake3
import flatbuffers

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd


def reference_id(data: bytes, algorithm: int) -> int:
    """用独立的 Python 实现生成测试分片标识.

    Args:
        data: 测试提供的原始内容。
        algorithm: RMAN 算法编号。

    Returns:
        最低八字节的小端标识。未知编号仅用于拒绝路径。
    """
    if algorithm == 3:
        key = hashlib.sha256(data).digest()
        value = b"\x00\x00\x00\x01"
        result = 0
        for _ in range(32):
            value = hmac.digest(key, value, "sha256")
            result ^= int.from_bytes(value[:8], "little")
        return result
    if algorithm in (1, 2):
        digest = (hashlib.sha512 if algorithm == 1 else hashlib.sha256)(data).digest()
    else:
        digest = blake3.blake3(data).digest()
    return int.from_bytes(digest[:8], "little")


def build_manifest(
    files: dict[str, list[bytes]],
    *,
    manifest_id: int = 1,
    hash_type: int = 4,
    chunks_per_bundle: int | None = None,
    flags: dict[str, list[str]] | None = None,
    links: dict[str, str] | None = None,
    parameters: tuple[int, ...] | None = None,
    indices: dict[str, int] | None = None,
) -> tuple[bytes, dict[int, bytes]]:
    """生成分片有明确边界的小型离线清单及可按范围读取的物理数据.

    Args:
        files: 文件路径和有序明文分片，重复分片只存一次。
        manifest_id: 用来区分版本的标识。
        hash_type: 缺省使用的算法编号。
        chunks_per_bundle: 每包最多存多少个独立分片，None 保存在同一包。
        flags: 各文件的标记。
        links: 各文件的链接目标。
        parameters: 显式参数表，空元组用于验证缺表行为。
        indices: 需要在文件表中显式写入的参数索引。

    Returns:
        原始 RMAN 字节与从 1 开始的 Bundle ID 到压缩正文的映射。
    """
    builder = flatbuffers.Builder(1024)
    params = (hash_type,) if parameters is None else parameters
    labels = sorted({item for group in (flags or {}).values() for item in group})
    packed: dict[int, tuple[bytes, int]] = {}
    records = []
    for file_id, (name, pieces) in enumerate(files.items(), 1):
        param = (indices or {}).get(name, 0)
        algorithm = params[param] if param < len(params) else hash_type
        ids = []
        for data in pieces:
            chunk_id = reference_id(data, algorithm)
            ids.append(chunk_id)
            if chunk_id not in packed:
                packed[chunk_id] = (zstd.compress(data), len(data))
        builder.StartVector(8, len(ids), 8)
        for chunk_id in reversed(ids):
            builder.PrependUint64(chunk_id)
        references = builder.EndVector()
        filename = builder.CreateString(name)
        mask = sum(1 << labels.index(label) for label in (flags or {}).get(name, ()))
        link = builder.CreateString(links[name]) if links and name in links else None
        builder.StartObject(13)
        builder.PrependUint64Slot(0, file_id, 0)
        builder.PrependUint64Slot(2, sum(map(len, pieces)), 0)
        builder.PrependUOffsetTRelativeSlot(3, filename, 0)
        builder.PrependUint64Slot(4, mask, 0)
        builder.PrependUOffsetTRelativeSlot(7, references, 0)
        if link:
            builder.PrependUOffsetTRelativeSlot(9, link, 0)
        builder.PrependUint8Slot(11, param, 0)
        records.append(builder.EndObject())

    bundles = {}
    bundle_rows = []
    entries = list(packed.items())
    step = chunks_per_bundle or len(entries) or 1
    for start in range(0, len(entries), step):
        rows = []
        body = bytearray()
        for chunk_id, (compressed, size) in entries[start : start + step]:
            builder.StartObject(3)
            builder.PrependUint64Slot(0, chunk_id, 0)
            builder.PrependUint32Slot(1, len(compressed), 0)
            builder.PrependUint32Slot(2, size, 0)
            rows.append(builder.EndObject())
            body.extend(compressed)
        bundle_id = len(bundles) + 1
        bundles[bundle_id] = bytes(body)
        chunks = builder.CreateVectorOfTables(rows)
        builder.StartObject(2)
        builder.PrependUint64Slot(0, bundle_id, 0)
        builder.PrependUOffsetTRelativeSlot(1, chunks, 0)
        bundle_rows.append(builder.EndObject())

    flag_rows = []
    for index, value in enumerate(labels, 1):
        text = builder.CreateString(value)
        builder.StartObject(2)
        builder.PrependUint8Slot(0, index, 0)
        builder.PrependUOffsetTRelativeSlot(1, text, 0)
        flag_rows.append(builder.EndObject())
    param_rows = []
    for algorithm in params:
        builder.StartObject(2)
        builder.PrependUint8Slot(1, algorithm, 0)
        param_rows.append(builder.EndObject())
    offsets = {
        slot: builder.CreateVectorOfTables(rows)
        for slot, rows in ((0, bundle_rows), (1, flag_rows), (2, records), (5, param_rows))
        if rows
    }
    builder.StartObject(6)
    for slot, offset in offsets.items():
        builder.PrependUOffsetTRelativeSlot(slot, offset, 0)
    builder.Finish(builder.EndObject())
    raw = bytes(builder.Output())
    payload = zstd.compress(raw)
    header = struct.pack("<4sBBHIIQI", b"RMAN", 2, 1, 1 << 9, 28, len(payload), manifest_id, len(raw))
    return header + payload, bundles
