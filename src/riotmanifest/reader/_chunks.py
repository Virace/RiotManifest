"""完整展开分片的身份与外部存储协议."""

from __future__ import annotations

from typing import NamedTuple, Protocol


class ChunkKey(NamedTuple):
    """展开分片的身份，与清单 ID、物理位置及压缩方式无关."""

    hash_type: int
    chunk_id: int
    size: int


class ChunkStore(Protocol):
    """调用方持有的同步存储。多个工作线程或清单可以并发访问."""

    def get(self, key: ChunkKey, /) -> bytes | None:
        """返回完整展开字节，未命中返回 None。读取器会重新校验."""
        ...

    def put(self, key: ChunkKey, data: bytes, /) -> None:
        """保存已校验的完整展开字节，可覆盖同键的损坏记录."""
        ...
