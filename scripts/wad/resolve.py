"""基于 BIN 的 WAD section 路径回填能力."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import replace
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Literal

from league_tools import BIN, WAD

from riotmanifest import DownloadBatchError, File, Manifest, ManifestError

from .extract import ExtractionFailure, open_wad, read_entry
from .path_providers import WADPathProvider
from .report import WADFileDiffEntry, WADHeaderDiffReport

ManifestDiffStatus = Literal["added", "removed", "changed", "unchanged"]
BinDataSourceMode = Literal["extractor", "download_root_wad"]
_LOCALE_SEGMENT_PATTERN = re.compile(r"^[a-z]{2}_[a-z]{2}$", re.IGNORECASE)
_MAP_WAD_PATH_SEGMENT = "/maps/"
_DEFAULT_ROOT_WAD_CACHE_DIR = Path(".temp") / "wad-diff" / "roots"


def resolve_wad_diff_paths(
    wad_report: WADHeaderDiffReport,
    *,
    path_provider: WADPathProvider,
    old_manifest: Manifest,
    new_manifest: Manifest,
    include_section_statuses: Iterable[ManifestDiffStatus] | None = None,
    bin_data_source_mode: BinDataSourceMode = "extractor",
    root_wad_download_dir: str | PathLike[str] | None = None,
    cleanup_downloaded_root_wads: bool = True,
    download_map_root_wads: bool = False,
    root_wad_download_concurrency_limit: int | None = None,
) -> WADHeaderDiffReport:
    """从固定的两份清单分别读取根包，回填可唯一确定的 BIN 引用."""
    wad_report.check_sources(old_manifest, new_manifest)
    if not isinstance(path_provider, WADPathProvider):
        raise TypeError("path_provider 必须实现 collect_paths(wad_path) 协议。")

    statuses = _normalize_section_statuses(include_section_statuses)
    mode = _normalize_bin_data_source_mode(bin_data_source_mode)
    targets = {
        item.wad_path: _resolve_bin_source_wad_path(item.wad_path)
        for item in wad_report.files
        if _has_pending_sections(item, statuses)
    }
    # 多种语言的 WAD 可能映射到同一个根包。按根包取一次候选，两侧清单分别读取。
    candidates = {key: _normalize_paths(path_provider.collect_paths(key)) for key in sorted(set(targets.values()))}
    wanted = {key for key, paths in candidates.items() if paths}
    local = {key for key in wanted if mode == "download_root_wad" and (download_map_root_wads or not _is_map_wad_path(key))}
    results: dict[str, dict[int, str | None]] = {key: {} for key in wanted}
    failures: dict[str, list[ExtractionFailure]] = {key: [] for key in wanted}
    with ExitStack() as stack:
        run_root = None
        if local:
            root = Path(root_wad_download_dir) if root_wad_download_dir is not None else _DEFAULT_ROOT_WAD_CACHE_DIR
            root.mkdir(parents=True, exist_ok=True)
            # 即使保留下载结果，也隔离每次调用，避免并发分析读到其他版本的根包。
            run_root = (
                Path(stack.enter_context(TemporaryDirectory(prefix="run-", dir=root)))
                if cleanup_downloaded_root_wads
                else Path(mkdtemp(prefix="run-", dir=root))
            )
        for side, manifest in (("old", old_manifest), ("new", new_manifest)):
            source_files = _select_roots(manifest, wanted, failures)
            downloads = [entry for key, entry in source_files.items() if key in local and not entry.link]
            if downloads and run_root is not None:
                try:
                    _download_root_wads(manifest, downloads, run_root / side, root_wad_download_concurrency_limit)
                except DownloadBatchError as exc:
                    # 同一批中其他根包可能已成功提交。失败项不能再按本地文件打开。
                    for item in exc.failures:
                        for path in item.paths:
                            key = path.lower()
                            source_files.pop(key, None)
                            failures[key].append(
                                ExtractionFailure.from_error(path, None, item.error, manifest_id=item.manifest_id)
                            )

            for key, file in source_files.items():
                local_path = run_root / side / file.name if key in local and run_root and not file.link else None
                _collect_bank_paths(file, local_path, candidates[key], results[key], failures[key])

    resolved_files = []
    for item in wad_report.files:
        key = targets.get(item.wad_path)
        if key is None or key not in wanted:
            resolved_files.append(item)
            continue

        # 仅回填调用方指定的状态，已有路径保持不变。
        paths = results[key]
        sections = tuple(
            replace(section, path=paths[section.path_hash])
            if section.status in statuses and section.path is None and paths.get(section.path_hash) is not None
            else section
            for section in item.section_diffs
        )
        resolved_files.append(replace(item, section_diffs=sections, failures=(*item.failures, *failures[key])))

    return replace(wad_report, files=tuple(resolved_files))


def _select_roots(manifest: Manifest, wanted: set[str], failures: dict[str, list[ExtractionFailure]]) -> dict[str, File]:
    """语言包推断出的根包路径已转成小写，必须排除大小写冲突."""
    matches: dict[str, list[str]] = {}
    for name in manifest.files:
        key = name.lower()
        if key in wanted:
            matches.setdefault(key, []).append(name)
    selected = {}
    for key, names in matches.items():
        if len(names) == 1:
            selected[key] = manifest.files[names[0]]
        else:
            error = ManifestError("ambiguous_wad", "wad_lookup", actual=len(names), manifest_id=manifest.manifest_id)
            failures[key].append(ExtractionFailure.from_error(key, None, error))
    return selected


def _collect_bank_paths(
    file: File,
    local_path: Path | None,
    candidates: tuple[str, ...],
    paths: dict[int, str | None],
    failures: list[ExtractionFailure],
) -> None:
    """通过同一个公开 WAD 接口读取本地和远端根包，保留真正的读取与格式错误."""

    def record(path: str | None, error: ManifestError) -> None:
        """给失败项补全所属清单，让同名根包可区分版本."""
        failures.append(
            ExtractionFailure.from_error(file.name, path, error, manifest_id=file.manifest.manifest_id, file_index=file.index)
        )

    with ExitStack() as stack:
        try:
            archive = stack.enter_context(WAD(local_path) if local_path else open_wad(file))
        except ManifestError as exc:
            record(None, exc)
            return
        except (OSError, EOFError, ValueError) as exc:
            record(None, ManifestError("invalid_wad", "wad_header", cause=type(exc).__name__))
            return

        # 默认候选包含可能不存在的皮肤编号。只有唯一命中时才读取正文。
        for path in candidates:
            try:
                parsed = BIN(read_entry(archive, path))
            except ManifestError as exc:
                if exc.code != "wad_entry_not_found":
                    record(path, exc)
                continue
            except (ValueError, EOFError) as exc:
                record(path, ManifestError("invalid_bin", "bin_decode", cause=type(exc).__name__))
                continue

            for group in parsed.data:
                for unit in group.bank_units:
                    for bank_path in _normalize_paths(unit.bank_path):
                        key = WAD.get_hash(bank_path)
                        prior = paths.setdefault(key, bank_path)
                        if prior is not None and prior.lower() != bank_path.lower():
                            paths[key] = None
                            record(path, ManifestError("ambiguous_bank_path", "bin_lookup", path_hash=key))


def _normalize_bin_data_source_mode(mode: BinDataSourceMode) -> BinDataSourceMode:
    """规范化 BIN 数据来源模式."""
    allowed: set[BinDataSourceMode] = {"extractor", "download_root_wad"}
    if mode not in allowed:
        raise ValueError(f"bin_data_source_mode 仅支持 {sorted(allowed)}，当前值: {mode!r}")
    return mode


def _has_pending_sections(
    file_entry: WADFileDiffEntry,
    section_status_filter: set[ManifestDiffStatus],
) -> bool:
    """判断当前 WAD 是否存在待回填的 section."""
    return any(section.status in section_status_filter and section.path is None for section in file_entry.section_diffs)


def _download_root_wads(
    manifest: Manifest,
    files: list[File],
    output: Path,
    concurrency: int | None,
) -> None:
    """在没有活动事件循环的线程运行一次批量下载，避免创建无法等待的协程."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("当前线程已有活动事件循环，请使用 asyncio.to_thread 执行同步根包回填")
    asyncio.run(manifest.download(files, output, concurrency=concurrency))


