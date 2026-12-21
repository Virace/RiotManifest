"""共享原生计划的批量下载和增量更新调度."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

import aiohttp

from riotmanifest import _native
from riotmanifest.diagnostics import emit
from riotmanifest.diagnostics import operation_id as new_operation_id
from riotmanifest.downloader import transport
from riotmanifest.downloader.progress import (
    BundleJobFailure,
    Diagnostics,
    DownloadBatchError,
    DownloadProgress,
    ProgressCallback,
    emit_progress,
)
from riotmanifest.downloader.staging import Staging, run_blocking, run_native
from riotmanifest.downloader.transport import BundleJob, Transfer
from riotmanifest.errors import ManifestError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from os import PathLike

    from riotmanifest.manifest import File, Manifest


@dataclass(slots=True)
class JobGroup:
    """一次提交给原生执行层的清单和计划，对应一组输出文件."""

    manifest: Manifest
    plan: _native.BatchPlan
    transferred_bytes: int = 0
    expanded_bytes: int = 0
    requests: int = 0
    retries: int = 0
    staging: Staging | None = None


class _Budget:
    """限制同时在途的计划字节；超过预算的单个作业只能独占."""

    def __init__(self, limit: int) -> None:
        """用压缩字节上限初始化批次内存预算."""
        self._limit = limit
        self._available = limit
        self._condition = asyncio.Condition()

    @asynccontextmanager
    async def reserve(self, size: int) -> AsyncIterator[None]:
        """取得作业预算，在原生处理完毕、失败或取消时归还.

        Args:
            size: 单个作业的计划传输字节数。

        Yields:
            当前作业获准执行。
        """
        amount = min(size, self._limit)
        async with self._condition:
            await self._condition.wait_for(lambda: self._available >= amount)
            self._available -= amount
        try:
            yield
        finally:
            async with self._condition:
                self._available += amount
                self._condition.notify_all()


class _Batch:
    """一次操作独立的批量统计与事件接收器，所有计数只在事件循环上更新."""

    def __init__(
        self,
        groups: Sequence[JobGroup],
        operation_id: str,
        callback: ProgressCallback | None,
    ) -> None:
        """保存每组的失败归属，合计压缩和本地复用字节."""
        self.groups = groups
        self.operation_id = operation_id
        self.callback = callback
        self.failures: list[list[BundleJobFailure]] = [[] for _ in groups]
        self.total_jobs = sum(group.plan.job_count for group in groups)
        self.total_bytes = sum(group.plan.total_bytes for group in groups)
        self.reused_bytes = sum(group.plan.reused_bytes for group in groups)
        self.succeeded = self.failed = self.finished_bytes = 0
        self.transferred = self.expanded = self.requests = self.retries = 0
        self.started = time.perf_counter()
        self.details = Diagnostics(operation_id)

    async def seal(self) -> None:
        """发出最后一次作业进度前封存所有清单，提交时检查回调期间的文件改动."""
        if self.callback is not None:
            for group in self.groups:
                if group.staging is not None:
                    await run_blocking(group.staging.seal)

    async def progress(
        self,
        phase: str,
        transfer: Transfer | None = None,
        job_seconds: float | None = None,
    ) -> None:
        """生成不可变进度快照，不在工作线程或统计更新期间回调应用.

        Args:
            phase: 进度阶段。
            transfer: 当前作业关联信息。
            job_seconds: 本次作业从传输到写入收尾经过的秒数。
        """
        if self.callback is None:
            return
        elapsed = max(time.perf_counter() - self.started, 1e-9)
        finished = self.succeeded + self.failed
        await emit_progress(
            self.callback,
            DownloadProgress(
                phase=phase,
                total_jobs=self.total_jobs,
                finished_jobs=finished,
                succeeded_jobs=self.succeeded,
                failed_jobs=self.failed,
                total_bytes=self.total_bytes,
                finished_bytes=self.finished_bytes,
                progress=finished / self.total_jobs if self.total_jobs else 1.0,
                elapsed_seconds=elapsed,
                average_speed_bytes_per_sec=self.finished_bytes / elapsed,
                bundle_id=transfer.job.bundle_id if transfer else None,
                manifest_id=transfer.manifest_id if transfer else None,
                operation_id=self.operation_id,
                transferred_bytes=self.transferred,
                expanded_bytes=self.expanded,
                reused_bytes=self.reused_bytes,
                requests=self.requests,
                retries=self.retries,
                dropped_events=self.details.dropped,
                job_seconds=job_seconds,
            ),
        )

    async def perform(self, session: aiohttp.ClientSession | None, group_id: int, job: BundleJob) -> None:
        """执行一次作业并将结果计入对应清单，失败只影响该作业的写入目标.

        Args:
            session: 当前连接策略对应的会话，本地数据源无会话。
            group_id: 清单在本批次中的下标。
            job: 调度选中的原生作业。
        """
        group = self.groups[group_id]
        manifest = group.manifest
        transfer = Transfer(self.details, manifest.manifest_id, group_id, job, manifest.timeout)
        started = time.perf_counter()
        try:
            written = await _process(session, group, transfer)
        except ManifestError as exc:
            elapsed = max(time.perf_counter() - started, 1e-9)
            paths = tuple(manifest.file_at(index).name for index in group.plan.job_files(job.index))
            # 失败列表可能很长。保留结构化上下文，释放 traceback 引用的大块网络载荷。
            self.failures[group_id].append(
                BundleJobFailure(job.bundle_id, exc.with_context(), paths, manifest.manifest_id, job.index),
            )
            self.failed += 1
            phase = "bundle_failed"
        else:
            elapsed = max(time.perf_counter() - started, 1e-9)
            transfer.debug(
                "bundle_completed",
                stage="download",
                bytes=job.total_bytes,
                elapsed_seconds=elapsed,
                speed_bytes_per_sec=job.total_bytes / elapsed,
                retries=transfer.retries,
                transferred_bytes=transfer.transferred_bytes,
                expanded_bytes=written,
                requests=transfer.requests,
            )
            self.succeeded += 1
            self.finished_bytes += job.total_bytes
            self.expanded += written
            group.expanded_bytes += written
            phase = "bundle_completed"
        group.transferred_bytes += transfer.transferred_bytes
        group.requests += transfer.requests
        group.retries += transfer.retries
        self.transferred += transfer.transferred_bytes
        self.requests += transfer.requests
        self.retries += transfer.retries
        if self.succeeded + self.failed == self.total_jobs:
            await self.seal()
        await self.progress(phase, transfer, elapsed)

    async def finish(self) -> None:
        """输出一次批次终态，详细失败始终通过返回值交付."""
        first = next((group[0] for group in self.failures if group), None)
        if first is not None:
            emit(
                "downloader",
                logging.ERROR,
                "batch_failed",
                operation_id=self.operation_id,
                stage=first.error.stage,
                error_code=first.error.code,
                manifest_id=first.manifest_id,
                bundle_id=first.bundle_id,
                job_index=first.job_index,
                request_id=first.error.request_id,
                chunk_id=first.error.chunk_id,
                file_index=first.error.file_index,
                hash_type=first.error.context.get("hash_type"),
                expected=first.error.expected,
                actual=first.error.actual,
                failure_count=sum(map(len, self.failures)),
            )
        emit(
            "downloader",
            logging.INFO,
            "batch_finished",
            operation_id=self.operation_id,
            stage="download",
            succeeded_jobs=self.succeeded,
            failed_jobs=self.failed,
            finished_bytes=self.finished_bytes,
            transferred_bytes=self.transferred,
            expanded_bytes=self.expanded,
            reused_bytes=self.reused_bytes,
            requests=self.requests,
            retries=self.retries,
            dropped_events=self.details.dropped,
            elapsed_seconds=time.perf_counter() - self.started,
        )
        await self.progress("failed" if first is not None else "completed")


async def _process(session: aiohttp.ClientSession | None, group: JobGroup, transfer: Transfer) -> int:
    """按次切换镜像。每次向原生层一次提交整个作业，在返回前完成校验和扇出写入."""
    manifest = group.manifest
    job = transfer.job
    for attempt in range(manifest.max_retries + 1):
        transfer.retries = attempt
        try:
            manifest._require_open()
            start = time.perf_counter()
            if session is None:
                payloads = await transport.fetch_source(manifest.range_source, job, transfer)
            else:
                payloads = await transport.fetch_job(session, manifest.bundle_urls, job, attempt, transfer)
            transfer.debug("fetched", elapsed_seconds=time.perf_counter() - start)
            manifest._require_open()
            start = time.perf_counter()
            try:
                written = await run_blocking(group.plan.process, job.index, payloads)
            finally:
                del payloads
            transfer.debug("processed", stage="write", elapsed_seconds=time.perf_counter() - start)
            return written
        except ManifestError as exc:
            if not exc.retryable or attempt >= manifest.max_retries:
                if exc.file_index is not None and exc.stage in {"verify", "decompress"}:
                    exc = exc.with_context(hash_type=manifest.file_at(exc.file_index).hash_type)
                raise exc.with_context(
                    operation_id=transfer.diagnostics.operation_id,
                    manifest_id=transfer.manifest_id,
                    bundle_id=job.bundle_id,
                    job_index=job.index,
                    attempt=attempt + 1,
                    request_id=transfer.request_id,
                    compressed_ranges=job.ranges,
                ) from None
            await run_blocking(
                emit,
                "downloader",
                logging.WARNING,
                "retry",
                operation_id=transfer.diagnostics.operation_id,
                stage=exc.stage,
                manifest_id=transfer.manifest_id,
                bundle_id=job.bundle_id,
                job_index=job.index,
                attempt=attempt + 1,
                request_id=transfer.request_id,
                error_code=exc.code,
            )
            await asyncio.sleep(attempt + 1)
    raise ValueError("max_retries 不能小于 0")


async def _sessions(
    groups: Sequence[JobGroup],
    count: int,
    stack: AsyncExitStack,
) -> list[aiohttp.ClientSession | None]:
    """同一 DNS 策略复用连接，隔离不同清单显式提供的 resolver."""
    cached: dict[int, aiohttp.ClientSession] = {}
    result = []
    for group in groups:
        if group.manifest.range_source is not None or not group.plan.job_count:
            result.append(None)
            continue
        resolver = group.manifest.resolver
        key = id(resolver)
        if key not in cached:
            connector = aiohttp.TCPConnector(limit=count, resolver=resolver, use_dns_cache=resolver is None)
            cached[key] = await stack.enter_async_context(
                aiohttp.ClientSession(connector=connector, auto_decompress=False),
            )
        result.append(cached[key])
    return result


async def _run_workers(batch: _Batch, count: int, interval: float | None) -> None:
    """跨组优先取大作业；退出前确保定时器、网络与原生线程都已停止."""
    items = [
        (group_id, BundleJob(index, *group.plan.job(index)))
        for group_id, group in enumerate(batch.groups)
        for index in range(group.plan.job_count)
    ]
    items.sort(key=lambda item: (-item[1].total_bytes, item[1].bundle_id))
    pending = iter(items)
    budget = _Budget(min(group.manifest.download_buffer_bytes for group in batch.groups))
    stop = asyncio.Event()

    async def worker() -> None:
        """队列只由事件循环消费，获取下一项到预算检查前不切换协程."""
        for group_id, job in pending:
            async with budget.reserve(job.total_bytes):
                await batch.perform(sessions[group_id], group_id, job)

    async def report() -> None:
        """等待可立即中断的定时器，避免最后一次上报拖慢收尾."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:  # noqa: UP041 - Python 3.10 的 asyncio 超时类型不同
                if batch.succeeded + batch.failed < batch.total_jobs:
                    await batch.progress("tick")

    async with AsyncExitStack() as stack:
        sessions = await _sessions(batch.groups, count, stack)
        reporter = asyncio.create_task(report()) if batch.callback and interval and interval > 0 else None
        workers = [asyncio.create_task(worker()) for _ in range(count)]
        try:
            await asyncio.gather(*workers)
            if reporter is not None:
                stop.set()
                await reporter
        finally:
            # 异常退出时 tick 回调本身可能正在等外部事件，只唤醒定时器无法让它停止。
            tasks = [*workers, reporter] if reporter is not None else workers
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_job_groups(
    groups: Sequence[JobGroup],
    *,
    concurrency: int | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_interval_seconds: float | None = 1.0,
    operation_id: str | None = None,
    finalize: Callable[[list[BundleJobFailure], Event], None] | None = None,
) -> list[list[BundleJobFailure]]:
    """共享并发预算执行一组或多组已准备写入的原生计划.

    Args:
        groups: 各自绑定到对应清单及临时文件的计划。
        concurrency: 跨清单总并发上限，默认取各清单最大值。
        progress_callback: 同步或异步进度回调。
        progress_interval_seconds: 周期进度间隔，非正数或 None 禁用。
        operation_id: 外层更新操作提供的关联标识。
        finalize: 单清单直接下载使用，在交付终态前提交成功文件。

    Returns:
        与 groups 顺序相同的逐组失败明细。

    Raises:
        ValueError: 并发数无效或多组任务使用单组收尾入口。
    """
    if not groups:
        return []
    limit = concurrency if concurrency is not None else max(group.manifest.concurrency for group in groups)
    if type(limit) is not int or limit < 1:
        raise ValueError("concurrency 必须为正整数")
    if finalize is not None and len(groups) != 1:
        raise ValueError("多组作业由更新器分别提交")
    batch = _Batch(groups, operation_id or new_operation_id(), progress_callback)
    workers = min(limit, batch.total_jobs)
    emit(
        "downloader",
        logging.INFO,
        "batch_started",
        stage="download",
        operation_id=batch.operation_id,
        total_jobs=batch.total_jobs,
        total_bytes=batch.total_bytes,
        workers=workers,
    )
    try:
        try:
            if not workers:
                await batch.seal()
            await batch.progress("start")
            if workers:
                await _run_workers(batch, workers, progress_interval_seconds)
            if finalize is not None:
                stop = Event()
                await run_native(partial(finalize, batch.failures[0], stop), stop.set)
        finally:
            await batch.details.close()
    except asyncio.CancelledError:
        await batch.progress("cancelled")
        raise
    await batch.finish()
    return batch.failures


