"""调用方显式选择清单和目标文件，组合文件差异与独立 WAD 快照."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from os import PathLike
from pathlib import Path
from typing import Any, Literal

from league_tools import WADSectionDiff, WADSnapshot

from riotmanifest import Manifest, ManifestError, diff_manifests
from riotmanifest.diff import ManifestDiffReport

from .extract import ExtractionFailure, open_wad

WADDiffStatus = Literal["added", "removed", "changed", "unverified", "unchanged", "error"]
ManifestReportRenderMode = Literal["full", "summary", "none"]


@dataclass(frozen=True, slots=True)
class WADSectionDiffEntry(WADSectionDiff):
    """在格式库返回的完整目录组上增加应用解析出的路径."""

    path: str | None = None


@dataclass(frozen=True)
class WADFileDiffEntry:
    """单个 WAD 文件的头部差异条目."""

    wad_path: str
    status: WADDiffStatus
    section_diffs: tuple[WADSectionDiffEntry, ...]
    missing_focused_paths: tuple[str, ...]
    warning: str | None = None
    failures: tuple[ExtractionFailure, ...] = ()
    manifest_status: str | None = None
    chunk_compare_skip_reason: str | None = None
    focused_paths: tuple[str, ...] | None = None
    compared_groups: int = 0


@dataclass(frozen=True)
class WADHeaderDiffSummary:
    """WAD 头部差异汇总信息."""

    total_wads: int
    changed_count: int
    unchanged_count: int
    added_count: int
    removed_count: int
    error_count: int
    warnings: tuple[str, ...]
    unverified_count: int = 0


@dataclass(frozen=True)
class WADHeaderDiffReport:
    """WAD 头部差异分析结果."""

    summary: WADHeaderDiffSummary
    files: tuple[WADFileDiffEntry, ...]
    manifest_report: ManifestDiffReport

    old_manifest_id: int
    new_manifest_id: int

    def check_sources(self, old: Manifest, new: Manifest) -> None:
        """在读取任何 Bundle 前拒绝来自其他版本或顺序颠倒的清单."""
        for manifest, expected in ((old, self.old_manifest_id), (new, self.new_manifest_id)):
            if manifest.manifest_id != expected:
                raise ManifestError("version_mismatch", "wad_lookup", expected=expected, actual=manifest.manifest_id)

    def manifest_dict(self, *, collapse_equal_pairs: bool = False) -> dict[str, Any]:
        """仅在导出组合报告时按完整文件名附加目录组，保留原始文件报告."""
        payload = self.manifest_report.to_dict(collapse_equal_pairs=collapse_equal_pairs)
        files = {item.wad_path: item for item in self.files}
        for group in ("changed", "unverified", "unchanged", "added", "removed"):
            for entry in payload[group]:
                item = files.get(entry["path"])
                entry["section_diffs"] = None
                if item is not None:
                    entry["section_diffs"] = tuple(asdict(row) for row in item.section_diffs)
                    entry["focused_paths"] = item.focused_paths
                    entry["compared_groups"] = item.compared_groups
                    entry["missing_focused_paths"] = item.missing_focused_paths
                    entry["failures"] = tuple(asdict(error) for error in item.failures)
        return payload

    def to_dict(
        self,
        *,
        collapse_manifest_equal_pairs: bool = False,
        manifest_report_mode: ManifestReportRenderMode = "full",
    ) -> dict[str, Any]:
        """导出 WAD 报告，按需附带完整文件报告或仅附摘要."""
        payload: dict[str, Any] = {
            "summary": asdict(self.summary),
            "files": tuple(asdict(item) for item in self.files),
            "old_manifest_id": f"{self.old_manifest_id:016X}",
            "new_manifest_id": f"{self.new_manifest_id:016X}",
        }
        if manifest_report_mode == "full":
            payload["manifest_report"] = self.manifest_dict(collapse_equal_pairs=collapse_manifest_equal_pairs)
        elif manifest_report_mode == "summary":
            payload["manifest_report"] = {
                "summary": asdict(self.manifest_report.summary),
                "moved": tuple(asdict(move) for move in self.manifest_report.moved),
            }
        elif manifest_report_mode != "none":
            raise ValueError("manifest_report_mode 仅支持 full、summary 或 none")
        return payload

    def to_pretty_json(
        self,
        *,
        indent: int = 2,
        ensure_ascii: bool = False,
        collapse_manifest_equal_pairs: bool = False,
        manifest_report_mode: ManifestReportRenderMode = "full",
    ) -> str:
        """返回美化后的 JSON 文本.

        Args:
            indent: 缩进空格数。
            ensure_ascii: 是否仅输出 ASCII 字符。
            collapse_manifest_equal_pairs: 是否压缩内嵌 manifest_report 中
                `old_*` 与 `new_*` 相同字段。
            manifest_report_mode: manifest_report 输出模式；语义同 `to_dict`。

        Returns:
            JSON 字符串。
        """
        return json.dumps(
            self.to_dict(
                collapse_manifest_equal_pairs=collapse_manifest_equal_pairs,
                manifest_report_mode=manifest_report_mode,
            ),
            ensure_ascii=ensure_ascii,
            indent=indent,
            sort_keys=False,
        )

    def dump_pretty_json(
        self,
        output_path: str | PathLike[str],
        *,
        indent: int = 2,
        ensure_ascii: bool = False,
        collapse_manifest_equal_pairs: bool = False,
        manifest_report_mode: ManifestReportRenderMode = "full",
    ) -> str:
        """将报告写入本地 JSON 文件并返回写入路径.

        Args:
            output_path: 输出文件路径。
            indent: 缩进空格数。
            ensure_ascii: 是否仅输出 ASCII 字符。
            collapse_manifest_equal_pairs: 是否压缩内嵌 manifest_report 中
                `old_*` 与 `new_*` 相同字段。
            manifest_report_mode: manifest_report 输出模式；语义同 `to_dict`。

        Returns:
            标准化后的输出路径字符串。
        """
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            self.to_pretty_json(
                indent=indent,
                ensure_ascii=ensure_ascii,
                collapse_manifest_equal_pairs=collapse_manifest_equal_pairs,
                manifest_report_mode=manifest_report_mode,
            ),
            encoding="utf-8",
        )
        return str(output)


def _snapshot(manifest: Manifest, path: str) -> WADSnapshot:
    """只借用源到目录导出为止."""
    with open_wad(manifest.files[path]) as wad:
        return wad.snapshot()


def diff_wad_headers(
    old_manifest: Manifest,
    new_manifest: Manifest,
    *,
    target_wad_files: Iterable[str] = (),
    inner_paths: Mapping[str, Iterable[str]] | Iterable[str] | None = None,
    include_unchanged: bool = False,
    hash_type_mismatch_mode: Literal["loose", "strict"] = "loose",
) -> WADHeaderDiffReport:
    """限定目标后只读两侧目录，单包失败不阻断其他包."""
    targets = _normalize_paths(target_wad_files)
    if not targets:
        raise ValueError("必须显式提供 target_wad_files")
    if any(not path.lower().endswith(".wad.client") for path in targets):
        raise ValueError("目标必须是 .wad.client 路径")
    report = diff_manifests(
        old_manifest,
        new_manifest,
        target_files=targets,
        detect_moves=False,
        hash_type_mismatch_mode=hash_type_mismatch_mode,
    )
    if inner_paths is not None and not isinstance(inner_paths, Mapping):
        inner_paths = tuple(_normalize_paths(inner_paths))

    files = []
    entries = (*report.added, *report.removed, *report.changed, *report.unverified, *report.unchanged)
    for entry in sorted(entries, key=lambda row: row.path):
        path = entry.path
        if entry.status == "unchanged" and not include_unchanged:
            continue
        focus = _select_focus_inner_paths(path, inner_paths)
        evidence = WADFileDiffEntry(
            path,
            entry.status,
            (),
            (),
            manifest_status=entry.status,
            chunk_compare_skip_reason=entry.chunk_compare_skip_reason,
            focused_paths=focus,
        )
        if entry.status in ("added", "removed"):
            files.append(replace(evidence, warning="仅一侧存在该 WAD，无法双向比较。"))
            continue
        if focus == ():
            files.append(evidence)
            continue
        try:
            old = _snapshot(old_manifest, path)
            new = _snapshot(new_manifest, path)
        except ManifestError as error:
            failure = ExtractionFailure.from_error(path, None, error)
            files.append(replace(evidence, status="error", warning=f"读取 WAD 头失败（{error.code}）", failures=(failure,)))
            continue
        diff = old.diff(new, paths=focus)
        sections = tuple(
            WADSectionDiffEntry(row.path_hash, row.status, row.old_sections, row.new_sections)
            for row in diff.entries
            if include_unchanged or row.status != "unchanged"
        )
        files.append(
            replace(
                evidence,
                status="changed" if any(row.status != "unchanged" for row in sections) else entry.status,
                section_diffs=sections,
                missing_focused_paths=diff.missing_paths,
                compared_groups=len(diff.entries),
            )
        )

    counts = Counter(item.status for item in files)
    summary = WADHeaderDiffSummary(
        len(files),
        counts["changed"],
        counts["unchanged"],
        counts["added"],
        counts["removed"],
        counts["error"],
        report.summary.warnings,
        unverified_count=counts["unverified"],
    )
    return WADHeaderDiffReport(summary, tuple(files), report, old_manifest.manifest_id, new_manifest.manifest_id)


def _select_focus_inner_paths(
    wad_path: str,
    inner_paths: Mapping[str, Iterable[str]] | Iterable[str] | None,
) -> tuple[str, ...] | None:
    """取当前 WAD 的聚焦路径，支持统一列表及按 WAD 分组输入."""
    if inner_paths is None:
        return None
    if isinstance(inner_paths, Mapping):
        lowered_target = wad_path.lower()
        for mapping_key, values in inner_paths.items():
            if not isinstance(mapping_key, str):
                continue
            if mapping_key.lower() != lowered_target:
                continue
            return tuple(_normalize_paths(values))
        return tuple()
    return tuple(_normalize_paths(inner_paths))


def _normalize_paths(paths: Iterable[str]) -> list[str]:
    """按大小写无关的路径去重，保留首个请求的原始拼写."""
    normalized: list[str] = []
    seen: set[str] = set()
    for path in (paths,) if isinstance(paths, str) else paths:
        if not isinstance(path, str):
            continue
        cleaned = path.strip()
        if not cleaned:
            continue
        lowered = cleaned.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        normalized.append(cleaned)
    return normalized
