"""面向固定版本清单的本地验证、修复和增量更新."""

from riotmanifest.update.multi import SyncTarget, sync_many
from riotmanifest.update.planner import FileAction
from riotmanifest.update.result import SyncMode, UpdateResult
from riotmanifest.update.state import InstalledState, ManifestArchive
from riotmanifest.update.updater import ManifestUpdater
from riotmanifest.update.verify import FileVerifyResult, verify_file_chunks

__all__ = [
    "FileAction",
    "FileVerifyResult",
    "InstalledState",
    "ManifestArchive",
    "ManifestUpdater",
    "SyncMode",
    "SyncTarget",
    "UpdateResult",
    "sync_many",
    "verify_file_chunks",
]
