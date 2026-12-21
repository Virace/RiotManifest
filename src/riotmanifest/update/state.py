"""受管文件与安装状态的本地快照，不保存 URL、绝对路径或原始 RMAN."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from riotmanifest import _native
from riotmanifest.downloader.staging import safe_output, validate_name
from riotmanifest.errors import ManifestError

if TYPE_CHECKING:
    from riotmanifest.manifest import File

STATE_SCHEMA = 3
_STATE_PATH = ".rman/installed.json"
_MANIFEST_ID = re.compile(r"[0-9A-F]{16}")
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True, slots=True)
class FileStamp:
    """本地文件身份，区分同大小的原件和后续替换或编辑的文件."""

    size: int
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def read(cls, path: Path) -> FileStamp:
        """获取已核对边界的普通文件的身份信息.

        Args:
            path: 已经 safe_output 检查的路径。

        Returns:
            文件当前的大小、设备号、文件号、修改和元数据时间。

        Raises:
            OSError: 文件不存在或无法读取元数据。
        """
        info = path.lstat()
        return cls(info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def file_stamp(path: Path) -> FileStamp | None:
    """读取已检查的目标身份，仅在目标确实不存在时返回 None.

    Args:
        path: 安装目录内安全的目标路径。

    Returns:
        当前文件身份，或缺失时的 None。

    Raises:
        OSError: 文件存在但无法读取元数据。
    """
    try:
        return FileStamp.read(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True, slots=True)
class InstalledFile:
    """上次成功确认的文件。清理前可按分片长度重新计算摘要."""

    stamp: FileStamp
    digest: str
    hash_type: int
    chunk_sizes: str

    @classmethod
    def capture(cls, file: File, stamp: FileStamp) -> InstalledFile:
        """记录已验证文件的内容身份与原生验证所需的分片边界.

        Args:
            file: 已确认内容的文件视图。
            stamp: 本地文件在确认时的身份。

        Returns:
            不依赖旧清单原文的受管记录。

        Raises:
            ManifestError: 文件长度有变化或校验参数不可用。
        """
        if file.size != stamp.size:
            raise ManifestError("size_mismatch", "state", expected=file.size, actual=stamp.size)
        # 删除时旧清单可能已不可用。只保留各片长度，实际内容仍需按算法从磁盘复算。
        sizes = file.manifest._index.chunk_sizes(file.index)
        return cls(stamp, file.hexdigest(), file.hash_type, base64.b64encode(sizes).decode("ascii"))

    def matches(self, root: Path, name: str) -> bool:
        """检查路径是否仍指向原文件，不打开正文.

        Args:
            root: 安装目录。
            name: 状态记录的相对路径。

        Returns:
            路径安全、文件存在且元数据未变化时为真。
        """
        try:
            return FileStamp.read(safe_output(root, name)) == self.stamp
        except (ManifestError, OSError):
            return False

    def remove_if_unchanged(self, root: Path, name: str) -> bool:
        """校验过期文件的原始内容后删除，修改过、已移走或不可验证的文件留给用户.

        Args:
            root: 安装目录。
            name: 上次受管且已不在新清单的相对路径。

        Returns:
            确实删除时为真。

        Raises:
            OSError: 已验证的旧文件无法删除。
        """
        if not self.matches(root, name):
            return False
        try:
            sizes = base64.b64decode(self.chunk_sizes, validate=True)
            target = safe_output(root, name)
            valid = _native.check_file(target, sizes, self.hash_type, self.digest)
        except (binascii.Error, ValueError, ManifestError, OSError):
            return False

        # 核验大文件耗时可能较长。再次检查路径，防止误删验证期间被替换的新文件。
        if not valid or not self.matches(root, name):
            return False
        target.unlink()
        return True


@dataclass(frozen=True, slots=True)
class InstalledState:
    """一次完整同步成功后的受管集合，可能只覆盖清单的一部分."""

    schema: int
    manifest_id: str
    updated_at: str
    records: dict[str, InstalledFile]

    @property
    def files(self) -> list[str]:
        """返回已受管文件的相对路径.

        Returns:
            按名称排序的去重路径列表。
        """
        return sorted(self.records)


def _decode_record(value: object) -> InstalledFile:
    """逐字段核对本地状态，无法证明完整性的记录不授予文件管理权限."""
    if not isinstance(value, dict):
        raise ValueError("invalid record")
    record = InstalledFile(**{**value, "stamp": FileStamp(**value["stamp"])})
    if (
        not isinstance(record.digest, str)
        or not _DIGEST.fullmatch(record.digest)
        or type(record.hash_type) is not int
        or record.hash_type not in (1, 2, 3, 4)
        or not isinstance(record.chunk_sizes, str)
        or not record.chunk_sizes.isascii()
        or any(type(item) is not int for item in value["stamp"].values())
        or record.stamp.size < 0
    ):
        raise ValueError("invalid record")
    return record


class ManifestArchive:
    """读取并原子更新安装目录的 .rman/installed.json."""

    def __init__(self, output_dir: str | os.PathLike[str]) -> None:
        """指定安装目录，构造时不创建磁盘文件.

        Args:
            output_dir: 单份清单的安装根目录。
        """
        self.output_dir = Path(output_dir)
        self.root = self.output_dir / ".rman"

    @property
    def installed_file(self) -> Path:
        """取得通过目录边界检查的状态文件位置.

        Returns:
            当前安装状态文件路径。

        Raises:
            ManifestError: 状态目录或文件指向不安全的位置。
        """
        return safe_output(self.output_dir, _STATE_PATH, allow_state=True)

    def load_installed(self) -> InstalledState | None:
        """加载当前支持的状态版本。缺失、旧版、未知或损坏的记录不作为所有权依据.

        Returns:
            已解析的状态，或不可用时的 None。

        Raises:
            ManifestError: 状态路径越界。
            OSError: 文件存在但无法访问。
        """
        target = self.installed_file
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or type(data.get("schema")) is not int
                or data["schema"] != STATE_SCHEMA
                or not isinstance(data.get("manifest_id"), str)
                or not _MANIFEST_ID.fullmatch(data["manifest_id"])
                or not isinstance(data.get("updated_at"), str)
                or not isinstance(data.get("records"), dict)
            ):
                return None
            records = {}
            for name, value in data["records"].items():
                validate_name(name)
                records[name] = _decode_record(value)
            return InstalledState(STATE_SCHEMA, data["manifest_id"], data["updated_at"], records)
        except (FileNotFoundError, KeyError, TypeError, ValueError, RecursionError, ManifestError):
            return None

    def save(self, manifest_id: int, records: Mapping[str, InstalledFile]) -> None:
        """原子替换已核验的文件记录，仅供成功收尾时调用.

        Args:
            manifest_id: 当前清单的无符号 64 位 ID。
            records: 受管路径与其文件身份、验证材料。

        Raises:
            ValueError: 清单 ID、受管记录格式无效。
            ManifestError: 状态路径或受管路径不安全。
            OSError: 写入或替换失败，旧状态继续有效。
        """
        if type(manifest_id) is not int or not 0 <= manifest_id < (1 << 64):
            raise ValueError("manifest_id 超出 uint64 范围")
        if not isinstance(records, Mapping):
            raise ValueError("records 必须为受管文件映射")
        for name, record in records.items():
            validate_name(name)
            if not isinstance(record, InstalledFile):
                raise ValueError("records 含未核验的文件记录")

        state = InstalledState(
            STATE_SCHEMA,
            f"{manifest_id:016X}",
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            dict(records),
        )
        target = self.installed_file
        previous = file_stamp(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target = self.installed_file
        # 独占临时文件，避免与上次异常退出或同名用户文件冲突。Windows 替换前须先关闭。
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                delete=False,
                prefix="installed-",
                suffix=".tmp",
            ) as stream:
                temporary = Path(stream.name)
                json.dump(asdict(state), stream, ensure_ascii=False, separators=(",", ":"))
            if file_stamp(self.installed_file) != previous:
                raise ManifestError("state_changed", "state", manifest_id=manifest_id)
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
