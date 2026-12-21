"""联合同步，多份清单共享并发预算和进度，各自管理提交与失败."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from os import PathLike
from threading import Event
from typing import TYPE_CHECKING

from riotmanifest import _native
from riotmanifest.diagnostics import emit
from riotmanifest.downloader import BundleJobFailure, JobGroup, ProgressCallback, run_job_groups
from riotmanifest.downloader.staging import Staging, run_blocking, run_native
from riotmanifest.errors import ManifestError
from riotmanifest.update.progress import SyncProgress
from riotmanifest.update.result import SyncMode, UpdateResult
from riotmanifest.update.updater import Installation, ManifestInput, ManifestUpdater
from riotmanifest.update.verify import build_batch

if TYPE_CHECKING:
    from riotmanifest.manifest import File, Manifest


@dataclass(slots=True)
class SyncTarget:
    """单个安装目标，允许不同清单使用不同的文件筛选和状态设置."""

    manifest: Manifest
    output_dir: str | PathLike[str]
    files: Iterable[File | str] | None = None
    old_manifest: ManifestInput | None = None
    archive: bool = True


async def sync_many(
    targets: Sequence[SyncTarget],
    *,
    mode: SyncMode = SyncMode.AUTO,
    remove_deleted: bool = True,
    concurrency: int | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_interval_seconds: float | None = 1.0,
) -> list[UpdateResult]:
    """将多份清单同步到独立目录，按输入顺序交付每个目标的结果.

    Args:
        targets: 清单、输出目录、目标文件与受管状态选项。
        mode: 所有目标的同步策略。
        remove_deleted: 是否在成功的安装目录中清理旧受管原件。
        concurrency: 共享工作线程上限，未指定时使用各目标并发设置的最大值。
        progress_callback: 跨目标汇总的同步或异步进度回调。
        progress_interval_seconds: 周期间隔，非正值或 None 关闭额外上报。

    Returns:
        每个目标各自的结果。一个目标的下载失败不会阻止其他目标的正常提交。

    Raises:
        ManifestError: 存在互相冲突的输出目录、计划不可执行或本地验证失败。
        ValueError: 同步模式或并发参数无效。
    """
    pairs = [
        (
            ManifestUpdater(
                target.manifest, target.output_dir, old_manifest=target.old_manifest, archive=target.archive
            ),
            target.files,
        )
        for target in targets
    ]
    return await _sync_updaters(
        pairs,
        mode=mode,
        remove_deleted=remove_deleted,
        concurrency=concurrency,
        progress_callback=progress_callback,
        progress_interval_seconds=progress_interval_seconds,
    )


def _plans(
    pairs: list[tuple[ManifestUpdater, Iterable[File | str] | None]], mode: SyncMode
) -> list[Installation]:
    """检查各清单根目录和改写范围，允许互不重叠的游戏根与启动器子目录."""
    roots = [updater.output_dir.resolve() for updater, _ in pairs]
    if len(set(roots)) != len(roots):
        raise ManifestError("conflicting_root", "plan")
    installs = []
    for (updater, files), root in zip(pairs, roots, strict=True):
        install = updater._plan(files, mode)
        for child in roots:
            if child == root or root not in child.parents:
                continue
            if child.relative_to(root).parts[0].casefold() == ".rman":
                raise ManifestError("conflicting_root", "plan")
            # 父清单不能选中子目录内的文件，也不能据旧记录误删子清单的现有文件。
            for name in install.plan.actions.keys() | install.plan.obsolete.keys():
                path = root / name
                if child == path or child in path.parents or path in child.parents:
                    raise ManifestError("conflicting_path", "plan", manifest_id=updater.manifest.manifest_id)
        installs.append(install)
    return installs


def _operation_error(error: OSError | ManifestError, progress: SyncProgress) -> ManifestError:
    """补充操作标识和目标清单，屏蔽系统异常文本中可能出现的完整路径."""
    if isinstance(error, OSError):
        error = ManifestError("io_error", progress.stage, reason=type(error).__name__, errno=error.errno)
    return error.with_context(
        operation_id=progress.operation_id,
        manifest_id=error.manifest_id if error.manifest_id is not None else progress.manifest_id,
    )


async def _execute(
    installs: list[Installation],
    groups: list[JobGroup],
    progress: SyncProgress,
    mode: SyncMode,
    remove_deleted: bool,
    concurrency: int | None,
    interval: float | None,
) -> list[UpdateResult]:
    """先完成全部文件的本地验证和去重，再按同一批计划传输并分目标提交."""
    operation = progress.operation_id
    counters = [_native.VerifyProgress() for _ in installs]
    tick = None
    if mode is not SyncMode.FORCE_FULL:
        progress.start_verify(installs)
        if progress.callback is not None:
            tick = partial(progress.verify, counters)

    for install, counter in zip(installs, counters, strict=True):
        progress.manifest_id = install.manifest.manifest_id
        batch = await run_native(
            partial(build_batch, install.manifest, install.plan, counter),
            counter.cancel,
            interval=interval,
            tick=tick,
        )
        groups.append(JobGroup(install.manifest, batch))
    if tick is not None:
        await tick()

    await progress.phase("plan_ready", groups)
    if mode is SyncMode.VERIFY_ONLY:
        return [
            install.result(group, operation, verify_only=True)
            for install, group in zip(installs, groups, strict=True)
        ]

    # 上下文始终包住正在执行的 Rust 写入和异步传输，取消或异常时也只清理本批临时文件。
    with ExitStack() as stack:
        progress.stage = "staging"
        pending = []
        for install, group, counter in zip(installs, groups, counters, strict=True):
            progress.manifest_id = install.manifest.manifest_id
            staging = stack.enter_context(Staging(install.root))
            rebuilt: set[str] = set()
            await run_native(partial(install.prepare, group, staging, rebuilt), counter.cancel)
            group.staging = staging
            pending.append((install, group, staging, rebuilt))

        progress.stage = "download"
        failures: list[list[BundleJobFailure]] = [[] for _ in groups]
        if any(group.plan.job_count for group in groups):
            failures = await run_job_groups(
                groups,
                concurrency=concurrency,
                progress_callback=progress.transfer if progress.callback is not None else None,
                progress_interval_seconds=interval,
                operation_id=operation,
            )
        elif progress.callback is not None:
            # 有网络任务时调度器会在最后一次作业回调前统一记录临时文件身份。
            for _, _, staging, _ in pending:
                await run_blocking(staging.seal)
        await progress.phase("finalize", groups)
        progress.stage = "commit"
        results = []
        for (install, group, staging, rebuilt), errors in zip(pending, failures, strict=True):
            progress.manifest_id = install.manifest.manifest_id
            result = install.result(group, operation, failures=errors)
            stop = Event()
            try:
                await run_native(
                    partial(install.finish, staging, rebuilt, result, remove_deleted=remove_deleted, stop=stop),
                    stop.set,
                )
            except (OSError, ManifestError) as exc:
                # 单清单保留磁盘失败抛错；联合任务不能让当前目标阻断其余目标的独立收尾。
                if len(groups) == 1:
                    raise
                error = _operation_error(exc, progress)
                unfinished = rebuilt.difference(result.committed_files, result.failed)
                uncommitted = sum(
                    missing
                    for index, _, _, missing in group.plan.file_stats()
                    if install.manifest.file_at(index).name in unfinished
                )
                result.downloaded_bytes -= uncommitted
                result.missing_bytes += uncommitted
                result.failures.append(
                    BundleJobFailure(None, error, tuple(sorted(unfinished)), install.manifest.manifest_id, None)
                )
                result.failed = sorted(set(result.failed).union(unfinished))
                emit(
                    "update",
                    logging.ERROR,
                    "commit_failed",
                    operation_id=operation,
                    stage=error.stage,
                    manifest_id=error.manifest_id,
                    error_code=error.code,
                )
            results.append(result)
        return results


async def _sync_updaters(
    pairs: list[tuple[ManifestUpdater, Iterable[File | str] | None]],
    *,
    mode: SyncMode,
    remove_deleted: bool,
    concurrency: int | None,
    progress_callback: ProgressCallback | None,
    progress_interval_seconds: float | None,
) -> list[UpdateResult]:
    """单目标和多目标共用的执行入口，统一发送正常、失败和取消的终态."""
    if not pairs:
        return []
    if not isinstance(mode, SyncMode):
        raise ValueError("mode 必须是 SyncMode")
    if concurrency is not None and (type(concurrency) is not int or concurrency <= 0):
        raise ValueError("concurrency 必须为正整数")

    progress = SyncProgress(progress_callback)
    groups: list[JobGroup] = []
    try:
        installs = await run_blocking(_plans, pairs, mode)
        results = await _execute(
            installs,
            groups,
            progress,
            mode,
            remove_deleted,
            concurrency,
            progress_interval_seconds,
        )
    except asyncio.CancelledError:
        await progress.phase("sync_cancelled", groups)
        raise
    except (ManifestError, OSError) as exc:
        error = _operation_error(exc, progress)
        emit(
            "update",
            logging.ERROR,
            "sync_failed",
            operation_id=progress.operation_id,
            stage=error.stage,
            error_code=error.code,
            manifest_id=error.manifest_id,
        )
        await progress.phase("sync_failed", groups)
        raise error from None

    terminal = "sync_failed" if any(result.failures for result in results) else "sync_completed"
    await progress.phase(terminal, groups)
    emit(
        "update",
        logging.INFO,
        "sync_finished",
        operation_id=progress.operation_id,
        stage=terminal,
        transferred_bytes=sum(result.transferred_bytes for result in results),
        downloaded_bytes=sum(result.downloaded_bytes for result in results),
        reused_bytes=sum(result.reused_bytes for result in results),
        missing_bytes=sum(result.missing_bytes for result in results),
    )
    return results
