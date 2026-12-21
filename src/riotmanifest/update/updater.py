"""单个清单的计划、临时文件准备、提交与安装状态管理."""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from riotmanifest.diagnostics import emit
from riotmanifest.downloader import JobGroup
from riotmanifest.downloader.staging import Staging, safe_output
from riotmanifest.errors import ManifestError
from riotmanifest.manifest import Manifest
from riotmanifest.update.planner import FileAction, UpdatePlan, build_update_plan
from riotmanifest.update.result import SyncMode, UpdateResult
from riotmanifest.update.state import FileStamp, InstalledFile, InstalledState, ManifestArchive, file_stamp

if TYPE_CHECKING:
    from collections.abc import Iterable

    from riotmanifest.downloader import BundleJobFailure, ProgressCallback
    from riotmanifest.manifest import File

ManifestInput = str | PathLike[str] | bytes | Manifest


@dataclass(slots=True)
class Installation:
    """一次同步独有的可变状态，避免在可复用的 Manifest 或更新器中保存临时目标."""

    manifest: Manifest
    root: Path
    archive: ManifestArchive | None
    state_stamp: FileStamp | None
    previous: InstalledState | None
    plan: UpdatePlan

    def _check_target(self, name: str, expected: FileStamp | None) -> None:
        """防止在计划与提交之间被其他进程更换的文件遭到覆盖."""
        if file_stamp(safe_output(self.root, name)) != expected:
            raise ManifestError("target_changed", "commit", manifest_id=self.manifest.manifest_id, file=name)

    def _check_state(self) -> None:
        """拒绝基于已被其他同步操作替换的受管集合继续写入或清理."""
        if self.archive is not None and file_stamp(self.archive.installed_file) != self.state_stamp:
            raise ManifestError("state_changed", "state", manifest_id=self.manifest.manifest_id)

    def prepare(self, group: JobGroup, staging: Staging, rebuilt: set[str]) -> None:
        """为确实需要重建的文件分配独占工作文件，批量复核并复制本地命中.

        Args:
            group: 当前清单的验证结果与补洞计划。
            staging: 任务独占的临时文件集合。
            rebuilt: 输出参数，记录后续需要提交的目标路径。

        Raises:
            ManifestError: 本地来源发生变化、路径越界或复用校验失败。
            OSError: 临时文件无法创建。
        """
        complete = {index for index, hit, _, _ in group.plan.file_stats() if hit}
        outputs = {}
        for entry in self.plan.entries:
            file = entry.file
            if entry.action is FileAction.PATCH and file.index in complete:
                continue
            outputs[file.index] = staging.stage(file.name, file.size)
            rebuilt.add(file.name)
        if outputs:
            group.plan.prepare(outputs)

    def result(
        self,
        group: JobGroup,
        operation_id: str,
        *,
        failures: list[BundleJobFailure] | None = None,
        verify_only: bool = False,
    ) -> UpdateResult:
        """按文件归属计算缺口，避免同一 Bundle 的其他成功作业被误判为失败.

        Args:
            group: 单份清单的计划与传输统计。
            operation_id: 本次联合操作标识。
            failures: 仅属于本目标的失败作业。
            verify_only: 是否仅验证。

        Returns:
            单清单结果，提交清单在实际替换成功后补充。
        """
        details = failures or []
        failed = {name for failure in details for name in failure.paths}
        stats = {index: (complete, missing) for index, complete, _, missing in group.plan.file_stats()}
        result = UpdateResult(
            operation_id=operation_id,
            actions=self.plan.actions,
            planned_bytes=group.plan.total_bytes,
            transferred_bytes=group.transferred_bytes,
            requests=group.requests,
            retries=group.retries,
            reused_bytes=group.plan.reused_bytes,
            failed=sorted(failed),
            failures=details,
            verify_only=verify_only,
        )
        for entry in self.plan.entries:
            complete, missing = stats[entry.file.index]
            if verify_only and not complete:
                result.incomplete_files.append(entry.file.name)
            if verify_only or entry.file.name in failed:
                result.missing_bytes += missing
            else:
                result.downloaded_bytes += missing
        return result

    def finish(
        self,
        staging: Staging,
        rebuilt: set[str],
        result: UpdateResult,
        *,
        remove_deleted: bool,
        stop: Event,
    ) -> None:
        """逐文件原子提交。任何作业失败都禁止本目标推进受管状态或清理旧文件.

        Args:
            staging: 当前任务独占的临时文件集合。
            rebuilt: 已预分配过的目标，未完全成功的文件留给上下文清理。
            result: 添加实际提交和移除的文件路径。
            remove_deleted: 是否清理经再次验证的原受管文件。
            stop: 收到取消时中止后续提交与清理。

        Raises:
            ManifestError: 提交前发现其他写入者或非法路径。
            OSError: 提交或保存安装状态失败。
        """
        failed = set(result.failed)
        records = self.plan.carried.copy()
        self._check_state()
        for entry in self.plan.entries:
            if stop.is_set():
                return
            file = entry.file
            if file.name in failed:
                continue
            self.manifest._require_open()
            self._check_target(file.name, entry.target_stamp)
            if file.name in rebuilt:
                staging.commit(file.name)
                result.committed_files.append(file.name)
            if self.archive is not None and not result.failures:
                stamp = FileStamp.read(safe_output(self.root, file.name))
                records[file.name] = InstalledFile.capture(file, stamp)

        if self.archive is None or result.failures or stop.is_set():
            return

        # 跳过或跨轮次承接的文件在传输期间也可能被修改，不能把它们误记为本轮已完成。
        committed = set(result.committed_files)
        for name, record in self.plan.carried.items():
            if name in committed:
                continue
            if not record.matches(self.root, name):
                if name in self.plan.actions:
                    raise ManifestError("target_changed", "commit", file=name)
                records.pop(name, None)

        if stop.is_set():
            return
        self.manifest._require_open()
        self._check_state()
        if (
            self.previous is None
            or self.previous.manifest_id != f"{self.manifest.manifest_id:016X}"
            or records != self.previous.records
        ):
            self.archive.save(self.manifest.manifest_id, records)

        # 状态指针写入失败时，旧文件仍须完整保留。移动源同样要重新校验内容才可删除。
        if remove_deleted:
            for name, record in sorted(self.plan.obsolete.items()):
                if stop.is_set():
                    return
                try:
                    removed = record.remove_if_unchanged(self.root, name)
                except OSError as exc:
                    # 旧文件可能正被其他程序占用。新版本已完成安装，单列仍需处理的旧路径。
                    result.cleanup_failures[name] = ManifestError(
                        "io_error", "cleanup", reason=type(exc).__name__, errno=exc.errno,
                        operation_id=result.operation_id, manifest_id=self.manifest.manifest_id,
                    )
                    emit(
                        "update", logging.WARNING, "cleanup_failed", stage="cleanup",
                        operation_id=result.operation_id, manifest_id=self.manifest.manifest_id,
                        reason=type(exc).__name__, errno=exc.errno,
                    )
                    continue
                if removed and self.plan.actions.get(name) is FileAction.REMOVE:
                    result.removed.append(name)


