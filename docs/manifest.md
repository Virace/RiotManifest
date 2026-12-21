# 清单与批量下载

`Manifest` 打开一份固定 RMAN，不需要输出目录。Rust 保存文件、目录、Bundle、分片和有序引用。普通查询只创建访问到的视图。需要随机读取时，使用[文件区间源](reader.md)。需要复用本地内容时，使用[增量更新](update.md)。

## 打开清单

```python
from riotmanifest import Manifest

game = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
path = "DATA/FINAL/Champions/Yasuo.zh_CN.wad.client"
with Manifest(game, expected_id=0x71598DE0893FA296) as manifest:
    print(f"{manifest.manifest_id:016X}", manifest.version)
    print(manifest.file_count, manifest.chunk_count, manifest.unique_chunk_count)
    file = manifest.files[path]
    print(file.name, file.size, file.flags, file.parameter, file.hash_type)
    print(file.chunks[0], file.chunks[-1])
    print(manifest.chunk_locations(file.chunks[0].id))
```

- `source` 接受完整二进制内容、本地路径或 HTTP(S) 地址。传 URL 时构造函数会同步获取清单。已有异步程序可以先取回字节，再用 `await asyncio.to_thread(Manifest, raw)` 建立索引。
- `expected_id` 是无符号 64 位清单 ID。传入后先核对头部，错版会抛出 `open/version_mismatch`。同一文件路径在不同清单下可能指向不同内容，切换清单必须重新取文件。
- `manifest.files` 按完整路径精确查询，按原顺序迭代。`manifest.filter_files(pattern=r"\.wad\.client$", flag="zh_CN")` 按不区分大小写的正则和精确语言标记筛选。传多个标记时命中任一项即可。无标记的公共文件需另行选择。
- `manifest.bundles` 保留同一 Chunk 在不同 Bundle 中的全部副本。`file.chunks` 按文件内的逻辑顺序列出每次引用。相同 ID 可出现多次。文件内的每个位置都要还原。
- `file.link` 是清单链接目标。数据源不会自动跟随链接，批量下载和更新会跳过它们。不要把清单中的路径直接拼成任意写入路径。

## 区间、参数和校验

```python
with Manifest(game) as manifest:
    file = manifest.files[path]
    plan = file.plan([(1038, 4), (1040, 2), (file.size, 0)])
    print(plan.hash_type, plan.transfer_bytes)
    for part in plan.parts:
        print(part.request, part.offset, part.length, part.output, part.chunk)
```

每个输入都是 `(文件偏移, 字节数)`。计划覆盖左闭右开区间。例中第一项跨分片，第二项与第一项重叠，第三项是文件尾的空读。计划保留输入顺序和重复目标。`transfer_bytes` 对所需压缩分片去重，忽略已有缓存、重试和 HTTP 开销。执行读取时先取完整分片，核对压缩长度、展开长度和内容标识，再裁出所需字节。

`file.parameter` 保留清单中的原始索引，省略时为 `None`。`file.hash_type` 解释缺省值并读取参数表第 0 项。编号 1 到 4 依次为 SHA-512、SHA-256、RMAN 使用的 HKDF 算法和 BLAKE3。参数表缺失、显式越界或未知算法分别报告 `missing_parameters`、`invalid_parameter`、`unsupported_hash`。没有可用算法时仍可查询元数据，普通非空读取和需要校验的操作都会失败。

`file.hexdigest()` 对算法编号和有序分片 ID 做 BLAKE3 摘要，适用于内容索引和同算法判等。需要文件本身的 SHA-256 时，必须对实际还原后的文件字节计算。

## 批量下载

以下示例只取一份小型版本文件，先看计划，再写入目标目录。

```python
import asyncio

from riotmanifest import DownloadBatchError, DownloadProgress, Manifest
from riotmanifest.downloader import plan_download


def progress(event: DownloadProgress) -> None:
    print(event.phase, event.finished_jobs, event.total_jobs, event.transferred_bytes)


async def main() -> None:
    url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
    with Manifest(url, concurrency=8) as manifest:
        files = ["compat-version-metadata.json"]
        plan = plan_download(manifest, files)
        print(plan.job_count, plan.total_bytes, plan.useful_bytes, plan.target_count)
        try:
            result = await manifest.download(files, ".temp/download-example/game", progress_callback=progress)
        except DownloadBatchError as error:
            for item in error.failures:
                print(item.paths, item.error.stage, item.error.code)
            raise
        print(result)


if __name__ == "__main__":
    asyncio.run(main())
```

`plan_download` 只读取索引。它将每个所需分片映射到所有逻辑写入位置，然后按 Bundle 合并压缩区间。`job(i)` 返回 `(bundle_id, full_bundle, ranges, total_bytes)`。这里的 `ranges` 为 `(start, end)`，**第二项是终点，不是长度**。发 HTTP Range 时最后一个字节为 `end - 1`。作业总字节含合并间隙，`useful_bytes` 只含所需压缩分片。

| 选择 | 默认行为 |
| --- | --- |
| 数据源 | 设置 `range_source` 后从本地目录或回调读取。否则从 `bundle_urls` 选择镜像，重试时轮换 |
| 请求并发 | `concurrency=16`，单次 `download` 可覆盖。并行作业预计压缩数据受 `download_buffer_bytes=128 << 20` 限制，单个超预算作业独占执行 |
| 合并 | `gap_tolerance=32768`，`max_ranges_per_request=30`。多段请求遇到不支持的响应可按段重试 |
| 整包 | 默认关闭。设置 `full_bundle_threshold` 才考虑主动获取整个 Bundle，允许有可验证的 RBUN 尾部索引。按需文件读取始终拒绝整包回退 |
| 重试 | `max_retries=5` 是首次尝试之外的次数。`timeout=30.0` 控制连接和读空闲等待，批量作业按预计大小另计总时限 |

`download` 对相同文件去重，返回值按原输入顺序排列，跳过的链接视为成功。默认在批次结束后用 `DownloadBatchError.failures` 交付失败归属。`raise_on_error=False` 可改为查看逐文件布尔结果。无效输入、无法准备输出目录等批次前错误仍可能抛出异常。

下载在同目录的独占临时文件中预分配、校验和定位写入，提交时检查身份再原子替换。失败文件保留原件，其他成功文件可能已经提交。取消会等待已进入原生层的写入安全退出，已提交文件不会回滚。该入口不管理安装状态。

## 进度和诊断

`progress_callback` 可使用同步或异步函数。`progress_interval_seconds` 控制周期事件，`None` 或非正值关闭周期事件。将网络传输量 `transferred_bytes`、写入量 `expanded_bytes` 与本地复用 `reused_bytes` 分开显示。`job_seconds` 在作业完成或失败时包含重试和本地处理时间。实际下载字节可能受重试、分段边界和整包尾部影响。

完整字段见 [API 参考](API.md)。需要区分网络等待和本地处理时，按[诊断说明](diagnostics.md)开启单个组件。
