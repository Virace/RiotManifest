# Manifest 下载参考

本文件说明 Manifest 解析与并发下载能力，完整签名与字段表见 [API.md](./API.md#1-manifest-解析与下载)。快速上手示例见 [README.md](../README.md)。

源码位置：[src/riotmanifest/manifest.py](../src/riotmanifest/manifest.py)

## 核心对象关系

- **`PatcherManifest`**：入口对象，负责解析本地或远程 RMAN 清单，并组织全局并发下载调度。
- **`PatcherFile`**：清单内的单个文件条目，包含路径、大小、flags、符号链接目标及所属 `PatcherChunk` 列表。
- **`PatcherChunk`**：bundle 内的单个数据块，记录 `chunk_id`、所属 `bundle`、块偏移、压缩大小与解压后大小。
- **`PatcherBundle`**：一个 bundle 及其包含的 chunk 列表。
- **`DownloadProgress`**：下载进度快照对象，由调度器在运行过程中通过回调推送。

## `PatcherManifest`

### 构造参数

```python
PatcherManifest(
    file,
    path,
    bundle_url="https://lol.dyn.riotcdn.net/channels/public/bundles/",
    concurrency_limit=16,
    max_retries=5,
    *,
    gap_tolerance=None,
    max_ranges_per_request=None,
    full_bundle_threshold=None,
    bundle_urls=None,
    resolver=None,
)
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `file` | 必填 | 本地 manifest 路径或远程 manifest URL（不能为空） |
| `path` | 必填 | 下载输出根目录（仅解析清单或配合 `WADExtractor` 时可传 `""`） |
| `bundle_url` | LoL CDN 默认地址 | 单一 bundle 基础地址 |
| `concurrency_limit` | `16` | 默认 bundle 级并发数；批量下载通常可打满百 MB/s 带宽，弱网或机械硬盘可适当调低 |
| `max_retries` | `5` | 单个 bundle 作业最大重试次数 |
| `gap_tolerance` | `None`（`32KB`） | Range 合并容忍间隔：相邻 chunk 间隔不超过该值时合并为同一请求段（间隔字节会一并下载，但不解压不写盘） |
| `max_ranges_per_request` | `None`（`30`） | 单次 multipart 请求最多合并的 Range 段数（Riot CDN 超过 30 段会返回 400） |
| `full_bundle_threshold` | `None`（禁用） | 整包 GET 阈值：当某 bundle 需下字节占总大小比例达到该值时，改为整包 GET 后本地切片；显式启用建议使用 `SUGGESTED_FULL_BUNDLE_THRESHOLD`（`0.7`），价值在于绕开部分 CDN multipart 差异、提升边缘缓存命中 |
| `bundle_urls` | `None` | 等价镜像地址列表；作业按 `bundle_id` 分摊到各域名，重试时自动切换下一个域名 |
| `resolver` | `None` | 自定义 aiohttp DNS 解析器（例如 [EdgeSelector](./edge.md) 的 `selector.resolver`）；注入后自动禁用 aiohttp 内建 DNS 缓存以保证节点轮转生效 |

LoL 推荐的 `bundle_urls` 双镜像配置：

```python
bundle_urls=[
    "https://lol.dyn.riotcdn.net/channels/public/bundles/",
    "https://lol.secure.dyn.riotcdn.net/channels/public/bundles/",
]
```

### 内置下载策略常量

- `DEFAULT_GAP_TOLERANCE = 32 * 1024`
- `DEFAULT_MAX_RANGES_PER_REQUEST = 30`
- `SUGGESTED_FULL_BUNDLE_THRESHOLD = 0.7`
- `DEFAULT_MIN_TRANSFER_SPEED_BYTES = 50 * 1024`
- `DEFAULT_BASE_TIMEOUT_SECONDS = 30`
- `DEFAULT_MAX_TIMEOUT_SECONDS = 180`
- `DEFAULT_SOCK_READ_TIMEOUT_SECONDS = 45`

说明：
- 请求超时会根据作业体积和最低速率动态计算。
- 多段 Range 请求若收到非 multipart 的单段 `206` 响应，调度器会自动降级为逐段重发并校验 `Content-Range`。

## 下载调度链路

`PatcherManifest` 采用全局去重调度：

1. 将目标文件展开为 `chunk`
2. 按 `chunk_id` 全局去重，避免跨文件重复下载与重复解压
3. 按 `bundle_id` 聚合，并对相邻 chunk 合并 Range
4. 并发拉取 bundle，解压校验后写入 staging 临时文件，完成后原子替换目标路径

该接口为**无状态下载**（不读写 `.rman/installed.json`，也不清理已有文件）；需要增量复用与本地状态管理请使用 [`ManifestUpdater`](./update.md)。

## 常用方法

### `filter_files(pattern=None, flag=None)`

按文件名正则（忽略大小写）和/或语言/标签筛选目标文件：

```python
files = list(manifest.filter_files(flag="zh_CN", pattern="wad.client"))
```

`flag` 支持单个字符串或字符串列表；两个参数都不传时返回清单内全部文件。

### `download_files_concurrently(...)`

```python
results = await manifest.download_files_concurrently(
    files,
    concurrency_limit=None,
    raise_on_error=True,
    progress_callback=None,
    progress_interval_seconds=1.0,
)
```

- `concurrency_limit`：临时覆盖构造时的并发数。
- `raise_on_error`：为 `True` 时，任一 bundle 作业失败即抛出 `DownloadBatchError`；为 `False` 时仅通过返回值反馈失败文件。
- `progress_callback`：进度回调（同步或异步函数均可），接收 `DownloadProgress`。
- `progress_interval_seconds`：周期进度上报间隔（秒）；`None` 或 `<= 0` 表示禁用周期上报。
- 返回与 `files` 顺序一一对应的 `tuple[bool, ...]`。

### 辅助方法

- `file_output(file)`：返回文件在输出目录中的目标路径。
- `preallocate_file(file)`：在 staging 临时文件上预分配目标大小（通常由下载主线内部调用）。

## `PatcherFile`

| 字段 / 方法 | 说明 |
|---|---|
| `name` | 文件相对路径 |
| `size` | 文件字节大小 |
| `link` | 符号链接目标（空字符串表示普通文件） |
| `flags` | 语言/标签列表（可能为 `None`） |
| `chunks` | 组成该文件的 `PatcherChunk` 列表 |
| `chunk_hash_types` | `chunk_id -> hash_type` 映射 |
| `hexdigest()` | 基于 `chunks` 的 `chunk_id` 计算的摘要（非文件字节哈希），适合下载前快速判同 |
| `download_file(path, ...)` | 单文件异步下载入口，内部走全局调度器 |
| `download_chunk(chunk)` | 同步下载并解压单个 chunk（底层接口） |

## `DownloadProgress`

进度回调接收的只读快照：

| 字段 | 说明 |
|---|---|
| `phase` | 阶段名：`start`、`tick`、`bundle_completed`、`bundle_failed`、`completed`、`failed` |
| `total_jobs` / `finished_jobs` / `succeeded_jobs` / `failed_jobs` | bundle 作业总数、已完成数、成功数、失败数 |
| `total_bytes` / `finished_bytes` | 压缩域总字节数、已完成字节数 |
| `progress` | 完成比例，范围 `0.0 ~ 1.0` |
| `elapsed_seconds` | 已耗时（秒） |
| `average_speed_bytes_per_sec` | 平均速率（字节/秒） |
| `bundle_id` | 若事件对应单个 bundle，则携带对应 `bundle_id`，否则为 `None` |

示例：

```python
def on_progress(progress: DownloadProgress) -> None:
    print(f"[{progress.phase}] {progress.progress:.1%} ({progress.average_speed_bytes_per_sec / 1024 / 1024:.1f} MB/s)")
```

## 错误处理

- `DownloadError`：HTTP 拉取失败或 chunk 长度不匹配。
- `DecompressError`：zstd 解压失败或解压后长度不匹配。
- `DownloadBatchError`（继承 `DownloadError`）：批量下载中存在失败的 bundle 作业时抛出。

`DownloadBatchError.failures` 为 `list[BundleJobFailure]`（含 `bundle_id` 和 `error`）。`error` 为重试耗尽后的包装异常，底层原因（超时、连接重置、HTTP 状态码等）保留在 `error.__cause__`：

```python
try:
    await manifest.download_files_concurrently(files)
except DownloadBatchError as exc:
    for failure in exc.failures:
        print(f"bundle {failure.bundle_id:016X}: {failure.error}")
        print(f"  底层原因: {failure.error.__cause__!r}")
```

## 日志

库内日志基于 `loguru`，导入时默认关闭（`logger.disable("riotmanifest")`），不会干扰调用方输出。排查问题时可按需开启：

```python
from loguru import logger

logger.enable("riotmanifest")
```

日志级别与单批下载输出量级：

| 级别 | 含义 | 量级 |
|---|---|---|
| `ERROR` | 重试耗尽后的最终失败 | `O(失败 bundle 数)`，正常为 0 |
| `WARNING` | 触发自动重试的单次尝试失败 | 正常为 0，网络抖动时 `O(重试次数)` |
| `INFO` | 批次开始与结束摘要 | 每批固定 2 条 |
| `DEBUG` | 逐 bundle 完成明细与降级回退记录 | `O(bundle 作业数)` |

获取结构化失败原因不依赖日志：批量下载捕获 `DownloadBatchError.failures`，增量更新读 `UpdateResult.failures`。

## 延伸阅读

- 增量更新与本地修复：[update.md](./update.md)
- 边缘 IP 优选层：[edge.md](./edge.md)
- WAD 少量小文件按需提取：[extractor.md](./extractor.md)
- Manifest / WAD 差异分析：[diff.md](./diff.md)
- LoL 线上清单解析与配对：[game.md](./game.md)
