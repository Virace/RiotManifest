"""同一份清单内的区间规划、在途共享和已验证分片缓存."""

from __future__ import annotations

import logging
import math
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from threading import RLock
from time import perf_counter
from typing import TYPE_CHECKING
from weakref import ref

import urllib3

from riotmanifest import _native
from riotmanifest.diagnostics import emit, operation_id
from riotmanifest.errors import ManifestError
from riotmanifest.reader._chunks import ChunkKey, ChunkStore
from riotmanifest.reader._source import FileSource
from riotmanifest.reader._transport import MultiRangeSource, RangeSource, Regions, fetch_remote, read_ranges, read_source

if TYPE_CHECKING:
    from riotmanifest.manifest import Chunk, File, Manifest, Plan

_Ranges = Iterable[tuple[int, int]]
_MAX_DECODED_BATCH = 2 * 1024**2
_MAX_REQUEST_BYTES = 2 * 1024**2
_MAX_DECODED_CHUNKS = 512
_STORE_BATCH = 128
_LOGGER = logging.getLogger("riotmanifest.reader")


@dataclass(slots=True)
class ReaderStats:
    """单份清单累计读量。缓存和在途命中均按每次操作中的唯一分片计."""

    requests: int = 0
    transferred_bytes: int = 0
    logical_bytes: int = 0
    decoded_bytes: int = 0
    cache_hits: int = 0
    shared_hits: int = 0
    cache_bytes: int = 0
    retries: int = 0
    useful_bytes: int = 0
    store_hits: int = 0
    store_errors: int = 0


@dataclass(slots=True)
class _Read:
    """每个等待者独立完成或取消，预取只填缓存，不在操作中累积正文."""

    id: str
    source: FileSource
    ranges: tuple[tuple[int, int], ...]
    plan: Plan
    prefetch: bool
    ready: Future[BaseException | None] = field(default_factory=Future)
    missing: set[ChunkKey] = field(default_factory=set)
    targets: dict[int, list[int]] = field(default_factory=dict)
    pieces: list[bytes] = field(default_factory=list)

    def __post_init__(self) -> None:
        """把同一分片的目标放在一起，先裁片再等待，避免稀疏读取长期持有整片."""
        if not self.prefetch:
            self.pieces = [b""] * len(self.plan.parts)
            for index, part in enumerate(self.plan.parts):
                self.targets.setdefault(part.chunk.id, []).append(index)

    def _accept(self, chunk_id: int, payload: bytes) -> None:
        """按计划位置写入每个有序片段，预取不持有缓存之外的正文."""
        if not self.prefetch:
            for index in self.targets.pop(chunk_id):
                part = self.plan.parts[index]
                self.pieces[index] = payload[part.offset : part.offset + part.length]


@dataclass(slots=True)
class _Flight:
    """只共享同算法、同 ID、同展开长度的分片."""

    key: ChunkKey
    chunk: Chunk
    request_id: str
    waiters: dict[str, _Read]


@dataclass(slots=True)
class _Job:
    """同一次来源调用的分片和各连续段的结束下标。空下标表示先查外部存储."""

    flights: list[_Flight]
    ends: tuple[int, ...]

    def regions(self) -> Regions:
        """每个连续段独立保留物理基址，段间的空洞不计入传输量."""
        result = []
        start = 0
        for end in self.ends:
            last = self.flights[end - 1].chunk
            result.append((self.flights[start].chunk.offset, last.offset + last.compressed_size))
            start = end
        return tuple(result)