def _is_map_wad_path(wad_path: str) -> bool:
    """判断是否为地图类 WAD 路径."""
    normalized = wad_path.strip().replace("\\", "/").lower()
    return _MAP_WAD_PATH_SEGMENT in normalized


def _resolve_bin_source_wad_path(wad_path: str) -> str:
    """将区域 WAD 映射为 BIN 提取来源 WAD（优先根包）."""
    normalized = wad_path.strip().replace("\\", "/")
    if not normalized:
        return normalized

    lowered = normalized.lower()
    suffix = ".wad.client"
    if not lowered.endswith(suffix):
        return lowered

    stem = normalized[: -len(suffix)]
    if "." not in stem:
        return lowered

    base, last_segment = stem.rsplit(".", 1)
    if _LOCALE_SEGMENT_PATTERN.fullmatch(last_segment) is not None:
        return f"{base}{suffix}".lower()
    return lowered


def _normalize_section_statuses(
    statuses: Iterable[ManifestDiffStatus] | None,
) -> set[ManifestDiffStatus]:
    """规范化 section 状态过滤集合."""
    allowed: set[ManifestDiffStatus] = {"added", "removed", "changed", "unchanged"}
    default_statuses: set[ManifestDiffStatus] = {"added", "removed", "changed"}
    if statuses is None:
        return default_statuses
    if isinstance(statuses, str):
        statuses = (statuses,)
    return {status for status in statuses if status in allowed}


def _normalize_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """路径去重与标准化（反斜杠转正斜杠）."""
    deduplicated: dict[str, str] = {}
    for path in (paths,) if isinstance(paths, str) else paths:
        if not isinstance(path, str):
            continue
        cleaned = path.strip().replace("\\", "/")
        if not cleaned:
            continue
        deduplicated.setdefault(cleaned.lower(), cleaned)
    return tuple(deduplicated[key] for key in sorted(deduplicated))