def _plan(manifest: Manifest, files: Iterable[File]) -> _native.BatchPlan:
    """将已去重的文件索引一次传入原生层，不在 Python 展开 Chunk 或写入目标."""
    return _native.BatchPlan(
        manifest._index,
        [file.index for file in files],
        gap_tolerance=manifest.gap_tolerance,
        max_ranges_per_request=manifest.max_ranges_per_request,
        full_bundle_threshold=manifest.full_bundle_threshold,
    )


def plan_download(manifest: Manifest, files: Iterable[str | File]) -> _native.BatchPlan:
    """只计算下载计划，不访问 Bundle 或输出目录.

    Args:
        manifest: 固定清单。
        files: 文件名或属于该清单的文件视图。

    Returns:
        原生计划，提供 job_count、total_bytes、useful_bytes 和 job(index) 等查询。

    Raises:
        ManifestError: 清单已关闭、文件跨清单或分片校验参数无效。
    """
    manifest._require_open()
    selected = (manifest.resolve(file) for file in files)
    return _plan(manifest, {file.index: file for file in selected if not file.link}.values())


def _prepare(manifest: Manifest, files: Sequence[File], staging: Staging, stop: Event) -> JobGroup:
    """先完成校验参数及目标路径检查，再分配临时文件交给原生计划."""
    plan = _plan(manifest, files)
    targets = {}
    seen = set()
    for file in files:
        if stop.is_set():
            raise ManifestError("cancelled", "staging")
        key = Path(file.name)
        if key in seen:
            raise ManifestError("duplicate_target", "staging", file_index=file.index)
        seen.add(key)
        targets[file.index] = staging.stage(file.name, file.size)
    plan.prepare(targets)
    return JobGroup(manifest, plan, staging=staging)


