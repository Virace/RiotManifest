"""将已确认的安装状态和待同步路径转换为文件操作，分片计划由 Rust 生成."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from riotmanifest.downloader.staging import safe_output, validate_name
from riotmanifest.errors import ManifestError
from riotmanifest.update.result import SyncMode
from riotmanifest.update.state import FileStamp, file_stamp

if TYPE_CHECKING:
    from riotmanifest.manifest import File, Manifest
    from riotmanifest.update.state import InstalledFile, InstalledState


class FileAction(Enum):
    """计划动作，实际写入结果见 UpdateResult.committed_files."""

    SKIP = "skip"
    PATCH = "patch"
    NEW = "new"
    MOVE = "move"
    REMOVE = "remove"


@dataclass(slots=True)
class PlanEntry:
    """需要验证或写盘的目标。移动时复用源与写入目标不同."""

    file: File
    action: FileAction
    target_stamp: FileStamp | None
    source: Path | None


@dataclass(slots=True)
class UpdatePlan:
    """一份清单的受管状态变更与交给原生层执行的文件集合."""

    actions: dict[str, FileAction] = field(default_factory=dict)
    entries: list[PlanEntry] = field(default_factory=list)
    carried: dict[str, InstalledFile] = field(default_factory=dict)
    obsolete: dict[str, InstalledFile] = field(default_factory=dict)

    def by_action(self, action: FileAction) -> list[str]:
        """列出指定操作的逻辑路径，保留目标文件顺序.

        Args:
            action: 计划操作类型。

        Returns:
            所有匹配路径。
        """
        return [name for name, current in self.actions.items() if current is action]


def _collect_managed(plan: UpdatePlan, state: InstalledState, manifest: Manifest, root: Path) -> None:
    """旧记录仅在文件身份和目标内容都未变时继承，只有目标清单确实不再收录的路径可清理."""
    # Windows 上仅改变大小写的路径仍可能指向同一个文件。不能提交后再把它当旧路径删除。
    target_paths = {name.casefold() for name in manifest.files}
    for name, record in state.records.items():
        if not record.matches(root, name):
            continue
        if name.casefold() not in target_paths:
            plan.obsolete[name] = record
            continue
        current = manifest.files.get(name)
        if current is None or current.link or current.size != record.stamp.size:
            continue
        try:
            if current.hash_type == record.hash_type and current.hexdigest() == record.digest:
                plan.carried[name] = record
        except ManifestError as error:
            # 不支持的参数不能作为已验证内容继承。选中此文件时由原生计划明确报告。
            if error.stage != "parameters":
                raise


def build_update_plan(
    manifest: Manifest,
    files: Iterable[File | str],
    root: Path,
    *,
    mode: SyncMode,
    state: InstalledState | None,
    old_manifest: Manifest | None = None,
) -> UpdatePlan:
    """按新清单和本地文件身份决定操作，旧清单提示本身不授予管理权限.

    Args:
        manifest: 目标版本，所有输入文件必须归属于该清单。
        files: 文件或逻辑路径，按首次出现的顺序去重。
        root: 安装根目录。
        mode: 验证、复用及写盘模式。
        state: 已识别的受管状态。
        old_manifest: 在不与受管版本冲突时，可据此标记新增文件。

    Returns:
        待处理目标、受管覆盖与原文件清理候选。

    Raises:
        ManifestError: 文件来自其他清单或路径越界、冲突。
        OSError: 无法检查本地文件。
    """
    manifest._require_open()
    plan = UpdatePlan()
    if state is not None and mode is not SyncMode.VERIFY_ONLY:
        _collect_managed(plan, state, manifest, root)

    # 首装或空目录的只读预估无需为每个目录层级重复 lstat。实际写盘和替换前仍会检查路径。
    try:
        root.lstat()
        missing_root = False
    except FileNotFoundError:
        missing_root = True

    # 旧文件可作为一次 MOVE 的来源。相同内容的多个旧路径按名称有序分配。
    moves: dict[str, list[str]] = defaultdict(list)
    for name in sorted(plan.obsolete, reverse=True):
        moves[plan.obsolete[name].digest].append(name)
    used_sources: set[str] = set()
    seen: set[str] = set()
    removed_digests: set[str] | None = None

    for selection in files:
        file = manifest.resolve(selection)
        name = file.name
        if name in plan.actions:
            continue
        if file.link:
            plan.actions[name] = FileAction.SKIP
            continue
        if name.casefold() in seen:
            raise ManifestError(
                "duplicate_target", "plan", manifest_id=manifest.manifest_id, file_index=file.index
            )
        seen.add(name.casefold())
        if mode is SyncMode.AUTO and name in plan.carried:
            plan.actions[name] = FileAction.SKIP
            continue

        if missing_root:
            validate_name(name)
            stamp = None
            source = None
        else:
            output = safe_output(root, name)
            stamp = file_stamp(output)
            source = output if stamp is not None and mode is not SyncMode.FORCE_FULL else None

        action = FileAction.PATCH
        if mode is SyncMode.AUTO and moves and (options := moves.get(file.hexdigest())):
            old_name = options.pop()
            used_sources.add(old_name)
            source = safe_output(root, old_name)
            action = FileAction.MOVE
        elif (
            mode is SyncMode.AUTO
            and old_manifest is not None
            and (state is None or f"{old_manifest.manifest_id:016X}" == state.manifest_id)
            and name not in old_manifest.files
        ):
            # 旧清单只帮助区分 NEW 和可能的改名。没有所有权时只能读取显式目标自身。
            if removed_digests is None:
                removed_digests = {
                    item.hexdigest()
                    for item in old_manifest.files.values()
                    if not item.link and item.name not in manifest.files
                }
            if file.hexdigest() not in removed_digests:
                action = FileAction.NEW

        plan.actions[name] = action
        plan.entries.append(PlanEntry(file, action, stamp, source))

    for name in sorted(plan.obsolete.keys() - used_sources):
        plan.actions[name] = FileAction.REMOVE
    return plan
