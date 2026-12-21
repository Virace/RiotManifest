"""将固定版本中的逻辑文件作为可定位的只读流交付给调用方."""

from __future__ import annotations

import asyncio
import io
import operator
from collections.abc import Iterable
from typing import TYPE_CHECKING

from riotmanifest.errors import ManifestError

if TYPE_CHECKING:
    from riotmanifest.manifest import File
    from riotmanifest.reader._reader import Reader

_MAX_U64 = 2**64 - 1
_Ranges = Iterable[tuple[int, int]]


class FileSource(io.RawIOBase):
    """只读文件或借用窗口。精确区间读取独立于普通流游标."""

    # 仅承诺并发调用 read_at 和访问 version、size，不包括普通流游标操作。
    concurrent_reads = True

    def __init__(
        self,
        reader: Reader,
        file: File,
        *,
        parent: FileSource | None = None,
        offset: int = 0,
        length: int | None = None,
    ) -> None:
        """通过 Manifest.open 或已有源的 window 打开.

        Args:
            reader: 当前清单的共享读取器。
            file: 所属的固定文件视图。
            parent: 窗口借用的上层源。
            offset: 在上层源中的逻辑起点。
            length: 窗口长度，默认覆盖源文件。

        Raises:
            ManifestError: 文件版本不匹配、源已关闭或窗口越界。
        """
        super().__init__()
        self._reader = reader
        self._file = file
        self._parent = parent
        self._cursor = 0
        self._origin = 0
        self._size = file.size
        if reader._owner() is not file.manifest or (parent is not None and parent._file is not file):
            raise ManifestError("version_mismatch", "read", manifest_id=reader._manifest_id)
        if parent is not None or length is not None or offset:
            try:
                (window,) = (parent or self)._translate([(offset, file.size if length is None else length)])
                self._origin, self._size = window
            except ManifestError as error:
                raise error.with_context(manifest_id=reader._manifest_id, file_index=file.index) from None
        self._check()

    @property
    def name(self) -> str:
        """取得完整逻辑文件名，供上层格式定位内部资源.

        Returns:
            Manifest 内的相对路径。
        """
        return self._file.name

    @property
    def size(self) -> int:
        """取得本窗口的长度.

        Returns:
            以字节计的无符号 64 位长度。
        """
        return self._size

    @property
    def version(self) -> tuple[int, int, int, int]:
        """供借用方在使用缓存前核对文件区间，无需读取正文.

        Returns:
            清单 ID、文件索引、相对完整文件的起点和窗口长度。

        Raises:
            ManifestError: 本窗口、任一父窗口或清单已关闭。
        """
        self._check()
        return self._reader._manifest_id, self._file.index, self._origin, self._size

    @property
    def closed(self) -> bool:
        """检查窗口自身、上层源和清单的生命周期.

        Returns:
            任一上层已关闭时为真。
        """
        return super().closed or self._reader.closed or (self._parent is not None and self._parent.closed)

    def close(self) -> None:
        """结束本窗口及其子窗口的等待，保留上层文件和清单."""
        if not super().closed:
            super().close()
            self._reader._invalidate_closed()

    def _check(self) -> None:
        """在规划和交付前检查源，拒绝清单关闭后晚到的数据."""
        if self.closed:
            raise ManifestError(
                "closed",
                "read",
                manifest_id=self._file.manifest.manifest_id,
                file_index=self._file.index,
            )

    def _translate(self, ranges: _Ranges) -> tuple[tuple[int, int], ...]:
        """先在窗口坐标系内检查完整输入，再转换为文件逻辑偏移."""
        self._check()
        result = []
        try:
            for offset, length in ranges:
                if type(offset) is not int or type(length) is not int or offset < 0 or length < 0:
                    raise ManifestError("invalid_range", "plan")
                if offset + length > _MAX_U64:
                    raise ManifestError("overflow", "plan", logical_offset=offset, logical_length=length)
                if offset + length > self._size:
                    raise ManifestError(
                        "out_of_bounds",
                        "plan",
                        expected=self._size,
                        actual=offset + length,
                        logical_offset=offset,
                        logical_length=length,
                    )
                result.append((self._origin + offset, length))
        except (TypeError, ValueError):
            raise ManifestError("invalid_range", "plan") from None
        return tuple(result)

    def window(self, offset: int, length: int) -> FileSource:
        """创建带独立游标的借用窗口，无需读取正文.

        Args:
            offset: 相对当前窗口的起点。
            length: 子窗口的字节数。

        Returns:
            相对偏移从 0 开始的只读源。

        Raises:
            ManifestError: 上层已关闭或区间越界。
        """
        return FileSource(self._reader, self._file, parent=self, offset=offset, length=length)

    def read_at(self, offset: int, length: int) -> bytes:
        """同步精确读取一段数据，不移动游标.

        Args:
            offset: 相对窗口起点的字节偏移。
            length: 必须完整返回的字节数。

        Returns:
            已校验的原始文件字节。

        Raises:
            ManifestError: 源已关闭、区间越界、传输或校验失败。
        """
        return self.read_many([(offset, length)])[0]

    def read_many(self, ranges: _Ranges) -> list[bytes]:
        """一次规划并读取多个区间，合并重复和重叠需求.

        Args:
            ranges: 相对窗口的 (offset, length) 序列。

        Returns:
            按请求顺序排列的已校验原始字节。

        Raises:
            ManifestError: 任一区间无效、源已关闭、传输或校验失败。
        """
        with self._reader._operation(self, ranges) as read:
            return self._reader._finish(read)

    async def aread_at(self, offset: int, length: int) -> bytes:
        """异步精确读取一段数据，取消当前任务不影响同片的其他等待者.

        Args:
            offset: 相对窗口起点的字节偏移。
            length: 必须完整返回的字节数。

        Returns:
            已校验的原始文件字节。

        Raises:
            ManifestError: 源已关闭、区间越界、传输或校验失败。
        """
        return (await self.aread_many([(offset, length)]))[0]

    async def aread_many(self, ranges: _Ranges) -> list[bytes]:
        """异步读取多个区间，复用同步源的缓存和在途请求.

        Args:
            ranges: 相对窗口的 (offset, length) 序列。

        Returns:
            按请求顺序排列的已校验原始字节。

        Raises:
            ManifestError: 任一区间无效、源已关闭、传输或校验失败。
        """
        with self._reader._operation(self, ranges) as read:
            await asyncio.wrap_future(read.ready)
            return self._reader._finish(read)

    async def prefetch(self, ranges: _Ranges) -> None:
        """低优先级预取指定范围，只在预算内保留已验证的分片.

        Args:
            ranges: 相对窗口的 (offset, length) 序列。

        Raises:
            ManifestError: 任一区间无效、源已关闭、传输或校验失败。
        """
        with self._reader._operation(self, ranges, prefetch=True) as read:
            await asyncio.wrap_future(read.ready)
            self._reader._finish(read)

    def readable(self) -> bool:
        """报告流的只读能力.

        Returns:
            有效文件源支持读取。

        Raises:
            ManifestError: 源已关闭。
        """
        self._check()
        return True

    def seekable(self) -> bool:
        """报告流的定位能力.

        Returns:
            有效文件源支持定位。

        Raises:
            ManifestError: 源已关闭。
        """
        self._check()
        return True

    def tell(self) -> int:
        """查看当前流游标.

        Returns:
            相对窗口起点的偏移。

        Raises:
            ManifestError: 源已关闭。
        """
        self._check()
        return self._cursor

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """移动普通流游标，不触发网络读取.

        Args:
            offset: 相对基点的字节偏移。
            whence: SEEK_SET、SEEK_CUR 或 SEEK_END。

        Returns:
            新的窗口内游标。

        Raises:
            ManifestError: 源已关闭或位置超出 64 位范围。
            ValueError: 基点无效或结果位置为负。
        """
        self._check()
        positions = {io.SEEK_SET: 0, io.SEEK_CUR: self._cursor, io.SEEK_END: self._size}
        if whence not in positions:
            raise ValueError("无效的 seek 基点")
        pos = positions[whence] + operator.index(offset)
        if pos < 0:
            raise ValueError("文件游标不能为负")
        if pos > _MAX_U64:
            raise ManifestError("overflow", "plan", manifest_id=self._reader._manifest_id, file_index=self._file.index)
        self._cursor = pos
        return pos

    def read(self, size: int | None = -1) -> bytes:
        """从游标起读取，抵达窗口尾部时允许少于给定长度.

        Args:
            size: 最多读取的字节数，负值或 None 表示读到末尾。

        Returns:
            实际读取的字节，在窗口末端返回空串。

        Raises:
            ManifestError: 源已关闭、传输或校验失败。
        """
        self._check()
        count = -1 if size is None else operator.index(size)
        remaining = self._size - self._cursor
        if count == 0 or remaining <= 0:
            return b""
        payload = self.read_at(self._cursor, remaining if count < 0 else min(remaining, count))
        self._cursor += len(payload)
        return payload

    def readinto(self, buffer: bytearray | memoryview) -> int:
        """从游标起填充可写缓冲区，供 BufferedReader 等流封装使用.

        Args:
            buffer: 连续的可写字节缓冲区。

        Returns:
            实际写入的字节数。

        Raises:
            TypeError: 缓冲区只读或不连续。
            ManifestError: 源已关闭、传输或校验失败。
        """
        view = memoryview(buffer).cast("B")
        if view.readonly:
            raise TypeError("readinto 需要可写缓冲区")
        payload = self.read(len(view))
        view[: len(payload)] = payload
        return len(payload)
