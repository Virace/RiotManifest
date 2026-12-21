"""由调用方持有清单，按唯一条目提取并逐项安全写入."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path, PurePosixPath
from typing import Any, Generic, TypeVar

from league_tools import WAD, WADFormatError

from riotmanifest import File, Manifest, ManifestError
from riotmanifest.downloader.staging import Staging, safe_output, validate_name

_T = TypeVar("_T")
_Targets = Mapping[str, Iterable[str]]
_Target = tuple[str, str]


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
    def from_error(cls, wad: str, path: str | None, error: ManifestError, **context: Any) -> ExtractionFailure:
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


def _find_file(manifest: Manifest, name: str) -> File:
    """优先匹配完整路径；忽略大小写或只给文件名时必须唯一命中."""
    exact = manifest.files.get(name)
    if exact is not None:
        return exact
    key = name.replace("\\", "/").casefold()
    matches = [
        path
        for path in manifest.files
        if path.casefold() == key or ("/" not in key and path.rsplit("/", 1)[-1].casefold() == key)
    ]
    if len(matches) != 1:
        code = "wad_not_found" if not matches else "ambiguous_wad"
        raise ManifestError(code, "wad_lookup", manifest_id=manifest.manifest_id, actual=len(matches))
    return manifest.files[matches[0]]


@contextmanager
def open_wad(file: File) -> Iterator[WAD]:
    """借用清单文件，保留底层错误，只在打开阶段归类目录错误."""
    with file.open() as source:
        try:
            wad = WAD.from_source(source)
        except (WADFormatError, EOFError) as exc:
            raise ManifestError(
                "invalid_wad",
                "wad_header",
                manifest_id=file.manifest.manifest_id,
                file_index=file.index,
                cause=type(exc).__name__,
            ) from None
        with wad:
            yield wad


def read_entry(wad: WAD, path: str) -> bytes:
    """拒绝同哈希歧义，读取并验证唯一条目."""
    try:
        entry = wad.get_entry(path)
    except KeyError:
        raise ManifestError("wad_entry_not_found", "wad_lookup") from None
    except ValueError:
        raise ManifestError("ambiguous_wad_entry", "wad_lookup") from None
    try:
        return wad.read_entry(entry)
    except WADFormatError as exc:
        raise ManifestError("invalid_wad_entry", "wad_decode", path_hash=entry.path_hash, cause=type(exc).__name__) from None


def extract_files(manifest: Manifest, targets: _Targets) -> ExtractionResult[bytes]:
    """提取少量条目到内存，失败项保留为 None."""
    return _extract(manifest, targets, lambda _wad, _path, data: data)


def extract_files_to_disk(manifest: Manifest, targets: _Targets, output_dir: str | PathLike[str]) -> ExtractionResult[Path]:
    """全批次检查命名冲突，每个成功条目单独原子替换."""
    root = Path(output_dir).absolute()
    targets = {wad: tuple(dict.fromkeys((paths,) if isinstance(paths, str) else paths)) for wad, paths in targets.items()}
    names, rejected = _plan_outputs(root, targets)

    def save(wad: str, path: str, data: bytes) -> Path:
        """每次提交前重新检查目标路径和临时文件身份，失败时保留原文件."""
        name = names[wad, path]
        with Staging(root) as staging:
            staging.stage(name, len(data)).write_bytes(data)
            staging.commit(name)
        return root / name

    return _extract(manifest, targets, save, rejected)


def _extract(
    manifest: Manifest,
    targets: _Targets,
    store: Callable[[str, str, bytes], _T],
    rejected: Mapping[_Target, ManifestError] | None = None,
) -> ExtractionResult[_T]:
    """目录失败只影响当前包，同包的不同条目独立记录."""
    results: dict[str, dict[str, _T | None]] = {}
    failures: list[ExtractionFailure] = []
    for name, paths in targets.items():
        values: dict[str, _T | None] = dict.fromkeys((paths,) if isinstance(paths, str) else paths)
        results[name] = values
        pending = []
        context = {"manifest_id": manifest.manifest_id}
        for path in values:
            if rejected and (name, path) in rejected:
                failures.append(ExtractionFailure.from_error(name, path, rejected[name, path], **context))
            else:
                pending.append(path)
        if not pending:
            continue
        try:
            file = _find_file(manifest, name)
            context["file_index"] = file.index
            with open_wad(file) as archive:
                for path in pending:
                    try:
                        data = read_entry(archive, path)
                    except ManifestError as exc:
                        failures.append(ExtractionFailure.from_error(name, path, exc, **context))
                        continue
                    try:
                        values[path] = store(name, path, data)
                    except ManifestError as exc:
                        failures.append(ExtractionFailure.from_error(name, path, exc, **context))
                    except OSError as exc:
                        error = ManifestError("wad_write_failed", "wad_write", cause=type(exc).__name__)
                        failures.append(ExtractionFailure.from_error(name, path, error, **context))
        except ManifestError as exc:
            failures.extend(ExtractionFailure.from_error(name, path, exc, **context) for path in pending)
    return ExtractionResult(results, tuple(failures))
