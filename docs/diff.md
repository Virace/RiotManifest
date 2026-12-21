# Manifest 与 WAD 差异分析

用 `diff_manifests` 在本地对比两份清单。需要进一步解释 WAD 内部的变化时，再获取目标 WAD 的目录，用 BIN 提供的路径补全条目。后两步由[独立调用示例](extractor.md)组合两个 3.0 包完成。

## `diff_manifests`

```python
from riotmanifest import Manifest, diff_manifests

base = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/"
with (
    Manifest(base + "65F094ADF9A65AD2.manifest") as old,
    Manifest(base + "BA80B75282F55531.manifest") as new,
):
    report = diff_manifests(old, new, flags="zh_CN", hash_type_mismatch_mode="loose")
    report.dump_pretty_json(".temp/manifest-diff/zh_CN.json", collapse_equal_pairs=True)
    print(report.summary)
    for file in report.changed[:5]:
        print(file.path, file.changed_fields)
```

Python 负责选择路径和组织报告。一次提交两侧文件行号，Rust 比较长度、链接、语言标记和有序分片序列。物理 Bundle 或偏移发生变化时，只要内容标识不变，文件不会仅因位置调整而标为修改。

| 参数 | 默认值 | 选择规则 |
| --- | --- | --- |
| `old_manifest`、`new_manifest` | 必填 | 已打开的 `Manifest`、路径、URL 或完整 RMAN 字节 |
| `flags`、`pattern` | `None` | 单个或多个语言标记，空集合不选任何文件（即使允许公共文件），路径正则忽略大小写 |
| `include_unflagged_when_flags` | `False` | 有语言筛选时附带公共文件 |
| `filter_source` | `"both"` | 各自筛选。设为 `"old"` 或 `"new"` 时，以指定侧的筛选结果匹配另一侧 |
| `target_files` | `None` | 单字符串是一条路径，空集合或归一化后为空时不选文件。指定时按路径比较，忽略正则、语言和过滤基准，并保留未变化项 |
| `include_unchanged` | `False` | 保留未变化的文件条目 |
| `detect_moves` | `True` | 用大小、链接和有序内容摘要从新增与删除项中推测路径变化 |
| `hash_type_mismatch_mode` | `"loose"` | 见下方算法迁移说明 |
| `overlap_warning_threshold` | `0.10` | 公共路径重叠率低于阈值时附加告警 |

16.3 与 16.4 使用不同的分片算法。默认 `loose` 跳过跨算法 ID 比较，仍比较其他属性并在 `summary.warnings` 标明跳过的数量。每个跳过的条目都有 `chunk_compare_skip_reason="hash_type_mismatch"`。有明确元数据差异时仍归 `changed`，其余归 `unverified`，默认也会返回。两组都不能据此判断正文相等。`strict` 将算法变更计入修改。缺少可验证的算法会抛出结构化错误。需要确定本地内容能否复用时，直接用目标版本执行[逐片验证](update.md)。

报告 `ManifestDiffReport` 提供 `summary`、`added`、`removed`、`changed`、`unverified`、`unchanged` 和 `moved`。计数反映实际保留的条目，完整未变数量可由 `total_common - changed_count - unverified_count` 计算。推测移动的路径仍计入新增和删除。报告只保存文件差异，不持有清单，条目没有 `section_diffs`。传入路径、URL 或字节时，函数负责关闭内部新建的清单。传入已打开的 `Manifest` 时，调用方负责关闭，可以继续复用分片缓存。

## `diff_wad_headers`

从这里开始使用仓库内的 [scripts/wad](../scripts/wad/) 示例。只需比较两个 WAD 目录时，用 league-tools 的 `old_snapshot.diff(new_snapshot, paths=...)` 即可。

显式传入 `target_wad_files` 选择目标，空列表会触发 `ValueError`。调用方在同一组 `with` 内传入已打开的旧、新清单。回填前核对清单 ID 和顺序，不匹配时在读取 Bundle 前报 `version_mismatch`。只关心少量包内路径时，可用 `inner_paths` 缩小比较范围。

`inner_paths=None` 比较全部目录组，字符串指定一项。空集合、空映射或映射中未列出的包不读目录。CLI 省略 `--target-wad` 时自动选择增删改和未核实的包，显式空目标报错。跨算法时可能读取大量目录，建议先限定目标。CLI 的 `--flags ""` 沿用取消语言筛选的约定。

未核实的包也检查目录。有目录差异时组合状态升为 `changed`，否则保留 `unverified`。读取失败记 `error`。即使省略内嵌清单，`files` 仍保留 `manifest_status`、`chunk_compare_skip_reason`、`focused_paths` 和实际比较的组数 `compared_groups`（含被隐藏的未变组）。`summary.unverified_count` 只统计组合状态仍未核实的包。

返回的 `WADHeaderDiffReport` 包含以下信息。