async def download(
    manifest: Manifest,
    files: Iterable[str | File],
    output_dir: str | PathLike[str],
    *,
    concurrency: int | None = None,
    raise_on_error: bool = True,
    progress_callback: ProgressCallback | None = None,
    progress_interval_seconds: float | None = 1.0,
) -> tuple[bool, ...]:
    """无状态批量下载，完整校验后各文件独立提交.

    Args:
        manifest: 文件视图所属的清单。
        files: 文件名或文件视图，可含重复项。
        output_dir: 输出目录，不维护增量状态。
        concurrency: 下载并发上限，默认采用清单配置。
        raise_on_error: 作业或提交失败时是否抛出批量异常。
        progress_callback: 进度接收函数。
        progress_interval_seconds: 额外周期进度间隔，非正数或 None 禁用。

    Returns:
        按输入顺序返回结果，链接按约定跳过并返回 True，不在磁盘创建链接。

    Raises:
        DownloadBatchError: 存在作业或文件提交失败且要求抛出异常。
        ManifestError: 清单、选择的文件、验证参数或输出路径无效。
        ValueError: 并发上限无效。
    """
    manifest._require_open()
    if concurrency is not None and (type(concurrency) is not int or concurrency < 1):
        raise ValueError("concurrency 必须为正整数")
    selected = [manifest.resolve(file) for file in files]
    pending = list({file.index: file for file in selected if not file.link}.values())
    if not pending:
        return (True,) * len(selected)
    operation = new_operation_id()
    with Staging(output_dir) as staging:
        try:
            stop = Event()
            group = await run_native(partial(_prepare, manifest, pending, staging, stop), stop.set)
        except ManifestError as exc:
            raise exc.with_context(operation_id=operation, manifest_id=manifest.manifest_id) from None
        except OSError as exc:
            raise ManifestError(
                "io_error",
                "staging",
                reason=type(exc).__name__,
                errno=exc.errno,
                operation_id=operation,
                manifest_id=manifest.manifest_id,
            ) from None

        def finalize(failures: list[BundleJobFailure], stop: Event) -> None:
            """仅提交所有必要作业均成功的文件，单文件替换失败不掩盖其他结果."""
            failed = {name for failure in failures for name in failure.paths}
            for file in pending:
                if stop.is_set():
                    return
                if file.name in failed:
                    continue
                try:
                    manifest._require_open()
                    staging.commit(file.name)
                except (ManifestError, OSError) as exc:
                    error = (
                        exc
                        if isinstance(exc, ManifestError)
                        else ManifestError(
                            "io_error",
                            "staging",
                            reason=type(exc).__name__,
                            errno=exc.errno,
                        )
                    )
                    error = error.with_context(
                        operation_id=operation, manifest_id=manifest.manifest_id, file_index=file.index
                    )
                    failures.append(BundleJobFailure(None, error, (file.name,), manifest.manifest_id, None))

        (errors,) = await run_job_groups(
            [group],
            concurrency=concurrency,
            progress_callback=progress_callback,
            progress_interval_seconds=progress_interval_seconds,
            operation_id=operation,
            finalize=finalize,
        )
        if errors and raise_on_error:
            raise DownloadBatchError(errors)
    failed = {name for failure in errors for name in failure.paths}
    return tuple(file.name not in failed for file in selected)
