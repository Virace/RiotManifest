"""联合更新的进度汇总，验证按展开长度、传输按压缩长度计数."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import TYPE_CHECKING

from riotmanifest.diagnostics import operation_id
from riotmanifest.downloader import DownloadProgress, ProgressCallback, emit_progress

if TYPE_CHECKING:
    from riotmanifest import _native
    from riotmanifest.downloader import JobGroup
    from riotmanifest.update.updater import Installation


class SyncProgress:
    """单次联合更新的操作标识与跨目标进度快照."""

    def __init__(self, callback: ProgressCallback | None) -> None:
        """为每次调用创建独立进度，即使没有监听者也会保留关联标识.

        Args:
            callback: 可选的同步或异步监听函数。
        """
        self.callback = callback
        self.operation_id = operation_id()
        self.started = time.perf_counter()
        self.stage = "plan"
        self.manifest_id: int | None = None
        self._total_bytes = 0
        self._total_files = 0
        self._download: DownloadProgress | None = None

    def start_verify(self, installs: list[Installation]) -> None:
        """统计待验证范围，忽略 SKIP 和清理项目.

        Args:
            installs: 顺序与调用方输入相同的各安装计划。
        """
        self.stage = "verify"
        self._total_files = sum(len(item.plan.entries) for item in installs)
        self._total_bytes = sum(entry.file.size for item in installs for entry in item.plan.entries)

    async def verify(self, counters: list[_native.VerifyProgress]) -> None:
        """轮询各原生计划的计数，避免逐分片回调 Python.

        Args:
            counters: 每个目标对应的原生验证进度。
        """
        if self.callback is None or not self._total_files:
            return
        elapsed = max(time.perf_counter() - self.started, 1e-9)
        done = sum(counter.verified_bytes for counter in counters)
        files = sum(counter.verified_files for counter in counters)
        await emit_progress(
            self.callback,
            DownloadProgress(
                phase="verify",
                total_jobs=self._total_files,
                finished_jobs=files,
                succeeded_jobs=files,
                failed_jobs=0,
                total_bytes=self._total_bytes,
                finished_bytes=done,
                progress=done / self._total_bytes if self._total_bytes else files / self._total_files,
                elapsed_seconds=elapsed,
                average_speed_bytes_per_sec=done / elapsed,
                operation_id=self.operation_id,
            ),
        )

    async def transfer(self, snapshot: DownloadProgress) -> None:
        """转发网络层事件，收尾沿用真实的成功、失败和字节计数.

        Args:
            snapshot: 调度器提供的跨清单累计值。
        """
        self._download = snapshot
        await emit_progress(self.callback, snapshot)

    async def phase(self, phase: str, groups: list[JobGroup]) -> None:
        """发出计划就绪、最终提交或终态事件.

        Args:
            phase: 对外阶段名。
            groups: 当前已经完成规划的清单。
        """
        self.stage = phase
        if self.callback is None:
            return
        elapsed = max(time.perf_counter() - self.started, 0.0)
        if self._download is not None:
            snapshot = replace(
                self._download, phase=phase, elapsed_seconds=elapsed, bundle_id=None, manifest_id=None
            )
        else:
            # 仅验证也给出所需流量，但没有实际下载，不可将待处理作业计入成功量。
            total = sum(group.plan.job_count for group in groups)
            snapshot = DownloadProgress(
                phase=phase,
                total_jobs=total,
                finished_jobs=0,
                succeeded_jobs=0,
                failed_jobs=0,
                total_bytes=sum(group.plan.total_bytes for group in groups),
                finished_bytes=0,
                progress=1.0 if not total or phase == "sync_completed" else 0.0,
                elapsed_seconds=elapsed,
                average_speed_bytes_per_sec=0.0,
                reused_bytes=sum(group.plan.reused_bytes for group in groups),
                operation_id=self.operation_id,
            )
        await emit_progress(self.callback, snapshot)