class ManifestUpdater:
    """将固定版本的清单安装到指定目录，支持逐片修复和仅验证."""

    def __init__(
        self,
        manifest: Manifest,
        output_dir: str | PathLike[str],
        *,
        old_manifest: ManifestInput | None = None,
        archive: bool = True,
    ) -> None:
        """配置受管目录，不在构造时写盘.

        Args:
            manifest: 目标清单。
            output_dir: 安装根目录。
            old_manifest: 可选的旧清单、原始字节、路径或 URL，仅提供新增文件的判断线索。
            archive: 是否使用受管状态；关闭时不会跳过、移动或删除文件。
        """
        self.manifest = manifest
        self.output_dir = Path(output_dir).absolute()
        self.old_manifest = old_manifest
        self.archive = ManifestArchive(self.output_dir) if archive else None

    def _plan(self, files: Iterable[File | str] | None, mode: SyncMode) -> Installation:
        """读取受管记录并建立文件级操作；仅验证模式不加载存档和旧版本."""
        current = self.manifest
        archive = self.archive if mode is not SyncMode.VERIFY_ONLY else None
        state_stamp = file_stamp(archive.installed_file) if archive is not None else None
        previous = archive.load_installed() if archive and state_stamp is not None else None
        with ExitStack() as stack:
            hint = None
            if mode is SyncMode.AUTO and self.old_manifest is not None:
                if isinstance(self.old_manifest, Manifest):
                    hint = self.old_manifest
                elif previous is None:
                    hint = stack.enter_context(Manifest(self.old_manifest))
            plan = build_update_plan(
                current,
                current.files.values() if files is None else files,
                self.output_dir,
                mode=mode,
                state=previous,
                old_manifest=hint,
            )
        return Installation(current, self.output_dir, archive, state_stamp, previous, plan)

    async def sync(
        self,
        files: Iterable[File | str] | None = None,
        *,
        mode: SyncMode = SyncMode.AUTO,
        remove_deleted: bool = True,
        concurrency: int | None = None,
        progress_callback: ProgressCallback | None = None,
        progress_interval_seconds: float | None = 1.0,
    ) -> UpdateResult:
        """验证并同步一个清单，复用多清单执行通道.

        Args:
            files: 文件或逻辑路径序列，None 表示全部文件。
            mode: 同步策略，默认 AUTO。
            remove_deleted: 本次成功后清理已从目标清单中消失的受管原件。
            concurrency: 网络并发上限，默认使用清单设置。
            progress_callback: 收到全生命周期进度的同步或异步函数。
            progress_interval_seconds: 周期上报间隔，非正数或 None 只发里程碑事件。

        Returns:
            同步结果。下载失败的文件保留原件，详细原因记录在 failures。

        Raises:
            ManifestError: 校验、路径检查或磁盘提交失败。
            ValueError: 参数无效。
        """
        from riotmanifest.update.multi import _sync_updaters

        results = await _sync_updaters(
            [(self, files)],
            mode=mode,
            remove_deleted=remove_deleted,
            concurrency=concurrency,
            progress_callback=progress_callback,
            progress_interval_seconds=progress_interval_seconds,
        )
        return results[0]