- `summary` 汇总各状态 WAD 数量和告警。
- `files` 为 `WADFileDiffEntry` 元组，记录 `wad_path`、`status`、`section_diffs`、`missing_focused_paths`、`warning` 和 `failures`。
- `manifest_report` 保存独立的文件差异。只有组合报告的 `manifest_dict()` 或完整 JSON 才给文件附加 `section_diffs`。组合报告用 16 位十六进制串导出 `old_manifest_id` 和 `new_manifest_id`。

每条 `WADSectionDiffEntry` 按 `path_hash` 分组，保留该哈希下的全部 `old_sections` 与 `new_sections`。签名包含条目大小、压缩大小、类型、子块数、重复标记及目录提供的 `checksum`。按多重集合比较，不受存储位置和排列顺序影响，保留两侧原序。目录签名一致不能证明正文相同。无法读取目录时，WAD 状态为 `error`，检查 `failures` 可定位读取阶段和错误码。

## `resolve_wad_diff_paths`

通过 BIN 的 `bank_units.bank_path` 把资源路径回填到对应的 `WADSectionDiffEntry.path`，返回新报告。默认只处理新增、删除、变更的 section。`include_section_statuses=[]` 不回填。没有匹配路径的条目保持 `None`。多个语言包对应同一根包时，每个版本只需读取一次根包目录。猜测的皮肤 BIN 不存在时跳过，实际读取或解码失败记录在对应 WAD 的 `failures` 中。

### BIN 数据来源模式（`bin_data_source_mode`）

- `extractor`（默认）通过 [WAD.from_source](./extractor.md) 从固定清单按需读取 BIN，不写入 WAD。
- `download_root_wad` 通过 `Manifest.download` 下载完整根包到 `root_wad_download_dir`，默认路径为 `.temp/wad-diff/roots`。默认清理本次新建的临时目录。指定 `cleanup_downloaded_root_wads=False` 可在各自独立的 `run-*` 目录内保留 `old`、`new` 两份数据。地图包默认仍按需读取，传 `download_map_root_wads=True` 才会整包下载。在异步应用中可用 `await asyncio.to_thread(resolve_wad_diff_paths, ...)` 调用同步接口。

### 路径提供器

`resolve_wad_diff_paths` 需要传入实现 `WADPathProvider` 协议（`collect_paths(wad_path: str) -> tuple[str, ...]`）的对象。

`ManifestBinPathProvider` 根据命名规则生成英雄与地图候选 BIN 路径，构造时无需传清单。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `wad_bin_paths` | `None` | 按 WAD 路径（忽略大小写）或 `"*"` 补充额外 BIN 路径 |
| `max_skin_id` | `100` | 生成英雄 `skin0.bin ~ skin{N}.bin` 的最大皮肤编号 |
| `include_champion_root_bins` | `True` | 是否包含英雄通用 BIN（`root.bin`、`{champion}.bin`） |
| `include_map_bins` | `True` | 是否包含地图通用 BIN（`common.bin`、`mapXX.bin`） |
| `global_paths` | `()` | 对所有 WAD 生效的额外候选路径 |

## WAD 内部差异与路径回填

在 `scripts/` 下运行此示例，或按[测试说明](TESTING.md#版本与包内路径)调用现有脚本。示例会访问 CDN。

```python
from riotmanifest import Manifest
from wad.path_providers import ManifestBinPathProvider
from wad.report import diff_wad_headers
from wad.resolve import resolve_wad_diff_paths

base = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/"
targets = ["DATA/FINAL/Champions/Akshan.zh_CN.wad.client"]
with (
    Manifest(base + "65F094ADF9A65AD2.manifest", expected_id=0x65F094ADF9A65AD2) as old,
    Manifest(base + "BA80B75282F55531.manifest", expected_id=0xBA80B75282F55531) as new,
    ManifestBinPathProvider(max_skin_id=0) as provider,
):
    wad_report = diff_wad_headers(old, new, target_wad_files=targets)
    resolved_report = resolve_wad_diff_paths(wad_report, old_manifest=old, new_manifest=new, path_provider=provider)
    for item in resolved_report.files:
        for section in item.section_diffs:
            print(section.status, section.path or section.path_hash)
        for failure in item.failures:
            print(failure.code, failure.stage)
```

这两份固定清单中，中文 Akshan 包有一条变化记录。`skin0.bin` 内的引用可把它还原为 `Akshan_Base_VO_events.bnk` 的完整包内路径。

## 导出 JSON

`ManifestDiffReport` 与 `WADHeaderDiffReport` 均支持直接导出格式化 JSON。

```python
# ManifestDiffReport：折叠 old_*/new_* 相同的字段
resolved_report.manifest_report.dump_pretty_json(".temp/wad-diff/manifest.json", collapse_equal_pairs=True)

# WADHeaderDiffReport：可控制内嵌 manifest_report 的输出粒度（"full" / "summary" / "none"）
resolved_report.dump_pretty_json(
    ".temp/wad-diff/wad.json",
    collapse_manifest_equal_pairs=True,
    manifest_report_mode="summary",
)
```
