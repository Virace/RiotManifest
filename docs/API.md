# RiotManifest API 参考

[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue)](https://www.python.org/)

本文档列出 `riotmanifest` 所有公开类、函数、数据模型与异常的完整签名、参数、返回值与字段说明，按模块分组，便于快速查阅。

除 `EdgeSelector`（需 `from riotmanifest.edge import EdgeSelector`）外，下文所有公开符号均可直接从包根导入：`from riotmanifest import ...`。

## 模块索引

| 模块 | 主要公开符号 | 专题指南 |
|---|---|---|
| [Manifest 解析与下载](#1-manifest-解析与下载) | `PatcherManifest`、`PatcherFile`、`PatcherChunk`、`PatcherBundle`、`DownloadProgress`、`ChunkDownloadResult` | [manifest.md](./manifest.md) |
| [增量更新与状态存档](#2-增量更新与状态存档) | `ManifestUpdater`、`SyncTarget`、`sync_many`、`SyncMode`、`FileAction`、`UpdateResult`、`ManifestArchive`、`InstalledState` | [update.md](./update.md) |
| [WAD 按需提取](#3-wad-按需提取) | `WADExtractor` | [extractor.md](./extractor.md) |
| [差异分析与路径回填](#4-差异分析与路径回填) | `diff_manifests`、`diff_wad_headers`、`resolve_wad_diff_paths`、`WADPathProvider`、`ManifestBinPathProvider`、差异报告模型 | [diff.md](./diff.md) |
| [LoL 清单解析与检查](#5-lol-清单解析与检查) | `LeagueManifestResolver`、`LeagueManifestInspector`、版本与清单引用模型 | [game.md](./game.md) |
| [边缘 IP 优选（可选）](#6-边缘-ip-优选可选) | `riotmanifest.edge.EdgeSelector`（需 `pip install riotmanifest[edge]`） | [edge.md](./edge.md) |
| [异常与错误类型](#7-异常与错误类型) | `DownloadError`、`DownloadBatchError`、`BundleJobFailure`、`DecompressError`、`HttpClientError`、`LeagueManifestError` 等 | — |
| [底层工具](#8-底层工具) | `BinaryParser` | — |
| [已弃用兼容接口](#9-已弃用兼容接口计划-v300-移除) | `RiotGameData`、`LiveManifestPair`、`RiotGameDataError` 等 | [game.md](./game.md) |

---

## 1. Manifest 解析与下载

详细下载策略、日志级别与调优说明见 [docs/manifest.md](./manifest.md)。

### `PatcherManifest`

解析本地或远程 RMAN（2.0 / 2.1）清单，并负责并发下载调度。

```python
PatcherManifest(
    file: str | PathLike[str] | None,
    path: str | PathLike[str],
    bundle_url: str = "https://lol.dyn.riotcdn.net/channels/public/bundles/",
    concurrency_limit: int = 16,
    max_retries: int = 5,
    *,
    gap_tolerance: int | None = None,
    max_ranges_per_request: int | None = None,
    full_bundle_threshold: float | None = None,
    bundle_urls: Sequence[str] | None = None,
    resolver: AbstractResolver | None = None,
)
```

| 参数 | 类型 / 默认值 | 说明 |
|---|---|---|
| `file` | `StrPath \| None` | 本地 manifest 路径或远程 URL；为空或无效时抛 `ValueError` |
| `path` | `StrPath` | 下载输出根目录（仅解析清单或配合 `WADExtractor` 时可传 `""`） |
| `bundle_url` | `str` | bundle 基础地址 |
| `concurrency_limit` | `int = 16` | 默认 bundle 级并发 worker 数 |
| `max_retries` | `int = 5` | 单个 bundle 作业最大重试次数（下限 1） |
| `gap_tolerance` | `int \| None = None` | Range 合并容忍间隔字节数；`None` 取 `32 * 1024` |
| `max_ranges_per_request` | `int \| None = None` | 单次 multipart 请求最多合并的 Range 段数；`None` 取 `30` |
| `full_bundle_threshold` | `float \| None = None` | 整包 GET 阈值（需下字节占 bundle 总大小比例）；`None` 禁用，建议启用值 `SUGGESTED_FULL_BUNDLE_THRESHOLD`（`0.7`） |
| `bundle_urls` | `Sequence[str] \| None = None` | 等价镜像 bundle 基础地址列表；作业按 `bundle_id` 分摊，重试自动切换域名 |
| `resolver` | `AbstractResolver \| None = None` | 自定义 aiohttp DNS 解析器（如 `EdgeSelector.resolver`）；`None` 走系统 DNS |

**主要实例属性**：
- `files: dict[str, PatcherFile]` — 按相对路径索引的文件表
- `bundles: list[PatcherBundle]` — bundle 列表
- `chunks: dict[int, PatcherChunk]` — 按 `chunk_id` 索引的 chunk 表
- `flags: dict[int, str]` — flag ID 到名称映射
- `manifest_id: int` — RMAN 头部清单 ID（uint64）
- `raw_bytes: bytes | None` — 原始清单字节
- `bundle_url: str` / `bundle_urls: list[str]` — 生效的 bundle 地址

**公开方法**：

| 方法签名 | 返回值 | 说明 |
|---|---|---|
| `filter_files(pattern: str \| None = None, flag: str \| list[str] \| None = None)` | `Iterable[PatcherFile]` | 按文件名正则（忽略大小写）和/或 flag 筛选文件；都不传时返回全部文件 |
| `async download_files_concurrently(files: list[PatcherFile], concurrency_limit: int \| None = None, raise_on_error: bool = True, progress_callback: ProgressCallback \| None = None, progress_interval_seconds: float \| None = 1.0)` | `tuple[bool, ...]` | 无状态并发下载文件，返回与 `files` 等长的成功标志元组；`raise_on_error=True` 时有失败则抛 `DownloadBatchError` |
| `file_output(file: PatcherFile)` | `str` | 返回 `file` 在输出目录中的目标路径 |
| `is_complete_file(file: PatcherFile, output: StrPath)` *(staticmethod)* | `bool` | 按本地文件存在且大小相等快速判定是否完整 |
| `preallocate_file(file: PatcherFile)` | `None` | 在 staging 临时文件上预分配目标大小 |
| `validate_chunk_hash(chunk_data: bytes, chunk_id: int, hash_type: int)` | `None` | 校验解压后 chunk 哈希与 `chunk_id` 是否一致 |

---

### `PatcherFile`

表示 manifest 中的单个文件条目。

**属性**：
- `name: str` — 文件相对路径
- `size: int` — 文件字节大小
- `link: str` — 符号链接目标（空字符串表示普通文件）
- `flags: list[str] | None` — 语言/标签列表
- `chunks: list[PatcherChunk]` — 组成该文件的 chunk 列表
- `manifest: PatcherManifest` — 所属清单
- `chunk_hash_types: dict[int, int]` — `chunk_id -> hash_type` 映射

**公开方法**：

| 方法签名 | 返回值 | 说明 |
|---|---|---|
| `hexdigest()` | `str` | 基于 `chunks` 的 `chunk_id` 列表计算的 SHA-1 摘要（非文件字节哈希），用于下载前快速判同 |
| `langs_predicate(langs: bool \| str)` *(staticmethod)* | `Callable[[PatcherFile], bool]` | 构造语言过滤谓词：`False` 仅保留非语言文件，`True` 保留全部，字符串按语言匹配 |
| `async download_file(path: StrPath, concurrency_limit: int \| None = None, progress_callback: ProgressCallback \| None = None, progress_interval_seconds: float \| None = 1.0)` | `bool` | 更新 `manifest.path` 并通过全局调度器下载当前文件 |
| `download_chunk(chunk: PatcherChunk)` | `bytes` | 同步下载、解压并校验单个 chunk（带实例级内存缓存） |
| `download_chunks(chunks: list[PatcherChunk])` | `bytes` | 同步依次下载并拼接多个 chunk |

---

### `PatcherChunk` / `PatcherBundle`

- **`PatcherChunk(chunk_id: int, bundle: PatcherBundle, offset: int, size: int, target_size: int)`**
  - 属性：`chunk_id`、`bundle`、`offset`（bundle 内偏移）、`size`（压缩大小）、`target_size`（解压后大小）。可哈希（按 `chunk_id`）。
- **`PatcherBundle(bundle_id: int)`**
  - 属性：`bundle_id: int`、`chunks: list[PatcherChunk]`。
  - 方法：`add_chunk(chunk_id: int, size: int, target_size: int) -> None`。

---

### `DownloadProgress` / `ChunkDownloadResult`

```python
ProgressCallback = Callable[[DownloadProgress], Awaitable[None] | None]
```

**`DownloadProgress`**（`frozen=True` dataclass）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `phase` | `str` | 阶段名：下载层为 `start` / `tick` / `bundle_completed` / `bundle_failed` / `completed` / `failed`；`ManifestUpdater` 额外产生 `verify` / `plan_ready` / `finalize` / `sync_completed` / `sync_failed` |
| `total_jobs` | `int` | 当前阶段总作业数（下载阶段为 bundle 数，`verify` 阶段为文件数） |
| `finished_jobs` | `int` | 已完成作业数 |
| `succeeded_jobs` | `int` | 成功作业数 |
| `failed_jobs` | `int` | 失败作业数 |
| `total_bytes` | `int` | 总字节数（下载阶段为压缩域字节，`verify` 阶段为解压域字节） |
| `finished_bytes` | `int` | 已完成字节数 |
| `progress` | `float` | 完成比例，范围 `0.0 ~ 1.0` |
| `elapsed_seconds` | `float` | 阶段已耗时（秒） |
| `average_speed_bytes_per_sec` | `float` | 平均速率（字节/秒） |
| `bundle_id` | `int \| None = None` | 关联单个 bundle 的事件时携带对应 `bundle_id` |

**`ChunkDownloadResult`**（dataclass，供底层按 chunk 下载接口返回）：
- `failed_paths: set[str]` — 关联失败作业的文件相对路径集合
- `failures: list[BundleJobFailure]` — bundle 维度失败详情

---

## 2. 增量更新与状态存档

详细同步语义、进度事件流与 `.rman/` 状态格式见 [docs/update.md](./update.md)。

### `ManifestUpdater`

基于新旧清单 diff 与本地 chunk 校验的增量更新编排器。

```python
ManifestUpdater(
    manifest: PatcherManifest,
    old_manifest: PatcherManifest | str | PathLike[str] | None = None,
    *,
    archive: bool = True,
)
```

| 参数 | 类型 / 默认值 | 说明 |
|---|---|---|
| `manifest` | `PatcherManifest` | 目标（新）清单，其 `path` 即输出根目录 |
| `old_manifest` | `ManifestInput \| None = None` | 显式旧清单；`None` 时从 `<output>/.rman/installed.json` 自动加载 |
| `archive` | `bool = True` | 是否读写 `.rman/` 本地状态与清单存档；`False` 时完全无状态且不做受管跳过/移动/删除 |

**公开方法**：

```python
async def sync(
    self,
    files: Iterable[PatcherFile] | None = None,
    *,
    mode: SyncMode = SyncMode.AUTO,
    remove_deleted: bool = True,
    concurrency_limit: int | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_interval_seconds: float | None = 1.0,
) -> UpdateResult
```

- `files`：目标文件列表；`None` 表示清单全部文件。
- `mode`：同步模式，见 [`SyncMode`](#syncmode--fileaction)。
- `remove_deleted`：是否清理旧状态受管、但新清单不再需要的文件（含移动后的旧路径）。
- **错误处理**：部分下载失败**不抛异常**，失败路径记入 `UpdateResult.failed`，bundle 失败原因记入 `UpdateResult.failures`，且本次不执行清理、不更新 `installed.json`。

---

### `SyncTarget` / `sync_many`

多清单联合同步入口：合并为一个下载 worker 池和一条按字节加权的进度流，同时各清单保持独立输出目录与 `.rman/` 存档语义。

```python
@dataclass(slots=True)
class SyncTarget:
    manifest: PatcherManifest
    files: Iterable[PatcherFile] | None = None
    old_manifest: PatcherManifest | str | PathLike[str] | None = None
    archive: bool = True

async def sync_many(
    targets: Sequence[SyncTarget],
    *,
    mode: SyncMode = SyncMode.AUTO,
    remove_deleted: bool = True,
    concurrency_limit: int | None = None,
    progress_callback: ProgressCallback | None = None,
    progress_interval_seconds: float | None = 1.0,
) -> list[UpdateResult]
```

- 返回与 `targets` 顺序一一对应的 `list[UpdateResult]`；不同清单不可共用同一输出目录。
- `concurrency_limit` 为全局并发上限，缺省取各清单 `concurrency_limit` 的最大值。

---

### `SyncMode` / `FileAction`

**`SyncMode(Enum)`**：
- `AUTO = "auto"` — 默认；记录在案且未变化的文件快速跳过，其余逐 chunk 验证补洞
- `REPAIR = "repair"` — 跳过快速放行，对全部目标逐 chunk 验证并修复缺口
- `VERIFY_ONLY = "verify_only"` — 仅验证并统计缺失字节，不下载、不写盘、不改存档
- `FORCE_FULL = "force_full"` — 跳过全部验证，强制全量重下

**`FileAction(Enum)`**：
- `SKIP = "skip"`、`PATCH = "patch"`、`NEW = "new"`、`MOVE = "move"`、`REMOVE = "remove"`

---

### `UpdateResult`

| 字段 | 类型 | 说明 |
|---|---|---|
| `actions` | `dict[str, FileAction]` | 计划阶段为各路径分配的动作（含 `REMOVE`） |
| `downloaded_bytes` | `int` | 通过网络补洞写入的解压域字节数 |
| `reused_bytes` | `int` | 本地校验命中或 `MOVE` 复用的解压域字节数 |
| `missing_bytes` | `int` | 未补齐的解压域字节数（`VERIFY_ONLY` 缺失量或失败文件缺口） |
| `removed` | `list[str]` | 本次实际删除的旧文件路径 |
| `failed` | `list[str]` | 下载失败的文件路径列表（原磁盘文件保持不变） |
| `failures` | `list[BundleJobFailure]` | bundle 维度失败详情 |
| `verify_only` | `bool` | 是否为 `VERIFY_ONLY` 运行 |
| `committed_files` | `list[str]` | 本次实际经 staging 原子提交到目标路径的文件清单（不含完全命中跳写的 `PATCH`、`REMOVE` 及失败文件） |

---

### `ManifestArchive` / `InstalledState`

管理 `<output>/.rman/installed.json` 与 `<output>/.rman/manifests/` 存档（仅保留当前与上一份清单）。

```python
@dataclass(slots=True)
class InstalledState:
    schema: int
    manifest_id: str
    manifest_file: str
    source: str
    updated_at: str
    files: list[str] = field(default_factory=list)

class ManifestArchive:
    def __init__(self, output_dir: str | PathLike[str])
```

| 成员 | 类型 / 返回值 | 说明 |
|---|---|---|
| `installed_file` *(property)* | `Path` | `<output>/.rman/installed.json` 路径 |
| `load_installed()` | `InstalledState \| None` | 读取当前安装状态；文件缺失或格式无效返回 `None` |
| `installed_manifest_path()` | `Path \| None` | 返回当前存档清单文件路径；不存在时返回 `None` |
| `save(manifest_id: int, raw: bytes, source: str, files: Iterable[str] = ())` | `None` | 保存清单原文并原子更新 `installed.json`（`files` 含非法路径时抛 `ValueError`） |

---

## 3. WAD 按需提取

适用场景与预取/缓存行为说明见 [docs/extractor.md](./extractor.md)。

### `WADExtractor`

直接基于 `PatcherManifest` 按 Range 读取 WAD 头部和目标 section，无需下载完整 WAD。支持上下文管理器（`with WADExtractor(...) as ex:`）。

```python
WADExtractor(
    manifest: PatcherManifest,
    bundle_url: str | None = None,
    cache_max_bytes: int = 128 * 1024 * 1024,
    cache_max_entries: int = 512,
    retry_limit: int = 5,
    prefetch_chunk_concurrency: int = 16,
    recommended_max_targets_per_wad: int = 120,
)
```

| 参数 | 类型 / 默认值 | 说明 |
|---|---|---|
| `manifest` | `PatcherManifest` | 已解析清单实例；类型不符抛 `TypeError` |
| `bundle_url` | `str \| None = None` | 覆盖 manifest 默认 bundle URL |
| `cache_max_bytes` | `int = 128 MiB` | chunk 解压缓存最大字节数，`0` 禁用缓存 |
| `cache_max_entries` | `int = 512` | chunk 缓存最大条目数，`0` 禁用缓存 |
| `retry_limit` | `int = 5` | 单个 chunk 下载重试次数 |
| `prefetch_chunk_concurrency` | `int = 16` | 批量预取并发线程数，`<= 1` 时串行 |
| `recommended_max_targets_per_wad` | `int = 120` | 单 WAD 目标数超过此值时跳过并发预取 |

**公开方法**：

| 方法签名 | 返回值 | 说明 |
|---|---|---|
| `extract_files(wad_file_paths: dict[str, list[str]])` | `dict[str, dict[str, bytes \| None]]` | 批量提取多个 WAD 内的指定文件并返回字节；未找到或失败项映射为 `None` |
| `extract_files_to_disk(wad_file_paths: dict[str, list[str]], output_dir: str)` | `dict[str, dict[str, str \| None]]` | 同上，直接写入 `<output_dir>/<wad文件名>/<内部路径>` 并返回文件路径；失败项为 `None` |
| `get_wad_header(wad_file: PatcherFile)` | `WAD` | 解析并返回 `league_tools` 的 WAD 头对象 |
| `clear_cache()` / `close()` | `None` | 清空 chunk 解压缓存 |
| `cache_stats()` | `dict[str, int]` | 返回缓存命中/容量统计字典 |

---

## 4. 差异分析与路径回填

完整使用流程与选型建议见 [docs/diff.md](./diff.md)。

### `diff_manifests`

比较两个清单的文件级差异。

```python
def diff_manifests(
    old_manifest: PatcherManifest | str | PathLike[str],
    new_manifest: PatcherManifest | str | PathLike[str],
    *,
    pattern: str | None = None,
    flags: str | Iterable[str] | None = None,
    target_files: Iterable[str] | None = None,
    include_unflagged_when_flags: bool = False,
    include_unchanged: bool = False,
    detect_moves: bool = True,
    filter_source: Literal["both", "old", "new"] = "both",
    hash_type_mismatch_mode: Literal["loose", "strict"] = "loose",
    overlap_warning_threshold: float = 0.10,
) -> ManifestDiffReport
```

| 参数 | 说明 |
|---|---|
| `old_manifest` / `new_manifest` | `PatcherManifest` 实例或清单本地路径 / URL |
| `pattern` | 文件名正则过滤（忽略大小写） |
| `flags` | 按 flag 过滤（单字符串或字符串集合） |
| `target_files` | 仅对比指定路径集合（忽略大小写）；非空时忽略 `pattern`、`flags`、`filter_source`，且强制包含未变化条目 |
| `include_unflagged_when_flags` | 启用 `flags` 过滤时是否同时保留无 flag 文件 |
| `include_unchanged` | 是否在报告 `unchanged` 中保留未变化文件 |
| `detect_moves` | 是否根据内容摘要推测新增/删除之间的路径迁移（`moved`） |
| `filter_source` | 过滤基准来源：`both`（双侧各自过滤）、`old`（按旧清单筛选结果查新清单）、`new`（反向） |
| `hash_type_mismatch_mode` | `chunk_hash_types` 不一致时策略：`loose`（跳过 chunk_id 对比避免哈希算法迁移误报）、`strict`（严格对比） |
| `overlap_warning_threshold` | 公共路径重叠率低于此值时在 `summary.warnings` 追加告警 |

---

### `diff_wad_headers`

比较两个版本中指定 WAD 文件的内部 section 差异。**必须显式传入 `target_wad_files`**，否则抛 `ValueError`。

```python
def diff_wad_headers(
    old_manifest: PatcherManifest | str | PathLike[str] | None = None,
    new_manifest: PatcherManifest | str | PathLike[str] | None = None,
    *,
    manifest_report: ManifestDiffReport | None = None,
    flags: str | Iterable[str] | None = None,
    target_wad_files: Iterable[str] | None = None,
    inner_paths: Mapping[str, Iterable[str]] | Iterable[str] | None = None,
    include_unflagged_when_flags: bool = False,
    include_unchanged: bool = False,
    filter_source: Literal["both", "old", "new"] = "both",
    hash_type_mismatch_mode: Literal["loose", "strict"] = "loose",
    overlap_warning_threshold: float = 0.10,
) -> WADHeaderDiffReport
```

| 关键参数 | 说明 |
|---|---|
| `manifest_report` | 可选；传入上一步 `diff_manifests` 的结果可复用 manifest 上下文并避免重复比对 |
| `target_wad_files` | **必填**，要检查的 `.wad.client` 路径列表（忽略大小写） |
| `inner_paths` | 可选内部路径聚焦过滤（全局路径列表或 `{wad_path: paths}` 映射） |
| `include_unchanged` | 是否保留未变化 WAD 以及未变化 section |

---

### `resolve_wad_diff_paths`

从 BIN 的 `bank_units.bank_path` 提取路径，尽可能回填 `WADSectionDiffEntry.path`（返回新 `WADHeaderDiffReport`，并同步挂入内嵌 `manifest_report`）。

```python
def resolve_wad_diff_paths(
    wad_report: WADHeaderDiffReport,
    *,
    path_provider: WADPathProvider,
    old_manifest: PatcherManifest | str | PathLike[str] | None = None,
    new_manifest: PatcherManifest | str | PathLike[str] | None = None,
    include_section_statuses: Iterable[Literal["added", "removed", "changed", "unchanged"]] | None = None,
    bin_data_source_mode: Literal["extractor", "download_root_wad"] = "extractor",
    root_wad_download_dir: str | PathLike[str] | None = None,
    cleanup_downloaded_root_wads: bool = True,
    download_map_root_wads: bool = False,
    root_wad_download_concurrency_limit: int | None = None,
) -> WADHeaderDiffReport
```

| 关键参数 | 说明 |
|---|---|
| `path_provider` | 实现 `WADPathProvider` 协议的候选 BIN 路径提供器（常用 `ManifestBinPathProvider`） |
| `include_section_statuses` | 仅回填指定状态的 section；默认处理 `added` / `removed` / `changed` |
| `bin_data_source_mode` | `extractor`（默认，按需提取）或 `download_root_wad`（先整包下载 root WAD 到本地再解析） |
| `root_wad_download_dir` | `download_root_wad` 模式的缓存目录，默认 `./.cache/wad_root_wad_bin_resolution` |
| `cleanup_downloaded_root_wads` | 回填结束后是否清理临时下载的 root WAD（默认 `True`） |
| `download_map_root_wads` | `download_root_wad` 模式下地图 WAD 是否也整包下载（默认 `False`） |

---

### `WADPathProvider` / `ManifestBinPathProvider`

```python
@runtime_checkable
class WADPathProvider(Protocol):
    def collect_paths(self, wad_path: str) -> tuple[str, ...]: ...

class ManifestBinPathProvider:
    def __init__(
        self,
        manifest: PatcherManifest | None = None,
        wad_bin_paths: Mapping[str, Iterable[str]] | None = None,
        *,
        max_skin_id: int = 100,
        include_champion_root_bins: bool = True,
        include_map_bins: bool = True,
        global_paths: Iterable[str] = (),
    )
```

- `ManifestBinPathProvider` 按命名规则生成英雄皮肤/根 BIN 与地图通用 BIN 路径；支持上下文管理器与 `close()`。
- `wad_bin_paths` 支持按 WAD 路径（忽略大小写）或 `"*"` 追加额外候选路径。

---

### 差异分析数据模型

所有模型均为 `frozen=True` dataclass：

| 模型 | 核心字段与方法 |
|---|---|
| `ManifestDiffSummary` | `total_old`, `total_new`, `total_common`, `added_count`, `removed_count`, `changed_count`, `unchanged_count`, `overlap_ratio_old`, `overlap_ratio_new`, `warnings: tuple[str, ...]` |
| `ManifestDiffEntry` | `path`, `status` (`added`/`removed`/`changed`/`unchanged`), `old_size`, `new_size`, `old_flags`, `new_flags`, `old_link`, `new_link`, `old_chunk_digest`, `new_chunk_digest`, `changed_fields`, `section_diffs: tuple[WADSectionDiffEntry, ...] \| None` |
| `ManifestMovedEntry` | `old_path`, `new_path`, `size`, `chunk_digest` |
| `ManifestDiffReport` | 字段：`summary`, `added`, `removed`, `changed`, `unchanged`, `moved`<br>方法：`to_dict(*, collapse_equal_pairs=False)`、`to_pretty_json(*, indent=2, ensure_ascii=False, collapse_equal_pairs=False)`、`dump_pretty_json(output_path, ...)` |
| `WADSectionSignature` | `path_hash`, `size`, `compressed_size`, `section_type`, `subchunk_count`, `duplicate`, `sha256: int \| None`<br>方法：`from_section(section)`、`sort_key()` |
| `WADSectionDiffEntry` | `path_hash`, `status`, `old_sections`, `new_sections`, `path: str \| None`（由 `resolve_wad_diff_paths` 回填） |
| `WADFileDiffEntry` | `wad_path`, `status` (`added`/`removed`/`changed`/`unchanged`/`error`), `section_diffs`, `missing_focused_paths`, `warning: str \| None` |
| `WADHeaderDiffSummary` | `total_wads`, `changed_count`, `unchanged_count`, `added_count`, `removed_count`, `error_count`, `warnings: tuple[str, ...]` |
| `WADHeaderDiffReport` | 字段：`summary`, `files`, `manifest_report`<br>方法：`to_dict(*, collapse_manifest_equal_pairs=False, manifest_report_mode="full")`、`to_pretty_json(...)`、`dump_pretty_json(output_path, ...)`（`manifest_report_mode` 支持 `"full"` / `"summary"` / `"none"`） |

---

## 5. LoL 清单解析与检查

区域命名、数据源边界与匹配规则说明见 [docs/game.md](./game.md)。

### `LeagueManifestResolver`

从 Riot 官方接口拉取指定 LoL 区域的当前 LCU 与 GAME 清单并按规则配对。构造无需参数：`LeagueManifestResolver()`。

| 方法签名 | 返回值 | 说明 |
|---|---|---|
| `available_regions()` | `list[str]` | 返回当前官方配置中可用的规范化区域名列表（如 `EUW`、`PBE`、`KR`） |
| `get_lcu_manifest(region: str = "EUW")` | `ManifestRef` | 返回指定区域当前 LCU 清单引用（此时 `version` 为 `None`） |
| `list_game_candidates(region: str = "EUW")` | `list[ManifestRef]` | 返回指定区域当前滚动窗口内的 GAME 候选清单列表 |
| `resolve_manifest_pair(region: str = "EUW", *, match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION, version_display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION)` | `ResolvedManifestPair` | 解析并匹配一对 LCU / GAME 清单（主入口） |
| `resolve_version(region: str = "EUW", *, match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION, display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION)` | `ResolvedVersion` | 仅获取该区域的统一版本对象 |
| `build_lcu_extractor(region: str = "EUW", *, manifest_path: StrPath = "", **extractor_kwargs)` | `WADExtractor` | 基于当前 LCU 清单构造 `WADExtractor` |
| `build_game_extractor(region: str = "EUW", *, manifest_path: StrPath = "", match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION, **extractor_kwargs)` | `WADExtractor` | 基于当前匹配到的 GAME 清单构造 `WADExtractor` |
| `load_lcu_data()` / `load_game_data(regions: list[str] \| None = None)` / `available_game_regions()` | `None` / `list[str]` | 手动加载或查询内部缓存（常规调用会自动按需加载） |

---

### `LeagueManifestInspector`

基于清单文件本身识别类型（`lcu` / `game` / `unknown`）与版本，不依赖当前 live 配置。构造无需参数：`LeagueManifestInspector()`。

| 方法签名 | 返回值 | 说明 |
|---|---|---|
| `inspect_manifest(source: StrPath)` | `ManifestRef` | 识别单个本地或远程清单的类型与版本 |
| `inspect_pair(first: StrPath, second: StrPath, *, match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION, version_display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION)` | `ResolvedManifestPair` | 输入任意顺序的两个清单，自动区分 LCU/GAME 并按规则配对 |
| `inspect_manifests(*sources: StrPath, match_mode=..., version_display_mode=...)` | `ManifestRef \| ResolvedManifestPair` | 传 1 个输入调 `inspect_manifest`，传 2 个输入调 `inspect_pair`，其他数量抛 `ValueError` |

---

### 版本与清单数据模型

- **`VersionMatchMode(str, Enum)`**：
  - `STRICT = "strict"` — 要求 `normalized_build` 完全一致
  - `IGNORE_REVISION = "ignore_revision"` — 默认；同补丁内选不高于 LCU build 的最大 GAME 候选
  - `PATCH_LATEST = "patch_latest"` — 同补丁内直接选最新 GAME 候选
- **`VersionDisplayMode(str, Enum)`**：
  - `IGNORE_REVISION = "ignore_revision"`（仅补丁号如 `16.5`）、`LCU = "lcu"`（四段点分如 `16.5.751.8496`）、`GAME = "game"`（三段紧凑如 `16.5.7511533`）
- **`VersionInfo`**（`frozen=True`）：
  - 字段：`normalized_build: str`, `patch_version: str`, `metadata_version: str | None`, `exe_version: str | None`
  - 属性：`compact_version`, `dotted_version`, `display_version`
- **`ManifestRef`**（`frozen=True`）：
  - 字段：`artifact_group: str`（`"lcu"` / `"game"` / `"unknown"`）, `region: str`, `source: str`, `url: str`, `manifest_id: str`, `version: VersionInfo | None`
- **`ResolvedVersion`**（`frozen=True`）：
  - 字段：`lcu: VersionInfo`, `game: VersionInfo`, `display_mode: VersionDisplayMode`
  - 属性/方法：`patch_version`, `value`, `with_display_mode(display_mode) -> ResolvedVersion`, `__str__()`
- **`ResolvedManifestPair`**（`frozen=True`）：
  - 字段：`region: str`, `version: ResolvedVersion`, `lcu: ManifestRef`, `game: ManifestRef`, `match_mode: VersionMatchMode`, `is_exact_match: bool`, `match_reason: str`, `candidate_count: int`

---

## 6. 边缘 IP 优选（可选）

位于独立子模块 `riotmanifest.edge`（不在包根导出），需安装可选依赖 `pip install riotmanifest[edge]`。详见 [docs/edge.md](./edge.md)。

### `EdgeSelector`

异步上下文管理器（`async with EdgeSelector.for_manifest(manifest) as selector:`），通过多源 DNS 发现候选边缘 IP 并做真实 Range 探测，提供可注入 `PatcherManifest(resolver=...)` 的轮转解析器。

```python
EdgeSelector(
    hostnames: Sequence[str],
    probe_url: str,
    *,
    winners: int = 3,
    refresh_interval: float = 60.0,
    probe_range_bytes: int = 1024 * 1024,
    dns_servers: Sequence[str] = ("223.5.5.5", "119.29.29.29", "1.1.1.1"),
    doh_url: str = "https://223.5.5.5/dns-query",
    probe_timeout: float = 10.0,
)
```

| 成员 | 返回值 | 说明 |
|---|---|---|
| `EdgeSelector.for_manifest(manifest: PatcherManifest, **kwargs)` *(classmethod)* | `EdgeSelector` | 自动从 `manifest` 提取 bundle 域名并挑选探测样本（无有效 bundle 时抛 `ValueError`） |
| `selector.resolver` *(property)* | `AbstractResolver` | 传给 `PatcherManifest(resolver=...)`；节点池为空或非受管域名自动回退系统 DNS |
| `async with selector:` | `EdgeSelector` | 进入时校验 `dnspython`（缺失抛 `RuntimeError`）、执行首轮探测并启动周期刷新；退出时停止刷新并释放资源 |

---

## 7. 异常与错误类型

| 异常 / 结构 | 继承关系 | 触发场景与属性 |
|---|---|---|
| `DownloadError` | `Exception` | HTTP 下载失败、chunk 长度不匹配等下载异常 |
| `DownloadBatchError` | `DownloadError` | `download_files_concurrently(..., raise_on_error=True)` 存在失败 bundle 时抛出；含 `failures: list[BundleJobFailure]` |
| `BundleJobFailure` | dataclass | 字段：`bundle_id: int`, `error: Exception`（底层原因保留在 `error.__cause__`） |
| `DecompressError` | `Exception` | zstd 解压失败或解压后长度不匹配 |
| `HttpClientError` | `Exception` | 底层同步 HTTP 请求失败、状态码 `>= 400` 或 JSON 解析失败 |
| `LeagueManifestError` | `Exception` | `riotmanifest.game` 模块异常基类 |
| `RegionConfigNotFoundError` | `LeagueManifestError` | 指定 `region` 无可用配置或缺少 GAME `version-set` |
| `LcuVersionUnavailableError` | `LeagueManifestError` | 无法从 LCU manifest 提取精确版本号 |
| `ConsistentGameManifestNotFoundError` | `LeagueManifestError` | 找不到满足 `match_mode` 规则的 GAME 清单 |
| `ManifestInspectionError` | `LeagueManifestError` | 清单同时命中 LCU/GAME 冲突特征，或 `inspect_pair` 输入无法组成一对 |

---

## 8. 底层工具

### `BinaryParser`

简易二进制流读取器，供解析 RMAN 或自定义二进制结构使用。

```python
BinaryParser(f: BinaryIO)
```

- 方法：`tell() -> int`、`seek(position: int)`、`skip(amount: int)`、`rewind(amount: int)`、`unpack(fmt: str) -> tuple`、`raw(length: int) -> bytes`、`unpack_string() -> str`（读取 `<L` 长度前缀 UTF-8 字符串）。

---

## 9. 已弃用兼容接口（计划 `v3.0.0` 移除）

以下符号仍从包根导出以兼容 2.x 旧代码，新代码请使用对应替代项：

| 已弃用符号 | 替代项 | 说明 |
|---|---|---|
| `RiotGameData` | `LeagueManifestResolver` | 实例化发出 `FutureWarning` |
| `LiveManifestPair` | `ResolvedManifestPair` | 类型别名 |
| `RiotGameDataError` | `LeagueManifestError` | 异常别名 |
| `PatchlineConfigNotFoundError` | `RegionConfigNotFoundError` | 异常别名 |
| `LiveConfigNotFoundError` | `RegionConfigNotFoundError` | 异常别名 |
| `LeagueManifestResolver.available_lcu_regions()` | `available_regions()` | 兼容包装 |
| `LeagueManifestResolver.latest_lcu()` | `resolve_manifest_pair()` / `get_lcu_manifest()` | 调用发出 `FutureWarning` |
| `LeagueManifestResolver.latest_game()` | `resolve_manifest_pair(..., match_mode=VersionMatchMode.PATCH_LATEST)` | 调用发出 `FutureWarning` |
