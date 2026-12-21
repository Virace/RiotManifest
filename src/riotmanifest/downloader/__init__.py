"""批量下载计划、进度、结构化失败与多清单调度接口."""

from riotmanifest.downloader.progress import (
    BundleJobFailure,
    DownloadBatchError,
    DownloadProgress,
    ProgressCallback,
    emit_progress,
)
from riotmanifest.downloader.scheduler import (
    JobGroup,
    download,
    plan_download,
    run_job_groups,
)

__all__ = [
    "BundleJobFailure",
    "DownloadBatchError",
    "DownloadProgress",
    "JobGroup",
    "ProgressCallback",
    "download",
    "emit_progress",
    "plan_download",
    "run_job_groups",
]
