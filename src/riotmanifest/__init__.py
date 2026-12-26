"""RiotManifest 的解析、文件与下载入口。文件比较与批量下载按需加载."""

from __future__ import annotations

import logging
from importlib import import_module
from typing import TYPE_CHECKING, Any

from riotmanifest.errors import ManifestError
from riotmanifest.manifest import Bundle, Chunk, File, Manifest, Part, Plan, ReadBatch, verify_chunk
from riotmanifest.reader import ChunkKey, ChunkStore, FileSource, MultiRangeSource, ReaderStats

if TYPE_CHECKING:
    from riotmanifest.diff import diff_manifests
    from riotmanifest.downloader import BundleJobFailure, DownloadBatchError, DownloadProgress

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "Bundle",
    "BundleJobFailure",
    "Chunk",
    "ChunkKey",
    "ChunkStore",
    "DownloadBatchError",
    "DownloadProgress",
    "File",
    "FileSource",
    "Manifest",
    "ManifestError",
    "MultiRangeSource",
    "Part",
    "Plan",
    "ReadBatch",
    "ReaderStats",
    "diff_manifests",
    "verify_chunk",
]


def __getattr__(name: str) -> Any:
    """仅在使用批量下载或差异报告时加载这些模块，普通查询无需异步 HTTP 依赖."""
    if name == "diff_manifests":
        module = "diff"
    elif name in {"BundleJobFailure", "DownloadBatchError", "DownloadProgress"}:
        module = "downloader"
    else:
        raise AttributeError(name)
    item = getattr(import_module(f"riotmanifest.{module}"), name)
    globals()[name] = item
    return item
