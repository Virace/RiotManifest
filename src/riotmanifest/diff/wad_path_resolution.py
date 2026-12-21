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
from typing import TYPE_CHECKING, Literal

from riotmanifest.diff.manifest_diff import ManifestDiffStatus, ManifestInput
from riotmanifest.diff.path_providers import WADPathProvider
from riotmanifest.diff.wad_header_diff import (
    WADFileDiffEntry,
    WADHeaderDiffReport,
    _resolve_manifest_inputs,
    attach_wad_sections_to_manifest_report,
)
from riotmanifest.errors import ManifestError
from riotmanifest.extractor import ExtractionFailure, WADExtractor
from riotmanifest.extractor.wad_extractor import _read_entry, require_wad
from riotmanifest.manifest import File, Manifest

if TYPE_CHECKING:
    from league_tools.formats import WAD

BinDataSourceMode = Literal["extractor", "download_root_wad"]
_LOCALE_SEGMENT_PATTERN = re.compile(r"^[a-z]{2}_[a-z]{2}$", re.IGNORECASE)
_MAP_WAD_PATH_SEGMENT = "/maps/"
_DEFAULT_ROOT_WAD_CACHE_DIR = Path(".cache") / "wad_root_wad_bin_resolution"


def resolve_wad_diff_paths(
    wad_report: WADHeaderDiffReport,
    *,
    path_provider: WADPathProvider,
    old_manifest: ManifestInput | None = None,
    new_manifest: ManifestInput | None = None,
    include_section_statuses: Iterable[ManifestDiffStatus] | None = None,
    bin_data_source_mode: BinDataSourceMode = "extractor",
    root_wad_download_dir: str | PathLike[str] | None = None,
    cleanup_downloaded_root_wads: bool = True,
    download_map_root_wads: bool = False,
    root_wad_download_concurrency_limit: int | None = None,
) -> WADHeaderDiffReport:
    """用 BIN 的 `bank_units.bank_path` 回填 `WADSectionDiffEntry.path`.

    Args:
        wad_report: 已计算好的 WAD 头部 diff 报告。
        path_provider: BIN 种子路径提供器，实现 `collect_paths(wad_path)`。
        old_manifest: 可选旧 manifest；不传时尝试复用 `wad_report` 运行时上下文。
        new_manifest: 可选新 manifest；不传时尝试复用 `wad_report` 运行时上下文。
        include_section_statuses: 仅回填指定状态的 section。
            不传时默认处理 `added/removed/changed`。
        bin_data_source_mode: BIN 数据来源模式：
            - `extractor`: 使用 `WADExtractor.open_wad` 按需提取（默认）。
            - `download_root_wad`: 优先下载 root WAD 到本地再解析 BIN。
        root_wad_download_dir: `download_root_wad` 模式的本地缓存目录。
            不传时默认使用 `./.cache/wad_root_wad_bin_resolution`。
        cleanup_downloaded_root_wads: 是否在本次回填结束后清理下载的 root WAD。
            默认开启，异常时也会清理。
        download_map_root_wads: `download_root_wad` 模式下是否对地图类 WAD 也走整包下载。
            默认 `False`，地图仍走 extractor 按需提取。
        root_wad_download_concurrency_limit: root WAD 整包下载并发上限。
            不传则使用 manifest 默认并发。

    Returns:
        与输入同结构的新 `WADHeaderDiffReport`；可匹配项会回填到
        `WADSectionDiffEntry.path`，未匹配保持 `None`。

    Raises:
        TypeError: `path_provider` 不符合协议时抛出。
        ValueError: manifest 上下文不可用或参数非法时抛出。
    """
    if not isinstance(path_provider, WADPathProvider):
        raise TypeError("path_provider 必须实现 collect_paths(wad_path) 协议。")

    wad_type = require_wad()
    statuses = _normalize_section_statuses(include_section_statuses)
    mode = _normalize_bin_data_source_mode(bin_data_source_mode)
    targets = {
        item.wad_path: _resolve_bin_source_wad_path(item.wad_path)
        for item in wad_report.files
        if _has_pending_sections(item, statuses)
    }
    # 多种语言的 WAD 可能映射到同一个根包。按根包取一次候选，两侧清单分别读取。
    candidates = {
        key: _normalize_paths(path_provider.collect_paths(key)) for key in sorted(set(targets.values()))
    }
    wanted = {key for key, paths in candidates.items() if paths}
    local = {
        key
        for key in wanted
        if mode == "download_root_wad" and (download_map_root_wads or not _is_map_wad_path(key))
    }
    results: dict[str, dict[int, str]] = {key: {} for key in wanted}
    failures: dict[str, list[ExtractionFailure]] = {key: [] for key in wanted}
    with ExitStack() as stack:
        old, new = _resolve_manifest_inputs(
            old_manifest=old_manifest,
            new_manifest=new_manifest,
            manifest_report=wad_report.manifest_report,
            stack=stack,
        )
        run_root = None
        if local:
            root = (
                Path(root_wad_download_dir)
                if root_wad_download_dir is not None
                else _DEFAULT_ROOT_WAD_CACHE_DIR
            )
            root.mkdir(parents=True, exist_ok=True)
            # 即使保留下载结果，也隔离每次调用，避免并发分析读到其他版本的根包。
            run_root = (
                Path(stack.enter_context(TemporaryDirectory(prefix="run-", dir=root)))
                if cleanup_downloaded_root_wads
                else Path(mkdtemp(prefix="run-", dir=root))
            )
        for side, manifest in (("old", old), ("new", new)):
            source_files = {
                path.lower(): manifest.files[path] for path in manifest.files if path.lower() in wanted
            }
            downloads = [entry for key, entry in source_files.items() if key in local and not entry.link]
            if downloads and run_root is not None:
                _download_root_wads(manifest, downloads, run_root / side, root_wad_download_concurrency_limit)

            with WADExtractor(manifest) as extractor:
                for key, file in source_files.items():
                    local_path = (
                        run_root / side / file.name if key in local and run_root and not file.link else None
                    )
                    _collect_bank_paths(
                        extractor,
                        file,
                        local_path,
                        candidates[key],
                        results[key],
                        failures[key],
                        wad_type,
                    )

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
            if section.status in statuses and section.path is None and section.path_hash in paths
            else section
            for section in item.section_diffs
        )
        resolved_files.append(
            replace(item, section_diffs=sections, failures=(*item.failures, *failures[key]))
        )

    return replace(
        wad_report,
        files=tuple(resolved_files),
        manifest_report=attach_wad_sections_to_manifest_report(
            manifest_report=wad_report.manifest_report,
            wad_files=resolved_files,
        ),
    )


