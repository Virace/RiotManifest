"""批量任务的失败明细、进度回调和有界诊断交付."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass

from riotmanifest.diagnostics import emit
from riotmanifest.downloader.staging import run_blocking
from riotmanifest.errors import ManifestError

_COMPONENT = "downloader"
_LOGGER = logging.getLogger(f"riotmanifest.{_COMPONENT}")
_MAX_DETAIL_EVENTS = 128


@dataclass(frozen=True, slots=True)
class BundleJobFailure:
    """作业或文件提交失败。提交失败时没有对应的 Bundle 和作业编号."""

    bundle_id: int | None
    error: ManifestError
    paths: tuple[str, ...]
    manifest_id: int
    job_index: int | None


class DownloadBatchError(ManifestError):
    """至少一个文件下载或提交失败，详见 failures."""

    def __init__(self, failures: list[BundleJobFailure]) -> None:
        """保留每个失败，而不把底层异常文本拼进日志.

        Args:
            failures: 带清单身份、相对文件名和结构化错误的失败明细。
        """
        self.failures = failures
        super().__init__(
            "download_failed",
            "download",
            retryable=all(failure.error.retryable for failure in failures),
            failure_count=len(failures),
            manifest_id=failures[0].manifest_id if failures else None,
            operation_id=failures[0].error.context.get("operation_id") if failures else None,
        )


@dataclass(frozen=True, slots=True)
class DownloadProgress:
    """批量进度快照.

    total_bytes 和 finished_bytes 表示计划和已确认的压缩字节。
    transferred_bytes 统计实际读取的响应正文，含重试及 multipart 开销。
    expanded_bytes 仅统计成功写入的展开字节，reused_bytes 单列本地复用。
    dropped_events 只统计未能交付的 DEBUG 事件，不影响进度与失败明细。
    job_seconds 仅在单个作业的完成或失败事件中提供，含重试及原生写入。
    """

    phase: str
    total_jobs: int
    finished_jobs: int
    succeeded_jobs: int
    failed_jobs: int
    total_bytes: int
    finished_bytes: int
    progress: float
    elapsed_seconds: float
    average_speed_bytes_per_sec: float
    bundle_id: int | None = None
    manifest_id: int | None = None
    operation_id: str = ""
    transferred_bytes: int = 0
    expanded_bytes: int = 0
    reused_bytes: int = 0
    requests: int = 0
    retries: int = 0
    dropped_events: int = 0
    job_seconds: float | None = None


ProgressCallback = Callable[[DownloadProgress], Awaitable[None] | None]


async def emit_progress(callback: ProgressCallback | None, progress: DownloadProgress) -> None:
    """向同步或异步监听者发送进度，隔离监听者自身的失败.

    Args:
        callback: 进度接收函数，传入 None 时不调用。
        progress: 已经统计完成的进度快照。
    """
    if callback is None:
        return
    try:
        result = callback(progress)
    except (Exception, asyncio.CancelledError) as exc:
        # 只暴露异常类别，应用回调可能在异常文本中携带路径或凭据。
        reason = type(exc).__name__
    else:
        if not inspect.isawaitable(result):
            return
        # 区分监听者自行取消与整个下载操作被取消，后者仍需中止工作线程。
        (outcome,) = await asyncio.gather(result, return_exceptions=True)
        if not isinstance(outcome, BaseException):
            return
        reason = type(outcome).__name__
    await run_blocking(
        emit,
        _COMPONENT,
        logging.WARNING,
        "progress_listener_failed",
        operation_id=progress.operation_id,
        stage=progress.phase,
        reason=reason,
    )


class Diagnostics:
    """每次下载独立的有界 DEBUG 队列，批量交付以隔离较慢的日志处理器."""

    def __init__(self, operation_id: str) -> None:
        """仅在启用 DEBUG 时启动消费任务.

        Args:
            operation_id: 串联计划、传输和写入的操作标识。
        """
        self.operation_id = operation_id
        self.dropped = 0
        # 单独留一个关闭标记的位置，避免满队列上的 put 被取消后消费者收不到终止信号。
        self._queue: asyncio.Queue[tuple[str, dict[str, object]] | None] = asyncio.Queue(
            _MAX_DETAIL_EVENTS + 1
        )
        self._task = asyncio.create_task(self._deliver()) if _LOGGER.isEnabledFor(logging.DEBUG) else None

    @property
    def enabled(self) -> bool:
        """给热路径提供构造详细字段前的快速判断."""
        return self._task is not None

    def debug(self, event: str, **fields: object) -> None:
        """尝试排入一个事件，队列满时记录未交付数量.

        Args:
            event: 诊断事件名。
            **fields: 已脱敏的操作字段。
        """
        if self.enabled:
            if self._queue.qsize() >= self._queue.maxsize - 1:
                self.dropped += 1
            else:
                self._queue.put_nowait((event, fields))

    def _write(self, events: list[tuple[str, dict[str, object]]]) -> None:
        """在工作线程里交付一批日志，避免慢处理器阻塞网络协程."""
        for event, fields in events:
            emit(_COMPONENT, logging.DEBUG, event, operation_id=self.operation_id, **fields)

    async def _deliver(self) -> None:
        """按到达顺序消费队列，关闭标志之前的事件必须处理完."""
        while True:
            entry = await self._queue.get()
            batch = []
            while entry is not None:
                batch.append(entry)
                if self._queue.empty():
                    break
                entry = self._queue.get_nowait()
            if batch:
                await run_blocking(self._write, batch)
            if entry is None:
                break

    async def close(self) -> None:
        """等待已有日志投递完毕，结束后不再回调应用."""
        task, self._task = self._task, None
        if task is None:
            return
        self._queue.put_nowait(None)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # 调用方可能在正常收尾期间取消，工作线程和队列都终止后再传播取消。
            while not task.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(task)
            raise
        finally:
            if self.dropped:
                emit(
                    _COMPONENT,
                    logging.WARNING,
                    "diagnostics_dropped",
                    operation_id=self.operation_id,
                    stage="download",
                    dropped_events=self.dropped,
                )
