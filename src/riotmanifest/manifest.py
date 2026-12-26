"""固定 RMAN 清单的只读查询视图与公开入口.

原生索引持有物理位置和有序引用，Python 仅在访问时构造文件、分片或区间视图。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, NamedTuple, overload
from urllib.parse import urlsplit

from riotmanifest import _native
from riotmanifest.diagnostics import emit, operation_id
from riotmanifest.errors import ManifestError
from riotmanifest.reader import ChunkStore, FileSource, RangeSource, Reader, ReaderStats
from riotmanifest.utils.http_client import HttpClientError, http_get_bytes

if TYPE_CHECKING:
    from aiohttp.abc import AbstractResolver

    from riotmanifest.downloader import ProgressCallback

_DEFAULT_MIRROR = "https://lol.dyn.riotcdn.net/channels/public/bundles/"
_MAX_U64 = (1 << 64) - 1


class Chunk(NamedTuple):
    """分片的物理位置。offset 与 compressed_size 属于 Bundle，size 是展开字节数."""

    id: int
    bundle_id: int
    offset: int
    compressed_size: int
    size: int


class Part(NamedTuple):
    """单个读取片段。offset 相对已展开分片，output 相对第 request 个请求的结果."""

    request: int
    offset: int
    length: int
    output: int
    chunk: Chunk


class Plan(NamedTuple):
    """一组文件区间的只读计划。相同分片可以有多个逻辑写入位置."""

    hash_type: int
    parts: tuple[Part, ...]

    @property
    def transfer_bytes(self) -> int:
        """按空缓存估算目标分片的压缩总量.

        Returns:
            去重后的压缩字节数，不含间隙、重试和协议开销。
        """
        return sum({part.chunk.id: part.chunk.compressed_size for part in self.parts}.values())


class ReadBatch(NamedTuple):
    """按原始索引切片 [start, end) 的冷缓存估算。transfer_bytes 包含预计间隙."""

    start: int
    end: int
    logical_bytes: int
    expanded_bytes: int
    compressed_bytes: int
    transfer_bytes: int
    oversized: bool


def _validate_range(offset: int, length: int) -> None:
    if type(offset) is not int or type(length) is not int or min(offset, length) < 0:
        raise ValueError
    if max(offset, length) > _MAX_U64:
        raise OverflowError


def _limit(value: int | None) -> int:
    if value is None:
        return _MAX_U64
    if type(value) is not int or not 0 <= value <= _MAX_U64:
        raise ValueError("分批预算必须是无符号 64 位整数")
    return value


def verify_chunk(chunk: Chunk, hash_type: int, data: bytes) -> None:
    """按目标清单校验单个完整的已展开分片，不读文件或访问网络.

    Args:
        chunk: 目标文件的分片，例如 file.chunks[0]。
        hash_type: 目标文件的 file.hash_type 或读取计划的 plan.hash_type。
        data: 该分片完整的展开字节。

    Raises:
        ManifestError: 算法不受支持、展开长度不符或内容 ID 不符。
    """
    if type(hash_type) is not int or not 0 <= hash_type <= 255:
        raise ManifestError("unsupported_hash", "parameters", chunk_id=chunk.id, bundle_id=chunk.bundle_id)
    _native.verify_chunk(chunk, hash_type, data)


def restore(chunk: Chunk, hash_type: int, compressed: bytes) -> bytes:
    """展开并校验完整的物理分片.

    Args:
        chunk: 来自索引的分片位置与预期长度。
        hash_type: 该文件适用的校验算法。
        compressed: 整个压缩分片的正文。

    Returns:
        已按长度和内容验证的原始字节。

    Raises:
        ManifestError: 压缩长度、解压、展开长度或内容校验失败。
    """
    return _native.restore(chunk, hash_type, compressed)


@dataclass(frozen=True, slots=True)
class _Chunks(Sequence[Chunk]):
    """以有序文件引用或物理记录为下标，避免在打开时导出整张表."""

    _index: _native.Index
    _start: int
    _count: int
    _reference: bool

    def __len__(self) -> int:
        """返回本视图的分片数，保留重复项."""
        return self._count

    @overload
    def __getitem__(self, index: int) -> Chunk: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[Chunk, ...]: ...

    def __getitem__(self, index: int | slice) -> Chunk | tuple[Chunk, ...]:
        """按当前视图的相对下标读取一个位置或显式请求的子序列."""
        if isinstance(index, slice):
            return tuple(self[i] for i in range(*index.indices(self._count)))
        pos = range(self._count)[index]
        return Chunk(*self._index.chunk(self._start + pos, self._reference))


class Bundle(NamedTuple):
    """物理分片集合。size 为压缩分片区长度，不含可选尾部索引."""

    id: int
    size: int
    chunks: Sequence[Chunk]


@dataclass(frozen=True, slots=True)
class File:
    """固定清单中的一个文件，引用和校验参数始终从所属原生索引取得."""

    manifest: Manifest = field(repr=False)
    index: int
    name: str = field(init=False)
    id: int = field(init=False)
    size: int = field(init=False)
    link: str | None = field(init=False)
    flags: tuple[str, ...] = field(init=False)
    parameter: int | None = field(init=False)
    chunks: Sequence[Chunk] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """用经过边界检查的原生行初始化元数据，不复制分片序列."""
        native = self.manifest._index
        name, file_id, size, link, flags, parameter, start, count = native.file(self.index)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "id", file_id)
        object.__setattr__(self, "size", size)
        object.__setattr__(self, "link", link)
        object.__setattr__(self, "flags", tuple(flags))
        object.__setattr__(self, "parameter", parameter)
        object.__setattr__(self, "chunks", _Chunks(native, start, count, True))

    @property
    def chunk_count(self) -> int:
        """统计逻辑文件的分片引用.

        Returns:
            引用数，包含每次重复出现。
        """
        return len(self.chunks)

    @property
    def hash_type(self) -> int:
        """取得实际使用的分片校验算法.

        Returns:
            算法编号，缺省参数索引取第 0 项。

        Raises:
            ManifestError: 缺少参数表、索引越界或算法不受支持。
        """
        return self.manifest._index.hash_type(self.index)

    def hexdigest(self) -> str:
        """标识同一算法下的有序分片序列.

        Returns:
            算法编号与有序分片 ID 的 BLAKE3 摘要，不能用作文件正文摘要。

        Raises:
            ManifestError: 无法确定校验参数。
        """
        return self.manifest._index.digest(self.index)

    def plan(self, ranges: Iterable[tuple[int, int]]) -> Plan:
        """规划多段读取，不查询缓存或发出请求.

        Args:
            ranges: 按交付顺序给出的 (offset, length)，均以文件字节计。

        Returns:
            由原生索引计算的片段与校验算法。

        Raises:
            ManifestError: 范围无效、溢出、越界，或文件无法还原。
        """
        try:
            args = list(ranges)
            for offset, length in args:
                _validate_range(offset, length)
            algorithm, parts = self.manifest._index.plan(self.index, args)
        except (TypeError, ValueError, OverflowError) as exc:
            code = "overflow" if isinstance(exc, OverflowError) else "invalid_range"
            raise ManifestError(code, "plan", file_index=self.index, manifest_id=self.manifest.manifest_id) from None
        return Plan(algorithm, tuple(Part(i, start, size, dest, Chunk(*chunk)) for i, start, size, dest, chunk in parts))

    def plan_batches(
        self,
        ranges: Iterable[tuple[int, int]],
        *,
        max_logical_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
        max_compressed_bytes: int | None = None,
    ) -> tuple[ReadBatch, ...]:
        """按消费顺序规划本文件的批次，预算和返回值与 Manifest.plan_batches 一致.

        Args:
            ranges: 按消费顺序给出的 (offset, length)。
            max_logical_bytes: 每批逻辑请求字节上限，含重复请求。
            max_expanded_bytes: 每批去重分片的展开字节上限。
            max_compressed_bytes: 每批去重分片的压缩字节上限，不含间隙。

        Returns:
            含原请求下标和冷缓存成本的批次。单项超预算时单独成批。
        """
        return self.manifest.plan_batches(
            ((self, offset, length) for offset, length in ranges),
            max_logical_bytes=max_logical_bytes,
            max_expanded_bytes=max_expanded_bytes,
            max_compressed_bytes=max_compressed_bytes,
        )

    def open(self) -> FileSource:
        """打开独立游标，与同清单文件共享验证缓存和在途请求.

        Returns:
            可用于 with 的只读区间源。

        Raises:
            ManifestError: 清单已关闭或目标为链接。
        """
        return self.manifest.open(self)


class _Files(Mapping[str, File]):
    """按原始路径精确查询，迭代时保留清单顺序."""

    def __init__(self, manifest: Manifest) -> None:
        """持有清单，保障借出的视图与其版本一致."""
        self._manifest = manifest

    def __len__(self) -> int:
        """返回可查询的文件数."""
        return self._manifest.file_count

    def __iter__(self) -> Iterator[str]:
        """只为调用者真正遍历到的文件取出名称."""
        for index in range(len(self)):
            yield self._manifest._index.file_name(index)

    def __getitem__(self, name: str) -> File:
        """按路径检索，保留 Mapping 对缺失键的约定."""
        index = self._manifest._index.file_index(name)
        if index is None:
            raise KeyError(name)
        return self._manifest.file_at(index)


def _load(source: str | PathLike[str] | bytes) -> bytes:
    """打开指定原始清单，失败只带原因类型，避免暴露本地路径和 URL 参数."""
    if isinstance(source, bytes):
        return source
    if isinstance(source, str) and source.lower().startswith(("http://", "https://")):
        try:
            return http_get_bytes(source)
        except HttpClientError as error:
            raise ManifestError(
                "source_error",
                "fetch",
                retryable=error.retryable,
                reason=error.reason or type(error).__name__,
                status=error.status,
            ) from None
        except (ValueError, OSError) as error:
            raise ManifestError(
                "source_error", "fetch", retryable=isinstance(error, OSError), reason=type(error).__name__
            ) from None
    try:
        return Path(source).read_bytes()
    except (OSError, ValueError, TypeError) as error:
        raise ManifestError("io", "read", reason=type(error).__name__, errno=getattr(error, "errno", None)) from None


class Manifest:
    """打开一份固定版本的 RMAN。读取和规划不要求输出目录."""

    def __init__(
        self,
        source: str | PathLike[str] | bytes,
        *,
        expected_id: int | None = None,
        bundle_urls: Sequence[str] | None = None,
        range_source: RangeSource | None = None,
        chunk_store: ChunkStore | None = None,
        cache_bytes: int = 64 << 20,
        read_gap_bytes: int = 0,
        read_max_ranges: int = 1,
        concurrency: int = 16,
        max_retries: int = 5,
        timeout: float = 30.0,
        gap_tolerance: int = 32 << 10,
        max_ranges_per_request: int = 30,
        full_bundle_threshold: float | None = None,
        download_buffer_bytes: int = 128 << 20,
        resolver: AbstractResolver | None = None,
    ) -> None:
        """建立原生索引，不拉取任何 Bundle 正文.

        Args:
            source: 本地清单路径、HTTP(S) URL 或完整 RMAN 字节。
            expected_id: 固定的 64 位清单 ID。与头部不符时，在解压前拒绝输入。
            bundle_urls: 等价的 Bundle 镜像目录，默认使用 Riot 公共镜像。
            range_source: 本地 Bundle 目录或同步的 (bundle_id, offset, length) 读取函数。
            chunk_store: 可跨清单共享的完整展开分片存储，仅用于按需读取。
            cache_bytes: 已验证的按需读取缓存上限，0 禁用。
            read_gap_bytes: 单次按需请求允许跨过的间隙总字节数，0 仅合并紧邻分片，上限 32 KiB。
            read_max_ranges: 单次按需请求的段数上限，1 到 32。默认 1，仅多段来源和内置 HTTP 支持。
            concurrency: 请求并发上限。
            max_retries: 首次请求后的额外重试次数。
            timeout: 单次区间连接和读取超时秒数。
            gap_tolerance: 批量下载合并压缩区间时允许的最大间隙。
            max_ranges_per_request: 每次批量请求允许的最大段数。
            full_bundle_threshold: 显式启用整包的覆盖率阈值，默认关闭。
            download_buffer_bytes: 并发批量作业预计压缩正文预算。
            resolver: 批量传输的可选 aiohttp DNS 解析器。

        Raises:
            ManifestError: 清单不可读取、损坏或不受支持。
            ValueError: 参数超出可用范围。
        """
        if expected_id is not None and (type(expected_id) is not int or not 0 <= expected_id <= _MAX_U64):
            raise ValueError("expected_id 必须是无符号 64 位整数")
        if isinstance(bundle_urls, str):
            raise TypeError("bundle_urls 需要 URL 序列")
        self.bundle_urls = tuple(bundle_urls) if bundle_urls is not None else (_DEFAULT_MIRROR,)
        if any(urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc for url in self.bundle_urls):
            raise ValueError("Bundle 镜像必须为 HTTP(S) URL")
        if (
            any(type(value) is not int for value in (gap_tolerance, max_ranges_per_request, download_buffer_bytes))
            or not 0 <= gap_tolerance <= _MAX_U64
            or not 1 <= max_ranges_per_request <= _MAX_U64
            or download_buffer_bytes < 1
        ):
            raise ValueError("批量传输的间隙、段数或内存预算无效")
        if full_bundle_threshold is not None and not 0 < full_bundle_threshold <= 1:
            raise ValueError("整包阈值需要在 (0, 1] 内")
        self.range_source = range_source
        self.resolver = resolver
        self.concurrency = concurrency
        self.max_retries = max_retries
        self.timeout = timeout
        self.gap_tolerance = gap_tolerance
        self.max_ranges_per_request = max_ranges_per_request
        self.full_bundle_threshold = full_bundle_threshold
        self.download_buffer_bytes = download_buffer_bytes
        op = operation_id()
        start = perf_counter()
        diagnostics = logging.getLogger("riotmanifest.index").isEnabledFor(logging.DEBUG)
        raw = b""
        try:
            raw = _load(source)
            self._index = _native.Index(raw, expected_id=expected_id, diagnostics=diagnostics)
        except ManifestError as exc:
            context: dict[str, object] = {"operation_id": op}
            if len(raw) >= 24 and raw[:4] == b"RMAN":
                context["manifest_id"] = int.from_bytes(raw[16:24], "little")
            emit("index", logging.ERROR, "open_failed", stage=exc.stage, code=exc.code, **exc.context, **context)
            raise exc.with_context(**context) from None
        (
            self._manifest_id,
            self._minor,
            self.file_count,
            self.bundle_count,
            self.chunk_count,
            self.unique_chunk_count,
            self.reference_count,
        ) = self._index.summary()
        self._reader = Reader(
            self,
            bundle_urls=self.bundle_urls,
            source=range_source,
            chunk_store=chunk_store,
            cache_bytes=cache_bytes,
            read_gap_bytes=read_gap_bytes,
            read_max_ranges=read_max_ranges,
            concurrency=concurrency,
            max_retries=max_retries,
            timeout=timeout,
        )
        if diagnostics:
            for stage, elapsed, length in self._index.diagnostics():
                emit(
                    "index",
                    logging.DEBUG,
                    "native_stage_completed",
                    operation_id=op,
                    stage=stage,
                    manifest_id=self.manifest_id,
                    elapsed_seconds=elapsed,
                    input_bytes=length,
                    core_version=_native.CORE_VERSION,
                )
        emit(
            "index",
            logging.DEBUG,
            "index_ready",
            operation_id=op,
            stage="index",
            manifest_id=self.manifest_id,
            file_count=self.file_count,
            chunk_count=self.chunk_count,
            elapsed_seconds=perf_counter() - start,
            core_version=_native.CORE_VERSION,
        )

    @property
    def manifest_id(self) -> int:
        """读取固定清单的身份.

        Returns:
            RMAN 头部声明的无符号 64 位整数。
        """
        return self._manifest_id

    @property
    def version(self) -> tuple[int, int]:
        """取得 RMAN 格式版本.

        Returns:
            主、次版本号，与游戏版本无关。
        """
        return (2, self._minor)

    @property
    def files(self) -> Mapping[str, File]:
        """按路径查询文件.

        Returns:
            不预先构造所有 Python 文件对象的只读映射。
        """
        return _Files(self)

    @property
    def bundles(self) -> tuple[Bundle, ...]:
        """按清单顺序查询物理 Bundle.

        Returns:
            每项只持有该 Bundle 的分片视图。
        """
        return tuple(
            Bundle(bundle_id, size, _Chunks(self._index, start, count, False))
            for bundle_id, size, start, count in map(self._index.bundle, range(self.bundle_count))
        )

    def chunk_locations(self, chunk_id: int) -> tuple[Chunk, ...]:
        """查找同一分片的所有物理副本.

        Args:
            chunk_id: 无符号 64 位分片标识。

        Returns:
            所有匹配位置，未命中时为空元组。
        """
        return tuple(Chunk(*row) for row in self._index.locations(chunk_id))

    def file_at(self, index: int) -> File:
        """按清单表顺序取单个文件视图.

        Args:
            index: 从 0 开始的索引。

        Returns:
            绑定当前清单的文件。

        Raises:
            ManifestError: 索引无效。
        """
        if not 0 <= index < self.file_count:
            raise ManifestError("invalid_file", "index", file_index=index, manifest_id=self.manifest_id)
        return File(self, index)

    def filter_files(
        self,
        pattern: str | None = None,
        flag: str | Iterable[str] | None = None,
    ) -> Iterator[File]:
        """按路径正则和语言标记过滤文件.

        Args:
            pattern: 忽略大小写的正则表达式。
            flag: 单个或多个精确标记，命中任一即保留。

        Yields:
            按清单顺序匹配的文件。
        """
        regex = re.compile(pattern, re.IGNORECASE) if pattern else None
        flags = {flag} if isinstance(flag, str) else set(flag or ())
        for i in range(self.file_count):
            if regex and not regex.search(self._index.file_name(i)):
                continue
            item = self.file_at(i)
            if not flags or not flags.isdisjoint(item.flags):
                yield item

    def resolve(self, file: File | str) -> File:
        """解析路径并拒绝跨清单混用文件视图.

        Args:
            file: 当前清单内的文件或完整相对路径。

        Returns:
            已验证归属的文件视图。

        Raises:
            ManifestError: 路径不存在、版本不符或源已关闭。
        """
        self._require_open()
        if isinstance(file, str):
            try:
                return self.files[file]
            except KeyError:
                raise ManifestError("invalid_file", "read", manifest_id=self.manifest_id) from None
        if not isinstance(file, File) or file.manifest is not self:
            raise ManifestError(
                "version_mismatch",
                "read",
                manifest_id=self.manifest_id,
                expected=self.manifest_id,
                actual=file.manifest.manifest_id if isinstance(file, File) else None,
            )
        return file

    def plan_batches(
        self,
        requests: Iterable[tuple[File | str, int, int]],
        *,
        max_logical_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
        max_compressed_bytes: int | None = None,
    ) -> tuple[ReadBatch, ...]:
        """按输入顺序取满足全部预算的最长连续批次，不读取 Bundle.

        Args:
            requests: 本清单的 (文件或路径, offset, length)，重复项和空区间都保留原位置。
            max_logical_bytes: 每批请求长度之和的上限。
            max_expanded_bytes: 每批跨文件去重后分片的展开字节上限。
            max_compressed_bytes: 每批去重后分片的压缩字节上限，不含间隙。

        Returns:
            各批独立按冷缓存估算。单项超预算时独占一批并标记 oversized。

        Raises:
            ManifestError: 文件不可用，或任一区间无效。
            ValueError: 预算不是无符号 64 位整数。
        """
        self._require_open()
        budget = (_limit(max_logical_bytes), _limit(max_expanded_bytes), _limit(max_compressed_bytes))
        indices: dict[str, int] = {}
        rows = []
        index = None
        try:
            for file, offset, length in requests:
                if isinstance(file, str):
                    if file not in indices:
                        indices[file] = self.resolve(file).index
                    index = indices[file]
                else:
                    index = self.resolve(file).index
                _validate_range(offset, length)
                rows.append((index, offset, length))
        except (TypeError, ValueError, OverflowError) as exc:
            code = "overflow" if isinstance(exc, OverflowError) else "invalid_range"
            raise ManifestError(code, "plan", file_index=index, manifest_id=self.manifest_id) from None
        return tuple(ReadBatch(*row) for row in self._reader._plan_batches(self._index, rows, budget))

    def open(self, file: File | str) -> FileSource:
        """按路径或视图打开原始逻辑文件，此时不发出正文请求.

        Args:
            file: 清单中的普通文件或其路径。

        Returns:
            支持同步定位、异步区间和子窗口的只读数据源。

        Raises:
            ManifestError: 文件无效、跨版本、源已关闭或目标是链接。
        """
        resolved = self.resolve(file)
        if resolved.link:
            raise ManifestError("invalid_file", "read", manifest_id=self.manifest_id, file_index=resolved.index)
        return self._reader.open(resolved)

    @property
    def stats(self) -> ReaderStats:
        """查看区间读取的累计统计.

        Returns:
            本清单的读量和缓存快照，批量下载另计。
        """
        return self._reader.stats

    @property
    def closed(self) -> bool:
        """检查清单是否已关闭.

        Returns:
            所有借用源均已失效时为真。
        """
        return self._reader.closed

    def _require_open(self) -> None:
        """在新操作开始前检查清单生命周期，避免关闭后继续访问网络."""
        if self.closed:
            raise ManifestError("closed", "read", manifest_id=self.manifest_id)

    def close(self) -> None:
        """关闭读取器，释放缓存并使借出的文件源和窗口全部失效."""
        self._reader.close()

    def __enter__(self) -> Manifest:
        """进入当前清单，禁止重新打开已失效的数据源."""
        self._require_open()
        return self

    def __exit__(self, *exc: object) -> None:
        """退出时关闭文件读取器."""
        self.close()

    async def download(
        self,
        files: Iterable[File | str],
        output_dir: str | PathLike[str],
        *,
        concurrency: int | None = None,
        raise_on_error: bool = True,
        progress_callback: ProgressCallback | None = None,
        progress_interval_seconds: float | None = 1.0,
    ) -> tuple[bool, ...]:
        """一次提交批量下载，按目标文件原子替换，不管理安装状态.

        Args:
            files: 本清单文件或路径。
            output_dir: 本次下载目录。
            concurrency: 可选并发上限。
            raise_on_error: 部分失败时是否抛出包含明细的异常。
            progress_callback: 批量进度回调。
            progress_interval_seconds: 周期上报间隔，None 或非正数禁用。

        Returns:
            按输入顺序排列的结果，链接只跳过不落盘。

        Raises:
            ManifestError: 文件来自其他版本、源已关闭或批量下载失败。
        """
        from riotmanifest.downloader import download

        self._require_open()
        return await download(
            self,
            files,
            output_dir,
            concurrency=concurrency,
            raise_on_error=raise_on_error,
            progress_callback=progress_callback,
            progress_interval_seconds=progress_interval_seconds,
        )