def _collect_bank_paths(
    extractor: WADExtractor,
    file: File,
    local_path: Path | None,
    candidates: tuple[str, ...],
    paths: dict[int, str],
    failures: list[ExtractionFailure],
    wad_type: type[WAD],
) -> None:
    """通过同一个公开 WAD 接口读取本地和远端根包，保留真正的读取与格式错误."""
    from league_tools.formats import BIN

    def record(path: str | None, error: ManifestError) -> None:
        """给失败项补全所属清单，让同名根包可区分版本."""
        failures.append(
            ExtractionFailure.from_error(
                file.name, path, error, manifest_id=extractor.manifest.manifest_id, file_index=file.index
            )
        )

    with ExitStack() as stack:
        try:
            archive = stack.enter_context(wad_type(local_path) if local_path else extractor.open_wad(file))
        except ManifestError as exc:
            record(None, exc)
            return
        except (OSError, EOFError, ValueError) as exc:
            record(None, ManifestError("invalid_wad", "wad_header", cause=type(exc).__name__))
            return

        # 默认候选包含可能不存在的皮肤编号。只有唯一命中时才读取正文。
        for path in candidates:
            try:
                entry = archive.get_entry(path)
            except KeyError:
                continue
            except ValueError:
                record(path, ManifestError("ambiguous_wad_entry", "wad_lookup"))
                continue
            try:
                parsed = BIN(_read_entry(archive, entry))
            except ManifestError as exc:
                record(path, exc)
                continue
            except (ValueError, EOFError) as exc:
                record(path, ManifestError("invalid_bin", "bin_decode", cause=type(exc).__name__))
                continue

            for group in parsed.data:
                for unit in group.bank_units:
                    for bank_path in _normalize_paths(unit.bank_path):
                        paths.setdefault(wad_type.get_hash(bank_path), bank_path)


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
    return any(
        section.status in section_status_filter and section.path is None
        for section in file_entry.section_diffs
    )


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
    normalized = {status for status in statuses if status in allowed}
    return normalized or default_statuses


def _normalize_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """路径去重与标准化（反斜杠转正斜杠）."""
    deduplicated: dict[str, str] = {}
    for path in paths:
        if not isinstance(path, str):
            continue
        cleaned = path.strip().replace("\\", "/")
        if not cleaned:
            continue
        deduplicated.setdefault(cleaned.lower(), cleaned)
    return tuple(deduplicated[key] for key in sorted(deduplicated))
