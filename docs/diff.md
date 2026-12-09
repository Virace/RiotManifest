# Manifest / WAD 差异分析参考

本文件说明差异分析能力与推荐调用流程，完整参数类型与字段表见 [API.md](./API.md#4-差异分析与路径回填)。

核心入口：
- `diff_manifests` — 文件级差异
- `diff_wad_headers` — WAD 内部 section 差异
- `resolve_wad_diff_paths` — 基于 BIN 的 section 路径回填
- `WADPathProvider` / `ManifestBinPathProvider` — 候选 BIN 路径提供器

## 总体流程

按需要逐层深入：

1. `diff_manifests`：先找出哪些文件有新增、删除、变更或移动
2. `diff_wad_headers`：针对目标 WAD，定位内部哪些 section 发生了变化
3. `resolve_wad_diff_paths`：从 BIN 文件提取引用路径，把 section 的 hash 尽量还原为可读路径

如果只需要知道“哪些文件变了”，停在第一步即可。

## `diff_manifests`

源码：[src/riotmanifest/diff/manifest_diff.py](../src/riotmanifest/diff/manifest_diff.py)

比较两个 manifest 的文件级差异，返回 `ManifestDiffReport`。

### 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `old_manifest` / `new_manifest` | 必填 | `PatcherManifest` 实例或清单本地路径 / URL |
| `flags` | `None` | 按 flag 过滤（单字符串或列表，如 `"zh_CN"`） |
| `pattern` | `None` | 文件名正则过滤（忽略大小写） |
| `target_files` | `None` | 仅比较指定路径集合；非空时忽略 `pattern` / `flags` / `filter_source` |
| `include_unchanged` | `False` | 是否在报告中保留未变化文件 |
| `detect_moves` | `True` | 是否按内容摘要识别新增与删除之间的路径迁移 |
| `hash_type_mismatch_mode` | `"loose"` | 跨版本哈希算法变更时的比较策略（`loose` 跳过 chunk_id 对比避免误报，`strict` 严格比对） |
| `overlap_warning_threshold` | `0.10` | 两份清单公共路径重叠率低于此值时在 `summary.warnings` 中记录告警 |

### 返回结构 `ManifestDiffReport`

- `summary`（`ManifestDiffSummary`）：新增、删除、修改、未变化计数、路径重叠率及 `warnings`
- `added` / `removed` / `changed` / `unchanged`：`ManifestDiffEntry` 元组，包含路径、状态、`old_*`/`new_*` 对比字段、`changed_fields`；若后续做了 WAD 差异分析，对应 `section_diffs` 也会挂在条目上
- `moved`：`ManifestMovedEntry` 元组，记录内容一致但路径变化的文件（`old_path`、`new_path`、`size`、`chunk_digest`）

## `diff_wad_headers`

源码：[src/riotmanifest/diff/wad_header_diff.py](../src/riotmanifest/diff/wad_header_diff.py)

比较两个版本中同一路径 WAD 的内部 section 差异，返回 `WADHeaderDiffReport`。

使用要点：
- **必须显式传入 `target_wad_files`**，避免对全量 WAD 触发大量网络请求；不传会抛出 `ValueError`。
- 推荐直接传入上一步的 `manifest_report`，复用已解析的 manifest 上下文，无需重复加载。
- 需要聚焦少量内部文件时，可通过 `inner_paths` 限定待检查的 WAD 内部路径。

返回结果中：
- `summary`（`WADHeaderDiffSummary`）：各状态 WAD 数量汇总与告警
- `files`（`tuple[WADFileDiffEntry, ...]`）：每个目标 WAD 的 `wad_path`、`status`、`section_diffs`、`missing_focused_paths`、`warning`
- `manifest_report`：关联的 `ManifestDiffReport`

其中每条 `WADSectionDiffEntry` 记录单个 `path_hash` 的 `status`、`old_sections`、`new_sections` 以及待回填的 `path`。

## `resolve_wad_diff_paths`

源码：[src/riotmanifest/diff/wad_path_resolution.py](../src/riotmanifest/diff/wad_path_resolution.py)

解析 WAD 内的 BIN 文件（提取 `bank_units.bank_path`），将可匹配的 section `path_hash` 回填到 `WADSectionDiffEntry.path`，返回新的 `WADHeaderDiffReport`（未命中项保持 `None`）。

### BIN 数据来源模式（`bin_data_source_mode`）

- `extractor`（默认）：通过 `WADExtractor` 按需拉取目标 BIN，适合常规分散回填场景。
- `download_root_wad`：先整包下载 root WAD 再从本地解析 BIN，仅建议在需要完整落盘、离线复用且磁盘空间充足时使用。
  - 默认缓存目录为 `./.cache/wad_root_wad_bin_resolution`（可通过 `root_wad_download_dir` 自定义）；默认在回填完成后自动清理（`cleanup_downloaded_root_wads=True`）。

### 路径提供器

`resolve_wad_diff_paths` 需要传入实现 `WADPathProvider` 协议（`collect_paths(wad_path: str) -> tuple[str, ...]`）的对象。

内置默认实现 `ManifestBinPathProvider` 按命名规则生成英雄与地图候选 BIN 路径：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `wad_bin_paths` | `None` | 按 WAD 路径（忽略大小写）或 `"*"` 补充额外 BIN 路径 |
| `max_skin_id` | `100` | 生成英雄 `skin0.bin ~ skin{N}.bin` 的最大皮肤编号 |
| `include_champion_root_bins` | `True` | 是否包含英雄通用 BIN（`root.bin`、`{champion}.bin`） |
| `include_map_bins` | `True` | 是否包含地图通用 BIN（`common.bin`、`mapXX.bin`） |
| `global_paths` | `()` | 对所有 WAD 生效的额外候选路径 |

## 常用示例

### 文件级差异

```python
from riotmanifest import diff_manifests

report = diff_manifests(old_manifest, new_manifest, flags="zh_CN", pattern="wad.client")
print(report.summary)
```

### WAD 内部差异与路径回填

```python
from riotmanifest import (
    ManifestBinPathProvider,
    diff_manifests,
    diff_wad_headers,
    resolve_wad_diff_paths,
)

manifest_report = diff_manifests(old_manifest, new_manifest, flags="zh_CN", pattern="wad.client")
changed_wads = [entry.path for entry in manifest_report.changed]

wad_report = diff_wad_headers(
    manifest_report=manifest_report,
    target_wad_files=changed_wads,
)

with ManifestBinPathProvider(max_skin_id=100) as provider:
    resolved_report = resolve_wad_diff_paths(
        wad_report,
        path_provider=provider,
        bin_data_source_mode="extractor",
    )
```

## 导出 JSON

`ManifestDiffReport` 与 `WADHeaderDiffReport` 均支持直接导出格式化 JSON：

```python
# ManifestDiffReport：折叠 old_*/new_* 相同的字段
manifest_report.dump_pretty_json("out/manifest_diff.json", collapse_equal_pairs=True)

# WADHeaderDiffReport：可控制内嵌 manifest_report 的输出粒度（"full" / "summary" / "none"）
resolved_report.dump_pretty_json(
    "out/wad_diff.json",
    collapse_manifest_equal_pairs=True,
    manifest_report_mode="summary",
)
```