class Reader:
    """清单级读取器。所有文件和窗口共用连接池、并发上限和字节预算."""

    def __init__(
        self,
        manifest: Manifest,
        *,
        bundle_urls: Sequence[str],
        source: RangeSource | None = None,
        chunk_store: ChunkStore | None = None,
        cache_bytes: int = 64 * 1024**2,
        read_gap_bytes: int = 0,
        read_max_ranges: int = 1,
        concurrency: int = 16,
        max_retries: int = 5,
        timeout: float = 30.0,
    ) -> None:
        """绑定固定的清单，首次读取时才启动工作线程.

        Args:
            manifest: 索引的持有者。
            bundle_urls: 可互换的 Bundle 镜像前缀。
            source: 可选的本地目录或同步区间函数，指定后不访问镜像。
            chunk_store: 可选的完整展开分片存储，读写由工作线程执行。
            cache_bytes: 已校验正文缓存上限，0 关闭缓存。
            read_gap_bytes: 每次物理请求允许跨过的累计间隙字节数。
            read_max_ranges: 支持多段的来源每次最多接收的独立区间数，默认单段。
            concurrency: 同时执行的来源请求和外部存储任务总数上限。
            max_retries: 首次请求失败后允许的额外尝试次数。
            timeout: 每次连接及读取的超时秒数。

        Raises:
            ValueError: 缺少可用数据源或资源限制无效。
        """
        if source is None and not bundle_urls:
            raise ValueError("区间读取需要 Bundle 镜像或 range_source")
        if type(read_gap_bytes) is not int or not 0 <= read_gap_bytes <= 32 << 10:
            raise ValueError("read_gap_bytes 必须是 0 到 32768 之间的整数")
        if type(read_max_ranges) is not int or not 1 <= read_max_ranges <= 32:
            raise ValueError("read_max_ranges 必须是 1 到 32 之间的整数")
        if (
            any(type(value) is not int for value in (cache_bytes, max_retries, concurrency))
            or cache_bytes < 0
            or max_retries < 0
            or concurrency < 1
            or timeout <= 0
            or not math.isfinite(timeout)
        ):
            raise ValueError("缓存或重试次数不能为负，读取并发数及超时时间须为正数")
        # 文件视图持有清单即可，读取器反向持有会让大索引等到循环垃圾回收才释放。
        self._owner = ref(manifest)
        self._manifest_id = manifest.manifest_id
        self._urls = tuple(bundle_urls)
        self._source = source
        self._multi = source if read_max_ranges > 1 and isinstance(source, MultiRangeSource) else None
        self._max_ranges = read_max_ranges if source is None or self._multi is not None else 1
        self._store = chunk_store
        self._timeout = timeout
        self._max_retries = max_retries
        self._pool = urllib3.PoolManager(maxsize=concurrency) if source is None else None
        self._executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="rman-read")
        self._concurrency = concurrency
        self._running = 0
        self._lock = RLock()
        self._closed = False
        self._stats = ReaderStats()
        self._budget = cache_bytes
        self._gap_bytes = read_gap_bytes
        self._cache: OrderedDict[ChunkKey, bytes] = OrderedDict()
        self._flights: dict[ChunkKey, _Flight] = {}
        self._active: dict[str, _Read] = {}
        self._foreground: OrderedDict[str, _Job] = OrderedDict()
        self._background: OrderedDict[str, _Job] = OrderedDict()

    @property
    def stats(self) -> ReaderStats:
        """获取读量快照.

        Returns:
            不受后续请求影响的计数副本。
        """
        with self._lock:
            return replace(self._stats)

    @property
    def closed(self) -> bool:
        """判断所有文件源是否已失效.

        Returns:
            读取器已关闭时为真。
        """
        return self._closed

    def open(self, file: File) -> FileSource:
        """打开本清单中的只读文件，不请求正文.

        Args:
            file: 与当前索引绑定的文件。

        Returns:
            拥有独立游标的文件源。

        Raises:
            ManifestError: 读取器已关闭或文件来自其他清单。
        """
        return FileSource(self, file)

    def _plan_batches(
        self, index: _native.Index, requests: Sequence[tuple[int, int, int]], budget: tuple[int, int, int]
    ) -> list[_native._Batch]:
        """沿用当前读取器的物理分段限制，不查询缓存或创建在途任务."""
        return index.plan_batches(requests, budget, self._gap_bytes, _MAX_DECODED_BATCH)

    def close(self) -> None:
        """使所有窗口失效，唤醒等待者，丢弃未开始的请求和已缓存正文."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cache.clear()
            self._stats.cache_bytes = 0
            self._foreground.clear()
            self._background.clear()
            for read in tuple(self._active.values()):
                self._settle(read, ManifestError("closed", "read"))
        # 自定义源或阻塞中的套接字无法强制中断，晚到的结果不会写入缓存。
        self._executor.shutdown(wait=False, cancel_futures=True)
        if self._pool is not None:
            self._pool.clear()

    def _invalidate_closed(self) -> None:
        """仅解除已关闭窗口及其子窗口的等待，其他读取可以继续使用同片."""
        with self._lock:
            for read in tuple(self._active.values()):
                if read.source.closed:
                    self._settle(read, ManifestError("closed", "read"))

    @contextmanager
    def _operation(self, source: FileSource, ranges: _Ranges, *, prefetch: bool = False) -> Iterator[_Read]:
        """先检查全部请求，再一次规划，退出时只撤销当前等待者."""
        op = operation_id()
        context = {"operation_id": op, "manifest_id": self._manifest_id, "file_index": source._file.index}
        logical: tuple[tuple[int, int], ...] = ()
        try:
            logical = source._translate(ranges)
            plan = source._file.plan(logical)
            read = _Read(op, source, logical, plan, prefetch)
            # 包装为 asyncio.Future 的调用者可能在工作线程交付结果时取消。
            # 保持底层 Future 由读取器管理，取消只在退出时从共享任务解绑。
            read.ready.set_running_or_notify_cancel()
            emit(
                "reader",
                logging.DEBUG,
                "read_planned",
                stage="plan",
                logical_ranges=logical,
                prefetch=prefetch,
                **context,
            )
            try:
                self._schedule(read)
                yield read
            finally:
                with self._lock:
                    if op in self._active:
                        self._settle(read)
        except ManifestError as error:
            if not source.closed:
                fields = error.context | context | {"logical_ranges": logical}
                emit("reader", logging.ERROR, "read_failed", stage=error.stage, code=error.code, **fields)
            raise error.with_context(logical_ranges=logical, **context) from None

    def _schedule(self, read: _Read) -> None:
        """命中缓存、加入已有请求或合并本次新需求。锁内只修改调度状态."""
        chunks = {ChunkKey(read.plan.hash_type, p.chunk.id, p.chunk.size): p.chunk for p in read.plan.parts}
        ordered = sorted(chunks.items(), key=lambda item: (item[1].bundle_id, item[1].offset))
        joined: set[str] = set()
        hits = 0
        with self._lock:
            read.source._check()
            self._active[read.id] = read
            queue = self._background if read.prefetch else self._foreground
            missing: list[_Flight] = []
            for key, chunk in ordered:
                if key in self._cache:
                    self._cache.move_to_end(key)
                    hits += 1
                    read._accept(chunk.id, self._cache[key])
                    continue

                read.missing.add(key)
                if flight := self._flights.get(key):
                    flight.waiters[read.id] = read
                    self._stats.shared_hits += 1
                    joined.add(flight.request_id)
                    if not read.prefetch and flight.request_id in self._background:
                        self._foreground[flight.request_id] = self._background.pop(flight.request_id)
                    continue

                flight = _Flight(key, chunk, "", {read.id: read})
                self._flights[key] = flight
                missing.append(flight)

            if self._store is None:
                for job in self._groups(missing):
                    queue[job.flights[0].request_id] = job
            else:
                # 先登记在途身份，再分批查存储，避免大预取独占一个线程串行查完整个文件。
                for start in range(0, len(missing), _STORE_BATCH):
                    batch = missing[start : start + _STORE_BATCH]
                    request_id = operation_id()
                    for flight in batch:
                        flight.request_id = request_id
                    queue[request_id] = _Job(batch, ())

            self._stats.cache_hits += hits
            if read.missing:
                self._dispatch()
            else:
                self._settle(read)

        if hits:
            self._event(read.id, "cache_hit", "cache", chunks=hits)
        for request_id in joined:
            self._event(read.id, "request_joined", "fetch", request_id=request_id)

    def _groups(self, flights: list[_Flight]) -> Iterator[_Job]:
        """输入已按物理位置排序，单片不需要跨绑定规划."""
        if not flights:
            return
        ends = [1]
        if len(flights) > 1:
            ends = _native.transfer_ends([f.chunk for f in flights], self._gap_bytes, _MAX_DECODED_BATCH)
        start = 0
        for boundaries in self._requests(flights, ends):
            end = boundaries[-1]
            group = flights if start == 0 and end == len(flights) else flights[start:end]
            # 重试时保留原编号，拆出的额外请求单独编号，避免同一次尝试对应多个物理范围。
            if start or not group[0].request_id:
                request_id = operation_id()
                for flight in group:
                    flight.request_id = request_id
            yield _Job(group, tuple(i - start for i in boundaries))
            start = end

    def _requests(self, flights: list[_Flight], ends: list[int]) -> Iterator[list[int]]:
        """按来源能力组装原生规划的连续段。大段单独发送，沿用分批解压上限."""
        if self._max_ranges == 1 or len(ends) == 1:
            for end in ends:
                yield [end]
            return
        group: list[int] = []
        start = compressed = expanded = gaps = 0
        for end in ends:
            first, last = flights[start].chunk, flights[end - 1].chunk
            size = last.offset + last.compressed_size - first.offset
            decoded = 0
            gap = size
            for i in range(start, end):
                chunk = flights[i].chunk
                decoded += chunk.size
                gap -= chunk.compressed_size
            if group and (
                first.bundle_id != flights[start - 1].chunk.bundle_id
                or len(group) >= self._max_ranges
                or compressed + size > _MAX_REQUEST_BYTES
                or expanded + decoded > _MAX_DECODED_BATCH
                or gaps + gap > self._gap_bytes
            ):
                yield group
                group = []
                compressed = expanded = gaps = 0
            group.append(end)
            compressed += size
            expanded += decoded
            gaps += gap
            start = end
        if group:
            yield group

    def _dispatch(self) -> None:
        """有空闲线程时优先启动交互请求，避免预取挤占执行器的排队位置."""
        while self._running < self._concurrency and (self._foreground or self._background):
            _, job = (self._foreground or self._background).popitem(last=False)
            self._running += 1
            self._executor.submit(self._run, job)

    def _settle(self, read: _Read, error: BaseException | None = None) -> None:
        """持锁结束一次操作，取消最后一个等待者离开后尚未开始的请求."""
        del self._active[read.id]
        abandoned: set[str] = set()
        for key in read.missing:
            flight = self._flights[key]
            del flight.waiters[read.id]
            if not flight.waiters:
                del self._flights[key]
                abandoned.add(flight.request_id)
        read.missing.clear()
        for request_id in abandoned:
            for queue in (self._foreground, self._background):
                if request_id in queue and not any(f.waiters for f in queue[request_id].flights):
                    del queue[request_id]
        read.ready.set_result(error)

    def _lookup(self, flights: list[_Flight]) -> None:
        """未命中与损坏都按缺片处理。校验和调用方的磁盘操作始终在调度锁外."""
        assert self._store is not None
        for flight in flights:
            with self._lock:
                if not flight.waiters:
                    continue
            try:
                data = self._store.get(flight.key)
                if data is None:
                    continue
                if type(data) is not bytes:
                    raise TypeError
                _native.verify_chunk(flight.chunk, flight.key.hash_type, data)
            except Exception:
                with self._lock:
                    self._stats.store_errors += 1
                continue
            self._deliver(flight, data, stored=True)

        with self._lock:
            # 存储命中、取消和窗口关闭都可能改变实际需要的物理区间。
            for job in self._groups([f for f in flights if f.waiters]):
                foreground = any(not r.prefetch for f in job.flights for r in f.waiters.values())
                queue = self._foreground if foreground else self._background
                queue[job.flights[0].request_id] = job

    def _save(self, flight: _Flight, data: bytes) -> None:
        """只提交仍有人等待的校验结果，写失败不阻止交付."""
        if self._store is None:
            return
        with self._lock:
            if not flight.waiters:
                return
        try:
            self._store.put(flight.key, data)
        except Exception:
            with self._lock:
                self._stats.store_errors += 1

    def _deliver(self, flight: _Flight, result: bytes | BaseException, *, stored: bool = False) -> None:
        """只向仍在等待的操作交付已验证正文，绝不缓存失败或失效请求."""
        with self._lock:
            if self._flights.get(flight.key) is not flight:
                return
            del self._flights[flight.key]
            if isinstance(result, bytes):
                if stored:
                    self._stats.store_hits += 1
                else:
                    self._stats.useful_bytes += flight.chunk.compressed_size
                    self._stats.decoded_bytes += len(result)
                if 0 < len(result) <= self._budget:
                    self._cache[flight.key] = result
                    self._stats.cache_bytes += len(result)
                    while self._stats.cache_bytes > self._budget:
                        _, removed = self._cache.popitem(last=False)
                        self._stats.cache_bytes -= len(removed)

            for read in flight.waiters.values():
                read.missing.remove(flight.key)
                if isinstance(result, BaseException):
                    self._settle(read, result)
                else:
                    read._accept(flight.chunk.id, result)
                    if not read.missing:
                        self._settle(read)
            flight.waiters.clear()

    def _run(self, job: _Job) -> None:
        """取消或部分成功可能留下更大间隙。拆分后沿用原请求的剩余重试次数."""
        try:
            if not job.ends:
                self._lookup(job.flights)
                return
            pending = deque([(job, 0)])
            while pending:
                current, attempt = pending.popleft()
                live = current.flights
                with self._lock:
                    if not all(f.waiters for f in live):
                        remaining = [f for f in live if f.waiters]
                        pending.extend((group, attempt) for group in self._groups(remaining))
                        continue
                first = live[0].chunk
                regions = current.regions()
                mirror = (first.bundle_id + attempt) % len(self._urls) if self._pool is not None else None
                context: dict[str, object] = {
                    "request_id": live[0].request_id,
                    "attempt": attempt + 1,
                    "mirror": mirror,
                    "bundle_id": first.bundle_id,
                }
                if len(regions) == 1:
                    context.update(compressed_offset=first.offset, compressed_length=regions[0][1] - first.offset)
                else:
                    context["compressed_ranges"] = regions
                self._request_event(live, "request_started", "fetch", **context)
                with self._lock:
                    # 诊断监听或等待网络期间可能已有操作被取消。
                    if not all(flight.waiters for flight in live):
                        pending.append((current, attempt))
                        continue
                    self._stats.requests += 1
                    self._stats.retries += int(attempt > 0)
                failures = self._attempt(current, regions, mirror, context)
                retry: ManifestError | None = None
                for flight, error in failures:
                    final = attempt == self._max_retries or not error.retryable
                    if error.code in {"range_ignored", "range_mismatch"} and attempt + 1 >= len(self._urls):
                        final = True
                    if final:
                        self._deliver(
                            flight,
                            error.with_context(chunk_id=flight.chunk.id, hash_type=flight.key.hash_type, **context),
                        )
                    else:
                        retry = error
                if retry is None:
                    continue
                pending.append((current, attempt + 1))
                self._request_event(
                    live,
                    "retry",
                    retry.stage,
                    level=logging.WARNING,
                    code=retry.code,
                    expected=retry.expected,
                    actual=retry.actual,
                    **context,
                )
        except BaseException as error:
            # 异常越过工作线程边界会让所有等待者悬挂，内部错误单列且不携带敏感文本。
            # PyO3 的 PanicException 继承 BaseException，其余退出信号原样交还调用者。
            cause: BaseException = error
            if type(error).__module__ == "pyo3_runtime" and type(error).__name__ == "PanicException":
                cause = ManifestError("native_panic", "read")
            elif isinstance(error, Exception):
                cause = ManifestError("internal_error", "read", reason=type(error).__name__)
            for flight in job.flights:
                self._deliver(flight, cause)
        finally:
            with self._lock:
                self._running -= 1
                self._dispatch()

    def _attempt(
        self, job: _Job, regions: Regions, mirror: int | None, context: dict[str, object]
    ) -> list[tuple[_Flight, ManifestError]]:
        """先核实完整响应的各段位置，再分别展开。返回失败项时释放所有传输缓冲."""
        try:
            payloads = self._fetch(job.flights, regions, mirror, context)
        except ManifestError as error:
            # 只保留脱敏字段。原 traceback 会反向持有工作线程中的传输缓冲区。
            detail = error.with_context()
            return [(flight, detail) for flight in job.flights]

        if len(regions) == 1:
            return self._restore(job.flights, payloads[0], context)
        failures = []
        start = 0
        for end, data, (offset, stop) in zip(job.ends, payloads, regions, strict=True):
            segment = context | {"compressed_offset": offset, "compressed_length": stop - offset}
            for flight, error in self._restore(job.flights[start:end], data, segment):
                failures.append((flight, error.with_context(**segment)))
            start = end
        return failures

    def _fetch(
        self,
        flights: list[_Flight],
        regions: Regions,
        mirror: int | None,
        context: dict[str, object],
    ) -> list[bytes]:
        """按位置取回各段压缩字节，传输统计包含 multipart 封装及失败前收到的正文."""
        first = flights[0].chunk
        start = perf_counter()
        try:
            if self._multi is not None and len(regions) > 1:
                payloads = read_ranges(self._multi, first.bundle_id, regions)
                received = sum(map(len, payloads))
            elif self._source is not None:
                payloads = [read_source(self._source, first.bundle_id, first.offset, regions[0][1] - first.offset)]
                received = len(payloads[0])
            else:
                assert self._pool is not None and mirror is not None
                payloads, received = fetch_remote(self._pool, self._urls[mirror], first.bundle_id, regions, self._timeout)
        except ManifestError as error:
            with self._lock:
                self._stats.transferred_bytes += error.context.get("transferred_bytes", 0)
            raise
        elapsed = perf_counter() - start
        with self._lock:
            self._stats.transferred_bytes += received
        self._request_event(
            flights,
            "response_received",
            "fetch",
            status=206 if mirror is not None else None,
            transferred_bytes=received,
            elapsed_seconds=elapsed,
            bytes_per_second=received / elapsed if elapsed else 0,
            **context,
        )
        return payloads

    def _restore(
        self,
        flights: list[_Flight],
        data: bytes,
        context: dict[str, object],
    ) -> list[tuple[_Flight, ManifestError]]:
        """按物理偏移拆回完整分片，由原生层解压和校验，独立返回各片失败."""
        base = flights[0].chunk.offset
        with self._lock:
            flights = [flight for flight in flights if flight.waiters]
        start = perf_counter()
        failures: list[tuple[_Flight, ManifestError]] = []
        decoded = 0
        for batch in _restore_batches(flights):
            results = _native.restore_many(data, base, [(f.chunk, f.key.hash_type) for f in batch])
            for flight, result in zip(batch, results, strict=True):
                if isinstance(result, ManifestError):
                    failures.append((flight, result))
                else:
                    decoded += len(result)
                if flight is flights[-1]:
                    self._request_event(
                        flights,
                        "restore_finished",
                        "verify",
                        elapsed_seconds=perf_counter() - start,
                        decoded_bytes=decoded,
                        failed_chunks=len(failures),
                        **context,
                    )
                if isinstance(result, bytes):
                    self._save(flight, result)
                    self._deliver(flight, result)
            del results
        return failures

    def _request_event(
        self,
        flights: list[_Flight],
        event: str,
        stage: str,
        *,
        level: int = logging.DEBUG,
        **fields: object,
    ) -> None:
        """请求由仍在等待的操作关联，原发起者取消后不再向它发送事件."""
        if not _LOGGER.isEnabledFor(level):
            return
        with self._lock:
            op = next((next(iter(f.waiters)) for f in flights if f.waiters), None)
        if op is not None:
            self._event(op, event, stage, level=level, **fields)

    def _event(self, op: str, event: str, stage: str, *, level: int = logging.DEBUG, **fields: object) -> None:
        """在锁外发送不包含文件正文和完整 URL 的诊断字段."""
        if not self._closed:
            emit(
                "reader",
                level,
                event,
                operation_id=op,
                stage=stage,
                manifest_id=self._manifest_id,
                **fields,
            )

    def _finish(self, read: _Read) -> list[bytes]:
        """等候完成，按请求编号和逻辑偏移归并，任何缺口都作为失败上报."""
        error = read.ready.result()
        read.source._check()
        if isinstance(error, ManifestError):
            # Future 保留的对象不能带有指回本帧的 traceback，否则会延迟释放整份原生索引。
            raise error.with_context() from None
        if error is not None:
            raise error
        if read.prefetch:
            return []

        slices: list[list[bytes]] = [[] for _ in read.ranges]
        delivered = [0] * len(read.ranges)
        for part, piece in zip(read.plan.parts, read.pieces, strict=True):
            if delivered[part.request] != part.output or len(piece) != part.length:
                raise ManifestError("short_read", "read", expected=part.length, actual=len(piece))
            slices[part.request].append(piece)
            delivered[part.request] += len(piece)
        for (_, length), total in zip(read.ranges, delivered, strict=True):
            if length != total:
                raise ManifestError("short_read", "read", expected=length, actual=total)
        result = [b"".join(parts) for parts in slices]
        with self._lock:
            read.source._check()
            self._stats.logical_bytes += sum(delivered)
        return result


def _restore_batches(flights: list[_Flight]) -> Iterator[list[_Flight]]:
    """合并请求可能高度压缩。按展开量限制在途结果，超预算的单片独自还原."""
    start = 0
    total = 0
    for i, flight in enumerate(flights):
        if total and (i - start >= _MAX_DECODED_CHUNKS or total + flight.chunk.size > _MAX_DECODED_BATCH):
            yield flights[start:i]
            start = i
            total = 0
        total += flight.chunk.size
    if start < len(flights):
        yield flights[start:]
