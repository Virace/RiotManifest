"""原生固定位置校验与增量传输计划，Python 只消费文件级统计."""

from __future__ import annotations

from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING

from riotmanifest import _native

if TYPE_CHECKING:
    from riotmanifest.manifest import File, Manifest
    from riotmanifest.update.planner import UpdatePlan


@dataclass(frozen=True, slots=True)
class FileVerifyResult:
    """本地文件的校验结果，各字节计数均为展开后的长度.

    complete 还要求文件存在且长度精确匹配。零字节文件缺失或文件尾部多余时，
    即使 missing_bytes 为零也不能判为完整。
    """

    file: File
    exists: bool
    complete: bool
    reused_bytes: int
    missing_bytes: int


def verify_file_chunks(file: File, path: str | PathLike[str]) -> FileVerifyResult:
    """在已有文件的对应位置核对清单声明的全部分片，只读取磁盘.

    Args:
        file: 目标清单中的普通文件。
        path: 本地待验证文件。

    Returns:
        当前文件是否完整，以及命中与缺失字节数。

    Raises:
        ManifestError: 文件不可校验、算法未知或路径不安全。
        OSError: 无法读取文件。
    """
    file.manifest._require_open()
    source = Path(path)
    batch = _native.BatchPlan(file.manifest._index, [file.index], sources={file.index: source})
    _, complete, reused, missing = batch.file_stats()[0]
    return FileVerifyResult(file, source.is_file(), complete, reused, missing)


def build_batch(manifest: Manifest, plan: UpdatePlan, progress: _native.VerifyProgress) -> _native.BatchPlan:
    """按文件一次提交验证与传输计划，避免按分片创建 Python 对象.

    Args:
        manifest: 当前固定清单。
        plan: 已确定的文件操作与可复用来源。
        progress: 此次调用独享的原生进度计数与取消信号。

    Returns:
        原生计划，调用方可读取缺口统计或绑定临时目标。

    Raises:
        ManifestError: 清单参数、路径或本地读取出错。
    """
    return _native.BatchPlan(
        manifest._index,
        [entry.file.index for entry in plan.entries],
        sources={entry.file.index: entry.source for entry in plan.entries if entry.source is not None},
        gap_tolerance=manifest.gap_tolerance,
        max_ranges_per_request=manifest.max_ranges_per_request,
        full_bundle_threshold=manifest.full_bundle_threshold,
        progress=progress,
    )
