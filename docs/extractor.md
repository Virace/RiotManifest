# WADExtractor 参考

本文件说明 `WADExtractor` 的适用场景、缓存与预取机制，完整参数与返回类型见 [API.md](./API.md#3-wad-按需提取)。

源码位置：[src/riotmanifest/extractor/wad_extractor.py](../src/riotmanifest/extractor/wad_extractor.py)

## 适用场景

`WADExtractor` 适合直接从远程 WAD 中按需提取少量小文件（如 BIN、JSON、配置），避免为了几个文件下载整个 WAD 包。

如果单个 WAD 需要提取大量文件、需要完整 WAD 落盘，或后续要反复离线解包，先用 `PatcherManifest` 下载完整 WAD 再本地处理通常更快。

## 工作流程

`WADExtractor` 不依赖本地 WAD 文件，支持上下文管理器（`with WADExtractor(manifest) as extractor:`）：

1. 在 `PatcherManifest` 中定位目标 `wad.client`
2. 按 Range 读取并解析 WAD 头部
3. 定位目标内部文件对应的 section
4. 仅下载必要的 chunk 并解压切片，返回字节或直接写盘

## 构造参数

```python
WADExtractor(
    manifest,
    bundle_url=None,
    cache_max_bytes=128 * 1024 * 1024,
    cache_max_entries=512,
    retry_limit=5,
    prefetch_chunk_concurrency=16,
    recommended_max_targets_per_wad=120,
)
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `manifest` | 必填 | `PatcherManifest` 实例 |
| `bundle_url` | `None` | 可选覆盖 bundle 基础 URL；不传则复用 `manifest` 的地址 |
| `cache_max_bytes` | `128 MiB` | chunk 解压缓存最大字节数（`0` 禁用） |
| `cache_max_entries` | `512` | chunk 解压缓存最大条目数（`0` 禁用） |
| `retry_limit` | `5` | 单个 chunk 下载重试次数 |
| `prefetch_chunk_concurrency` | `16` | 批量预取并发线程数 |
| `recommended_max_targets_per_wad` | `120` | 单 WAD 建议提取目标数上限；超过时跳过并发预取（不阻止提取） |

## 常用方法

### `extract_files(wad_file_paths)`

批量提取多个 WAD 内的文件并返回内存字节：

```python
from riotmanifest import PatcherManifest, WADExtractor

manifest = PatcherManifest(manifest_url, path="")
with WADExtractor(manifest) as extractor:
    payload = extractor.extract_files(
        {
            "DATA/FINAL/Champions/Ahri.wad.client": [
                "data/characters/ahri/skins/skin0.bin",
            ]
        }
    )
# 返回格式：{"DATA/FINAL/Champions/Ahri.wad.client": {"data/.../skin0.bin": b"..."}}
```

### `extract_files_to_disk(wad_file_paths, output_dir)`

与 `extract_files()` 相同，但直接将结果写入 `<output_dir>/<wad文件名>/<内部路径>` 并返回文件路径字典：

```python
outputs = extractor.extract_files_to_disk(
    {
        "DATA/FINAL/Maps/Shipping/Map11/Map11.wad.client": [
            "data/maps/shipping/map11/map11.bin",
        ]
    },
    output_dir="./out_wad",
)
```

### 其他方法

- `get_wad_header(wad_file)`：读取并解析 WAD 头部对象（用于底层调试或差异分析）。
- `clear_cache()` / `close()`：清空 chunk 解压缓存。
- `cache_stats()`：返回当前缓存命中与容量统计。

## 缓存与预取

- **跨 WAD 缓存复用**：缓存键为 `(bundle_id, chunk_id)`，多个小文件或多个 WAD 共用同一 chunk 时不会重复下载。
- **全局去重预取**：批量提取时会先汇总所有目标 WAD 需要的 section，按 `(bundle_id, chunk_id)` 全局去重后再并发预取。
- **跳过预取阈值**：当单个 WAD 的目标数超过 `recommended_max_targets_per_wad`（默认 120）时，会跳过该 WAD 的并发预取并输出告警，避免请求过多导致调度开销过高。

## 错误处理

当目标 WAD 不存在、WAD 头解析失败、chunk 拉取/解压失败或目标内部路径不存在时，`extract_files()` 与 `extract_files_to_disk()` 不会中断整批任务，而是将失败条目映射为 `None`，并记录对应错误日志。

## 延伸阅读

`WADExtractor` 也是 `resolve_wad_diff_paths()` 默认的 BIN 数据来源，差异分析用法见 [diff.md](./diff.md)。
