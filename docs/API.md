# RiotManifest Python API 参考

以下为 Python `3.2.0.dev0` 源码接口。浏览器的 TypeScript、异步续读和 Worker 用法见 [Web 包](web.md)。模块根导出 `Manifest`、`File`、`Bundle`、`Chunk`、`Plan`、`Part`、`ReadBatch`、`FileSource`、`ReaderStats`、`ManifestError`、`DownloadBatchError`、`BundleJobFailure`、`DownloadProgress` 和 `diff_manifests`。开发版新增 `verify_chunk`、`ChunkKey`、`ChunkStore` 和 `MultiRangeSource`。应用无需直接调用 `_native`。

## 清单与文件

```python
Manifest(
    source, *, expected_id=None, bundle_urls=None, range_source=None,
    chunk_store=None, cache_bytes=64 << 20, read_gap_bytes=0, read_max_ranges=1,
    concurrency=16, max_retries=5, timeout=30.0,
    gap_tolerance=32 << 10, max_ranges_per_request=30,
    full_bundle_threshold=None, download_buffer_bytes=128 << 20, resolver=None,
)
```

| 参数 | 含义 |
| --- | --- |
| `source` | 本地 `str` / `PathLike`、HTTP(S) URL 或完整 RMAN `bytes` |
| `expected_id` | 要求头部匹配的无符号 64 位整数。十六进制字符串先用 `int(value, 16)` 转换 |
| `bundle_urls` | 互为镜像的 Bundle 目录 URL 序列，默认 Riot 公共 CDN |
| `range_source` | 本地 Bundle 目录，或同步函数 `(bundle_id: int, offset: int, length: int) -> bytes`，优先于网络 |
| `chunk_store` | 可选 [ChunkStore](reader.md#校验和复用展开分片)，提供同步 `get(key)` 与 `put(key, data)`，由调用方持有 |
| `cache_bytes` | 每份清单已验证的随机读缓存预算，单位为展开字节。0 仅关闭内存保留缓存 |
| `read_gap_bytes` | [单次按需读取的间隙总预算](reader.md#合并小间隙)，整数 0 到 32768 字节。默认 0 只合并紧邻分片 |
| `read_max_ranges` | [一次按需请求的段数上限](reader.md#同一-bundle-的多段请求)，整数 1 到 32。默认 1，内置 HTTP 和 `MultiRangeSource` 可启用多段 |
| `concurrency`、`max_retries`、`timeout` | 并发上限、首次之后的重试次数和秒级请求超时配置 |
| `gap_tolerance`、`max_ranges_per_request` | 批量请求可合并的压缩间隙字节数、每次最大段数 |
| `full_bundle_threshold` | 批量整包策略阈值，取值为 (0, 1]，默认禁用 |
| `download_buffer_bytes` | 并发批量作业的计划压缩字节预算。单个超预算作业独占执行 |
| `resolver` | 批量下载的 aiohttp 解析器，可通过 [EdgeSelector](edge.md) 取得 |

使用 `with Manifest(...) as m` 明确生命周期。`m.close()` 使已借出的流和窗口失效。`m.closed` 标识关闭状态。清单、文件和分片 ID 使用整数，展示时可用 `f"{value:016X}"`。

| 访问入口 | 结果 |
| --- | --- |
| `m.manifest_id`、`m.version` | 固定清单 ID、格式版本 `(2, 0)` 或 `(2, 1)` |
| `m.file_count`、`m.bundle_count` | 文件与 Bundle 数量 |
| `m.chunk_count`、`m.unique_chunk_count`、`m.reference_count` | 物理记录数、唯一 ID 数、文件内有序引用总数 |
| `m.files[path]`、`m.file_at(index)` | 按完整路径或从零开始的行号创建 `File`。路径缺失时映射抛出 `KeyError` |
| `m.filter_files(pattern=None, flag=None)` | 返回 `Iterator[File]`，正则忽略大小写，语言标记精确匹配，多个标记取并集 |
| `m.resolve(file)` | 接受路径或当前清单的文件视图，检查归属和生命周期，失败抛出 `ManifestError` |
| `m.bundles`、`m.chunk_locations(chunk_id)` | 所有 Bundle 视图、某 ID 的所有物理副本 |
| `file.name`、`index`、`id`、`size`、`flags`、`link` | 逻辑路径、行号、文件 ID、逻辑字节数、语言元组、可选链接目标 |
| `file.parameter`、`hash_type`、`hexdigest()` | 原始参数索引、实际算法、按算法和有序 ID 计算的摘要 |
| `file.chunks`、`file.chunk_count` | 按逻辑位置保留重复的分片序列与引用数 |
| `bundle.id`、`size`、`chunks` | Bundle ID、压缩数据区字节数、物理记录序列 |
| `chunk.id`、`bundle_id`、`offset`、`compressed_size`、`size` | 内容标识、物理归属、压缩偏移、压缩长度、展开长度 |

`verify_chunk(chunk: Chunk, hash_type: int, data: bytes) -> None` 校验单个完整展开分片，不触发 I/O。使用目标文件的 `file.hash_type` 和 `file.chunks[i]`。失败时抛出 `ManifestError`，可按 `parameters/unsupported_hash`、`verify/size_mismatch` 和 `verify/hash_mismatch` 区分原因。见[独立校验示例](reader.md#校验和复用展开分片)。

## 规划与区间读取

`file.plan(ranges) -> Plan` 接受任意可迭代的 `(offset, length)` 整数对。合法零长度区间无片段。`Plan.hash_type` 为验证算法，`parts` 为按请求顺序排列的 `Part` 元组，`transfer_bytes` 为冷缓存下去重后的目标分片压缩量，不含间隙和重试。一个 `Part` 指定请求序号 `request`、分片内展开偏移 `offset`、长度 `length`、结果内偏移 `output` 和物理 `chunk`。

`file.plan_batches(ranges, *, max_logical_bytes=None, max_expanded_bytes=None, max_compressed_bytes=None)` 返回 `tuple[ReadBatch, ...]`。`m.plan_batches(requests, ...)` 使用相同的关键字参数，输入改为 `(File 或路径, offset, length)` 三元组。预算为无符号 64 位整数，`None` 表示不限制该维度。见[按预算分批](reader.md#按预算分批)。

| `ReadBatch` 字段 | 含义 |
| --- | --- |
| `start`、`end` | 原请求序列的起始下标和排他结束下标 |
| `logical_bytes` | 批内所有请求的长度之和，重复请求分别计算 |
| `expanded_bytes`、`compressed_bytes` | 批内跨文件去重后的完整分片展开量和压缩量 |
| `transfer_bytes` | 冷缓存下含间隙的预计传输量，不含重试。旧接口 `Plan.transfer_bytes` 对应这里的 `compressed_bytes` |
| `oversized` | 单个请求就超过任一预算时为 `True`，该请求独占一批 |

`m.open(file)` 或 `file.open()` 返回可定位的只读 `FileSource`。所有区间均为左闭右开。见[流与窗口示例](reader.md)。

| 调用 | 返回值与副作用 |
| --- | --- |
| `concurrent_reads` | 文件源和借用窗口均为 `True`，可并发调用独立的 `read_at` 和访问 `version`、`size`。普通游标操作需串行 |
| `read_at(offset, length)`、`await aread_at(offset, length)` | 精确 `bytes`，不改变游标 |
| `read_many(ranges)`、`await aread_many(ranges)` | 输入顺序的 `list[bytes]`，保留重叠和重复请求 |
| `await prefetch(ranges)` | 低优先级填充共享缓存，返回 `None` |
| `window(offset, length)` | 共享底层源的子流。子流偏移从 0 开始，关闭子流不影响父流 |
| `version` | `(manifest_id, file_index, origin, size)`，起点相对完整文件。窗口、任一父源或清单关闭后取值抛出 `ManifestError`，阶段为 `read`，错误码为 `closed` |
| `name`、`size`、`read`、`readinto`、`seek`、`tell`、`close` | 流的逻辑文件名、窗口大小与标准二进制文件操作 |
| `m.stats` | [`ReaderStats`](reader.md#读量与错误)，含 `requests`、`retries`、`logical_bytes`、`useful_bytes`、`transferred_bytes`、`decoded_bytes`、`cache_bytes`、`cache_hits`、`shared_hits`、`store_hits`、`store_errors`。清单下载和批量下载另计 |

## 批量下载

```python
from riotmanifest.downloader import plan_download

plan = plan_download(manifest, files)
results = await manifest.download(
    files, output_dir, concurrency=None, raise_on_error=True,
    progress_callback=None, progress_interval_seconds=1.0,
)
```

两者都接受路径或 `File` 的迭代对象。若要先规划再下载，应将一次性迭代器转为列表。`plan` 可查询 `job_count`、`chunk_count`、`target_count`、`total_bytes`、`useful_bytes`、`job(i)` 和 `job_files(i)`。返回值 `results` 为输入顺序的 `tuple[bool, ...]`。见[完整例子](manifest.md#批量下载)。

进度回调参数为 `DownloadProgress`，可同步或异步接收。

| 类别 | 字段 |
| --- | --- |
| 阶段 | `phase` 可为 `start`、`tick`、`bundle_completed`、`bundle_failed`、`completed`、`failed`、`cancelled`。更新还会提供验证和提交事件 |
| 身份 | `operation_id`、可选 `manifest_id` 和 `bundle_id` |
| 作业 | `total_jobs`、`finished_jobs`、`succeeded_jobs`、`failed_jobs`、`progress` |
| 字节 | 计划和成功量 `total_bytes`、`finished_bytes`，实传 `transferred_bytes`，展开写入 `expanded_bytes`，本地复用 `reused_bytes` |
| 耗时和统计 | `elapsed_seconds`、`job_seconds`、`average_speed_bytes_per_sec`、`requests`、`retries`、`dropped_events` |

## 增量更新

从 `riotmanifest.update` 导入以下接口。

```python
updater = ManifestUpdater(manifest, output_dir, old_manifest=None, archive=True)
result = await updater.sync(
    files=None, mode=SyncMode.AUTO, remove_deleted=True, concurrency=None,
    progress_callback=None, progress_interval_seconds=1.0,
)
target = SyncTarget(manifest, output_dir, files=None, old_manifest=None, archive=True)
results = await sync_many([target], mode=SyncMode.VERIFY_ONLY)
```

- `SyncMode` 提供 `AUTO`、`VERIFY_ONLY`、`REPAIR` 和 `FORCE_FULL`。仅验证模式不创建目录或下载 Bundle。省略 `files` 将选择全部普通文件。
- `UpdateResult` 记录 `actions`、`committed_files`、`incomplete_files`、`removed`、`failed`、`failures`、`cleanup_failures`、流量与复用量。`sync_many` 按输入顺序交付结果。
- `ManifestArchive(output_dir).load_installed()` 读取可识别的 `InstalledState`。关闭 `archive` 后不基于旧状态跳过、移动或删除文件。默认开启的 `remove_deleted` 可能清理已退出新清单的旧受管文件，包括本轮筛选范围以外的文件。详细条件见[更新与原件保护](update.md)。

## 差异与游戏功能

| 模块 | 公开入口 | 参考 |
| --- | --- | --- |
| `riotmanifest.diff` | `diff_manifests` 返回 `ManifestDiffReport`，含摘要、各状态条目和推测移动 | [文件差异](diff.md#diff_manifests) |
| `riotmanifest.game` | `LeagueManifestResolver`、`LeagueManifestInspector`、`ManifestInspection`、`ManifestRef`、`VersionInfo`、`ResolvedManifestPair`、`ResolvedVersion`、`VersionMatchMode`、`VersionDisplayMode` | [区域和版本](game.md) |
| `riotmanifest.edge` | `EdgeSelector.for_manifest(manifest)` 提供可注入的解析器 | [优选节点](edge.md)，需 `edge` |

`ManifestRef.open(*, expected_id=None, **manifest_options) -> Manifest` 直接打开引用中的路径或 URL，沿用引用的清单 ID。调用方负责关闭返回的清单，见[按区域发现清单](game.md#按区域发现清单)。

`LeagueManifestInspector().inspect_open(manifest, *, read_at=None) -> ManifestInspection` [借用已有清单](game.md#复用已打开的清单)，返回 `artifact_group`、`manifest_id` 与 `version`。可选同步回调为 `read_at(file: File, offset: int, length: int) -> bytes`。

`diff_manifests` 支持 `target_files=None` 不限路径、空集合不选和单字符串单项。跨算法跳过比较的文件可通过 `chunk_compare_skip_reason` 识别，默认保留 `unverified` 分组。结果只包含文件差异，不持有打开的清单。同次配对和读取 LCU 见 [open_pair_with_lcu](game.md#按区域发现清单)。要读取 WAD 条目或回填 BIN 路径，参见[调用方示例](extractor.md)。

## 错误

`ManifestError` 含 `code`、`stage`、`retryable`、`context`，按场景提供 `expected`、`actual`、`manifest_id`、`file_index`、`bundle_id`、`chunk_id`、`operation_id`、`request_id`。不要从异常文本解析字段。

`DownloadBatchError` 是 `ManifestError` 的子类。`failures` 中的 `BundleJobFailure` 有 `manifest_id`、`paths`、`error`、可选 `bundle_id` 和 `job_index`。获取底层失败原因应查 `failure.error`。见[诊断与复现](diagnostics.md)。
