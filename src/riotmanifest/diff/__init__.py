"""文件差异分析入口，WAD 目录和 BIN 路径分析按需加载."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from riotmanifest.diff.manifest_diff import (
    ManifestDiffEntry,
    ManifestDiffReport,
    ManifestDiffSummary,
    ManifestMovedEntry,
    diff_manifests,
)

if TYPE_CHECKING:
    from riotmanifest.diff.path_providers import ManifestBinPathProvider, WADPathProvider
    from riotmanifest.diff.wad_header_diff import (
        WADFileDiffEntry,
        WADHeaderDiffReport,
        WADHeaderDiffSummary,
        WADSectionDiffEntry,
        WADSectionSignature,
        diff_wad_headers,
    )
    from riotmanifest.diff.wad_path_resolution import resolve_wad_diff_paths

_WAD_MODULES = {
    "WADPathProvider": "path_providers",
    "ManifestBinPathProvider": "path_providers",
    "WADSectionSignature": "wad_header_diff",
    "WADSectionDiffEntry": "wad_header_diff",
    "WADFileDiffEntry": "wad_header_diff",
    "WADHeaderDiffSummary": "wad_header_diff",
    "WADHeaderDiffReport": "wad_header_diff",
    "diff_wad_headers": "wad_header_diff",
    "resolve_wad_diff_paths": "wad_path_resolution",
}

__all__ = [
    "ManifestDiffSummary",
    "ManifestDiffEntry",
    "ManifestMovedEntry",
    "ManifestDiffReport",
    "diff_manifests",
    "WADPathProvider",
    "ManifestBinPathProvider",
    "WADSectionSignature",
    "WADSectionDiffEntry",
    "WADFileDiffEntry",
    "WADHeaderDiffSummary",
    "WADHeaderDiffReport",
    "diff_wad_headers",
    "resolve_wad_diff_paths",
]


def __getattr__(name: str) -> Any:
    """只在首次请求组合功能时加载对应模块，之后沿用正常模块属性查找."""
    if name not in _WAD_MODULES:
        raise AttributeError(name)
    module = import_module(f".{_WAD_MODULES[name]}", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
