"""用固定清单的可定位流读取 WAD；归档规则与条目解压由 league-tools 处理."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import TYPE_CHECKING, Any, BinaryIO, Generic, TypeVar

from riotmanifest.diagnostics import emit, operation_id
from riotmanifest.errors import ManifestError
from riotmanifest.game.metadata import expected_manifest_id
from riotmanifest.manifest import File, Manifest

if TYPE_CHECKING:
    from league_tools.formats import WAD
    from league_tools.formats.wad.parser import WADSection

_T = TypeVar("_T")
_Targets = Mapping[str, Iterable[str]]
_Target = tuple[str, str]


def require_wad() -> type[WAD]:
    """首次使用组合功能时加载 WAD，并把缺失依赖与依赖自身损坏区分开.

    Returns:
        league-tools 提供的 WAD 类型。

    Raises:
        ModuleNotFoundError: 没有安装 WAD 功能所需的包。
    """
    try:
        from league_tools.formats import WAD
    except ModuleNotFoundError as exc:
        if exc.name != "league_tools":
            raise
        raise ModuleNotFoundError(
            'WAD 与 BIN 功能需要安装可选依赖，请运行 pip install "riotmanifest[wad]"',
            name="league_tools",
        ) from None
    return WAD


@dataclass(frozen=True, slots=True)
class WADHeader:
    """脱离底层流的 WAD 目录快照，保留重复条目和原始顺序."""

    version: tuple[int, ...]
    files: tuple[WADSection, ...]

    @staticmethod
    def get_hash(path: str) -> int:
        """使用归档库的路径规则计算哈希.

        Args:
            path: WAD 内部路径。

        Returns:
            无符号 64 位路径哈希。
        """
        return require_wad().get_hash(path)


@dataclass(frozen=True, slots=True)
class ExtractionFailure:
    """提取失败的目标及原因，context 保留区间读取层的诊断字段."""

    wad: str = field(repr=False)
    path: str | None = field(repr=False)
    code: str
    stage: str
    retryable: bool
    context: dict[str, Any]

    @classmethod
    def from_error(
        cls, wad: str, path: str | None, error: ManifestError, **context: Any
    ) -> ExtractionFailure:
        """将错误与批次中的原始请求关联.

        Args:
            wad: 请求的 WAD 名称。
            path: 请求的内部路径，目录级操作可以为空。
            error: 带有结构化上下文的原始错误。
            **context: 当前批次的标识。已有的底层请求和操作标识优先保留。

        Returns:
            可序列化的失败记录。
        """
        return cls(wad, path, error.code, error.stage, error.retryable, context | error.context)


@dataclass(frozen=True, slots=True)
class ExtractionResult(Generic[_T]):
    """按 WAD 和内部路径索引的结果，失败项的值为空且逐项记录原因."""

    files: dict[str, dict[str, _T | None]] = field(repr=False)
    failures: tuple[ExtractionFailure, ...]


def _plan_outputs(root: Path, targets: _Targets) -> tuple[dict[_Target, str], dict[_Target, ManifestError]]:
    """先检查整个批次，再读取任何条目，避免同名结果和文件、目录冲突依赖输入顺序."""
    from riotmanifest.downloader.staging import safe_output, validate_name

    names: dict[_Target, str] = {}
    rejected: dict[_Target, ManifestError] = {}
    owners: dict[str, list[_Target]] = {}
    for wad, paths in targets.items():
        scope = wad.replace("\\", "/").rsplit("/", 1)[-1]
        for path in paths:
            target = (wad, path)
            # 避免先做 resolve 或 Path 归一化而隐藏目录跳转、绝对路径和链接。
            name = scope + "/" + path.replace("\\", "/")
            try:
                validate_name(name)
            except ManifestError as exc:
                rejected[target] = ManifestError("invalid_output_path", "wad_write", cause=exc.code)
                continue
            names[target] = name
            owners.setdefault(name.casefold(), []).append(target)

    conflicts = {key for key, items in owners.items() if len(items) > 1}
    for key in owners:
        for parent in PurePosixPath(key).parents:
            if parent.as_posix() in owners:
                conflicts.update((key, parent.as_posix()))
    for target, name in names.items():
        if name.casefold() in conflicts:
            rejected[target] = ManifestError("duplicate_target", "wad_write")
            continue
        try:
            safe_output(root, name)
        except ManifestError as exc:
            rejected[target] = ManifestError("invalid_output_path", "wad_write", cause=exc.code)
        except OSError as exc:
            rejected[target] = ManifestError("wad_write_failed", "wad_write", cause=type(exc).__name__)
    return names, rejected


class WADExtractor:
    """在一个固定版本的 Manifest 上按需打开 WAD 和其内部条目."""

    def __init__(
        self,
        manifest: Manifest | str | PathLike[str] | bytes,
        **manifest_options: Any,
    ) -> None:
        """复用已有清单或从原始输入打开新清单.

        Args:
            manifest: 现有清单、路径、URL 或 RMAN 原始字节。
            **manifest_options: 新建清单时传给 Manifest 的读取选项。

        Raises:
            ModuleNotFoundError: 未安装可选 WAD 依赖。
            TypeError: 已有清单重复配置读取选项，或输入类型不符。
        """
        if not isinstance(manifest, (Manifest, str, PathLike, bytes)):
            raise TypeError("需要 Manifest 实例、清单路径、URL 或 RMAN 字节")
        self._wad = require_wad()
        if isinstance(manifest, Manifest):
            if manifest_options:
                raise TypeError("读取选项应在创建 Manifest 时指定")
            self.manifest = manifest
            self._owned = False
        else:
            if "expected_id" not in manifest_options:
                manifest_options["expected_id"] = expected_manifest_id(manifest)
            self.manifest = Manifest(manifest, **manifest_options)
            self._owned = True
        self._closed = False

    def __enter__(self) -> WADExtractor:
        """进入提取上下文."""
        self._check_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文，释放自主打开的清单."""
        self.close()

    def _check_open(self) -> None:
        """拒绝在提取器关闭后继续发起读取，即使借用的清单仍有效."""
        if self._closed:
            raise ManifestError("closed", "wad_open", manifest_id=self.manifest.manifest_id)

    def close(self) -> None:
        """关闭提取器，保留调用方传入的 Manifest 及其共享缓存."""
        if not self._closed and self._owned:
            self.manifest.close()
        self._closed = True

    def _find_file(self, name: str) -> File:
        """优先匹配完整路径；忽略大小写或只给文件名时必须唯一命中."""
        exact = self.manifest.files.get(name)
        if exact is not None:
            return exact
        key = name.replace("\\", "/").casefold()
        matches = [
            path
            for path in self.manifest.files
            if path.casefold() == key or ("/" not in key and path.rsplit("/", 1)[-1].casefold() == key)
        ]
        if len(matches) != 1:
            code = "wad_not_found" if not matches else "ambiguous_wad"
            raise ManifestError(
                code, "wad_lookup", manifest_id=self.manifest.manifest_id, actual=len(matches)
            )
        return self.manifest.files[matches[0]]

    @contextmanager
    def open_wad(self, wad: str | File) -> Iterator[WAD]:
        """打开可按条目读取的 WAD，离开上下文时释放其流.

        Args:
            wad: 清单中的文件、完整路径或唯一文件名。

        Yields:
            league-tools WAD 对象，支持 find_entries、get_entry 和 open_entry。

        Raises:
            ManifestError: WAD 不唯一、不存在、读取失败或目录损坏。
        """
        self._check_open()
        file = self._find_file(wad) if isinstance(wad, str) else wad
        with self.manifest.open(file) as source:
            try:
                archive = self._wad(source)
            except (ValueError, EOFError, OSError) as exc:
                raise ManifestError(
                    "invalid_wad",
                    "wad_header",
                    manifest_id=self.manifest.manifest_id,
                    file_index=file.index,
                    cause=type(exc).__name__,
                ) from None
            with archive:
                yield archive

    @staticmethod
    def _lookup(archive: WAD, path: str | int) -> WADSection:
        """只接受唯一条目，避免同哈希后出现的记录静默覆盖前一条."""
        try:
            return archive.get_entry(path)
        except KeyError:
            raise ManifestError("wad_entry_not_found", "wad_lookup") from None
        except ValueError:
            raise ManifestError("ambiguous_wad_entry", "wad_lookup") from None

    @contextmanager
    def open_entry(self, wad: str | File, path: str | int) -> Iterator[BinaryIO]:
        """在 WAD 内打开一个可定位的逻辑条目，适合交给 WPK、BNK 等读取器.

        Args:
            wad: 清单中的 WAD 文件或路径。
            path: 包内路径或 64 位路径哈希。

        Yields:
            仅在该上下文中有效的条目流。

        Raises:
            ManifestError: 不能唯一定位条目、无法打开归档或读取失败。
        """
        self._check_open()
        file = self._find_file(wad) if isinstance(wad, str) else wad
        with self.open_wad(file) as archive:
            try:
                entry = self._lookup(archive, path)
            except ManifestError as exc:
                raise exc.with_context(manifest_id=self.manifest.manifest_id, file_index=file.index) from None
            try:
                stream = archive.open_entry(entry)
            except ManifestError:
                raise
            except Exception as exc:
                raise ManifestError(
                    "invalid_wad_entry",
                    "wad_open",
                    path_hash=entry.path_hash,
                    cause=type(exc).__name__,
                    manifest_id=self.manifest.manifest_id,
                    file_index=file.index,
                ) from None
            with stream:
                yield stream

    def get_wad_header(self, wad_file: str | File) -> WADHeader:
        """读取 WAD 目录，返回后立即释放底层流.

        Args:
            wad_file: 清单中的 WAD 文件或路径。

        Returns:
            保持原始顺序的目录快照。

        Raises:
            ManifestError: 无法打开或读取目录。
        """
        with self.open_wad(wad_file) as wad:
            return WADHeader(tuple(wad.version), tuple(wad.files))

    def extract_files(self, wad_file_paths: _Targets) -> ExtractionResult[bytes]:
        """完整读取少量指定条目.

        Args:
            wad_file_paths: WAD 路径到内部路径序列的映射。

        Returns:
            内存字节与逐项失败记录。

        Raises:
            ManifestError: 提取器已经关闭。
        """
        return self._extract(wad_file_paths, lambda _wad, _path, data: data)

    def extract_files_to_disk(
        self,
        wad_file_paths: _Targets,
        output_dir: str | PathLike[str],
    ) -> ExtractionResult[Path]:
        """逐条写到指定目录，不在内存中保留所有已提取的数据.

        Args:
            wad_file_paths: WAD 路径到内部路径序列的映射。
            output_dir: 存放各 WAD 同名子目录的根目录。

        Returns:
            已写入的绝对路径与逐项失败记录。

        Raises:
            ManifestError: 提取器已经关闭。
        """
        from riotmanifest.downloader.staging import Staging

        self._check_open()
        root = Path(output_dir).absolute()
        targets = {wad: tuple(dict.fromkeys(paths)) for wad, paths in wad_file_paths.items()}
        names, rejected = _plan_outputs(root, targets)

        def save(wad: str, path: str, data: bytes) -> Path:
            """每次提交前重新检查目标路径和临时文件身份，失败时保留原文件."""
            name = names[wad, path]
            with Staging(root) as staging:
                staging.stage(name, len(data)).write_bytes(data)
                staging.commit(name)
            return root / name

        return self._extract(targets, save, rejected)

    def _extract(
        self,
        targets: _Targets,
        store: Callable[[str, str, bytes], _T],
        rejected: Mapping[_Target, ManifestError] | None = None,
    ) -> ExtractionResult[_T]:
        """每份 WAD 只打开一次。目录失败归属到该包，条目失败不影响同批其他目标."""
        self._check_open()
        operation = operation_id()
        results: dict[str, dict[str, _T | None]] = {}
        failures: list[ExtractionFailure] = []
        context = {"manifest_id": self.manifest.manifest_id, "operation_id": operation, "batch_id": operation}
        for name, paths in targets.items():
            values: dict[str, _T | None] = dict.fromkeys(paths)
            results[name] = values
            pending = []
            for path in values:
                if rejected and (name, path) in rejected:
                    failures.append(ExtractionFailure.from_error(name, path, rejected[name, path], **context))
                else:
                    pending.append(path)
            if not pending:
                continue

            try:
                file = self._find_file(name)
                with self.open_wad(file) as archive:
                    for path in pending:
                        try:
                            entry = self._lookup(archive, path)
                            data = _read_entry(archive, entry)
                            values[path] = store(name, path, data)
                        except ManifestError as exc:
                            failures.append(
                                ExtractionFailure.from_error(
                                    name, path, exc, file_index=file.index, **context
                                )
                            )
                        except OSError as exc:
                            error = ManifestError("wad_write_failed", "wad_write", cause=type(exc).__name__)
                            failures.append(
                                ExtractionFailure.from_error(
                                    name, path, error, file_index=file.index, **context
                                )
                            )
            except ManifestError as exc:
                failures.extend(ExtractionFailure.from_error(name, path, exc, **context) for path in pending)

        # 底层读取器已记录网络与校验错误；此处只在有归档层失败时汇总一次。
        local_failure = any(item.stage.startswith("wad_") or item.stage == "staging" for item in failures)
        emit(
            "extractor",
            logging.ERROR if local_failure else logging.INFO,
            "extraction_completed",
            operation_id=operation,
            stage="wad_extract",
            manifest_id=self.manifest.manifest_id,
            requested=sum(len(paths) for paths in results.values()),
            failed=len(failures),
        )
        return ExtractionResult(results, tuple(failures))


def _read_entry(archive: WAD, entry: WADSection) -> bytes:
    """按归档库约定读取并校验整个条目，原样保留底层 RMAN 错误."""
    try:
        return archive.read_entry(entry)
    except ManifestError:
        raise
    except Exception as exc:
        # WAD 的多种压缩后端没有共用异常基类，错误文本可能包含文件正文。
        raise ManifestError(
            "invalid_wad_entry", "wad_decode", path_hash=entry.path_hash, cause=type(exc).__name__
        ) from None
