"""增量同步模式、计划口径和实际执行结果."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from riotmanifest.downloader import BundleJobFailure
    from riotmanifest.errors import ManifestError
    from riotmanifest.update.planner import FileAction


class SyncMode(Enum):
    """同步策略.

    AUTO 允许依据已确认且未变化的受管记录跳过文件。
    REPAIR 强制逐片验证，并修补所有缺口。
    VERIFY_ONLY 只读本地文件，报告缺口和预计请求量。
    FORCE_FULL 忽略本地命中，重新下载。
    """

    AUTO = "auto"
    REPAIR = "repair"
    VERIFY_ONLY = "verify_only"
    FORCE_FULL = "force_full"


@dataclass(slots=True)
class UpdateResult:
    """单份清单的同步结果.

    Attributes:
        operation_id: 关联本次验证、下载、收尾及其日志的标识。
        actions: 规范化相对路径及其计划操作。
        planned_bytes: 请求计划中的压缩字节数，包含合并间隙。
        transferred_bytes: 实际收到的网络正文字节数，包含重试和 multipart 开销。
        requests: 发送的 HTTP 请求数。
        retries: 重试次数。
        downloaded_bytes: 下载后已成功提交的展开字节数，按写入位置累计。
        reused_bytes: 固定位置命中的展开字节数，不包含快速跳过的文件。
        missing_bytes: 仅验证时的缺口，或未成功补齐的展开字节数。
        incomplete_files: 仅验证发现的不完整文件，包含零长度缺失和长度超出的情形。
        removed: 已清理的过期文件，不含 MOVE 的原路径。
        cleanup_failures: 已完成安装后无法清理的过期原件，键为原相对路径。
        failed: 下载失败而未提交的相对路径。
        failures: 携带清单、作业、文件归属和错误原因的失败明细。
        verify_only: 是否只做了验证。
        committed_files: 实际经临时文件提交的目标，按输入顺序去重。
    """

    operation_id: str
    actions: dict[str, FileAction] = field(default_factory=dict)
    planned_bytes: int = 0
    transferred_bytes: int = 0
    requests: int = 0
    retries: int = 0
    downloaded_bytes: int = 0
    reused_bytes: int = 0
    missing_bytes: int = 0
    incomplete_files: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    cleanup_failures: dict[str, ManifestError] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    failures: list[BundleJobFailure] = field(default_factory=list)
    verify_only: bool = False
    committed_files: list[str] = field(default_factory=list)
