# 按偏移读取清单中的文件

打开一份固定版本的清单即可查看文件名和长度。只有读取或预取正文时才会请求 Bundle，不需要安装游戏或指定输出目录。

以下示例读取 GAME 16.24 中亚索中文语音 WAD 的开头。这个版本的第一个 RMAN 分片在偏移 1,040 处结束，第二段读取跨越该边界。

```python
from riotmanifest import Manifest

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
path = "DATA/FINAL/Champions/Yasuo.zh_CN.wad.client"
ranges = [(0, 16), (1024, 32)]

with Manifest(url) as manifest:
    file = manifest.files[path]
    print(file.name, file.size, file.plan(ranges).transfer_bytes)
    with file.open() as stream:
        header, crossing = stream.read_many(ranges)
        assert stream.read_at(1024, 32) == crossing
    print(manifest.stats)
```

该样本的文件长 46,827,562 字节。两段合计 48 个逻辑字节，覆盖两个物理位置连续的分片。冷缓存下这次读取合并为一次 3,456 字节的压缩区间请求，第二次读取命中缓存。获取 RMAN 本身的流量另计。

## 文件、流与窗口

- `manifest.open(path)`、`manifest.open(file)` 和 `file.open()` 都会返回带独立游标的 `FileSource`。文件视图固定到所属清单。切换版本时重新取文件，混用文件视图会抛出 `version_mismatch`。
- `read_at(offset, length)` 返回 `[offset, offset + length)` 内的原始文件字节。`read_many(ranges)` 先检查整组输入，然后按请求顺序返回 `list[bytes]`，包括重复项和空段。合法的文件尾空读返回 `b""`。负数、超过无符号 64 位、加法溢出或越界均在发出请求前失败。
- `read_at` 和 `read_many` 保持普通流游标不变。需要可定位流时直接使用 `read`、`readinto`、`seek`、`tell`，也可套用 `io.BufferedReader`。普通 `read(n)` 最多返回到文件尾，`read()` 会读取剩余全部字节。
- `FileSource` 和每层 `window()` 都声明 `concurrent_reads = True`。多个线程可以在同一源上独立调用 `read_at`、读取 `version` 和 `size`。同一游标的 `read`、`readinto`、`seek`、`tell` 需串行使用。借用方仍需在源和清单有效期内完成读取，不能用长度或能力标记判断源是否有效。
- `stream.window(offset, length)` 创建借用窗口，所有偏移相对窗口起点，`size` 为窗口长度，`name` 保留原文件的逻辑路径。关闭子窗口不影响父窗口，关闭父窗口或清单会使其下所有窗口失效。
- 上层读取器可保存 `stream.version`，在命中缓存时再次取值核对。它由清单 ID、文件索引、在完整文件中的起点和窗口长度组成，移动游标不影响结果。取值不读正文，源失效后抛出 `read/closed`。`manifest.version` 只表示 RMAN 格式版本。

```python
import io

with Manifest(url) as manifest, manifest.open(path) as stream:
    with stream.window(1024, 32) as block:
        block.seek(-8, io.SEEK_END)
        last = block.read()
    assert last == stream.read_at(1048, 8)
```

上层格式可直接消费只读流，WAD 组合入口见 [WAD 按需提取](extractor.md)。

## 按预算分批

从 Python 包 3.1.0 起，`file.plan_batches` 可以在读取前按请求顺序划分批次。每批取满足所有上限的最长连续区间。消费完这一批再读下一批，可以减少尚未使用的分片被缓存淘汰的机会。

```python
def read_in_order(file, ranges, consume):
    batches = file.plan_batches(ranges, max_logical_bytes=16 << 20, max_expanded_bytes=8 << 20)
    with file.open() as stream:
        for batch in batches:
            if batch.oversized:
                consume(stream.read_at(*ranges[batch.start]))
                continue
            for data in stream.read_many(ranges[batch.start:batch.end]):
                consume(data)
```

这里的 `ranges` 是可切片的区间列表，`consume` 由应用提供。空列表返回空元组。合法零长度请求仍占一个下标。任意区间非法时整次规划失败。上限可为 0，省略全部上限可直接估算整组请求。应用还可按业务分组或后续解压内存提前拆分输入。

同一份清单中的多个文件可以共享预算。例如 `manifest.plan_batches([(file, 0, 16), (other_path, 4, 8)], max_expanded_bytes=8 << 20)` 按文件视图或路径定位请求。逻辑长度合计 24 字节。每批内相同校验算法和 ID 的分片只计一次，跨批重新计费。

规划只查清单，各批独立按冷缓存估算。`max_compressed_bytes` 约束去重分片的压缩字节，`transfer_bytes` 还包括[合并小间隙](#合并小间隙)的额外字节。估算假设每批每个文件执行一次批读，共享分片归首次用到它的文件。实际流量还会受缓存、读取顺序、在途请求和重试影响，见 [ReadBatch 字段](API.md#规划与区间读取)。

## 异步读取与取消

`aread_at`、`aread_many` 使用和同步读取相同的缓存与请求池。`prefetch(ranges)` 异步预取覆盖这些区间的完整分片，只在缓存预算内保留已验证的字节。新发起的交互读取优先于尚未执行的预取。

```python
import asyncio


async def read_voice(manifest: Manifest) -> bytes:
    with manifest.open(path) as stream:
        warm = asyncio.create_task(stream.prefetch([(1024, 32)]))
        try:
            return await stream.aread_at(1024, 32)
        finally:
            warm.cancel()
            await asyncio.gather(warm, return_exceptions=True)


with Manifest(url) as manifest:
    crossing = asyncio.run(read_voice(manifest))
```

取消某个任务仅解除该等待者，其他请求仍能取得同一分片。取消最后一个等待者后，排队中的请求可直接撤销。已经进入阻塞读取的套接字或自定义函数可能继续执行到返回或超时，晚到的结果不会交付给失效窗口或写入其已取消的缓存条目。

## 选择数据源

清单参数可以是本地路径、URL 或完整 RMAN 字节。即使清单来自本地，未指定 `range_source` 时仍从 CDN 读取 Bundle。全离线使用可传入已有 Bundle 目录。

```python
from pathlib import Path

with Manifest(Path("game.manifest"), range_source=Path("bundles")) as manifest:
    with manifest.open(path) as stream:
        header = stream.read_at(0, 16)
```

目录内的文件按 `{bundle_id:016X}.bundle` 命名。也可传入同步函数 `range_source(bundle_id, offset, length) -> bytes`，在工作线程中按 Bundle 的压缩偏移返回精确数量的原始压缩字节。函数可能并发执行，需自行控制阻塞时间。返回的每个分片仍要通过原生解压、展开长度和内容校验。自定义源失败时不会自动访问 CDN。

| Manifest 构造参数 | 默认值 | 对按需读取的影响 |
| --- | --- | --- |
| `bundle_urls` | Riot 公共 Bundle 镜像 | 使用等价镜像分摊请求，重试时轮换 |
| `max_retries` | 5 | 首次请求后的额外重试上限，0 表示仅首次 |
| `timeout` | 30 秒 | 每次 HTTP 连接和读取的超时，独立于自定义函数 |
| `concurrency` | 16 | 当前清单的物理请求并发上限 |
| `cache_bytes` | 64 MiB | 已验证的完整展开分片按最近使用顺序淘汰，0 禁用缓存，仍可共享在途请求 |
| `read_gap_bytes` | 0 | 单次连续请求允许跨过的间隙字节总数，取 0 到 32768 的整数 |

每次按需 HTTP 请求只包含一个范围。首尾相接的压缩区间可合并至 2 MiB，单个更大的分片仍需完整读取。响应必须是 206，且 `Content-Range` 与请求一致。收到 200 会在检查响应头后关闭该响应，禁止自动接收整包。批量下载的间隙容忍和整包选项仅适用于[批量下载](manifest.md)。

### 合并小间隙

从 Python 包 3.1.0 起，`Manifest` 支持 `read_gap_bytes`。多个偏移已经确定时，一次传给 `read_many`、`aread_many` 或 `prefetch`。读取器先复用缓存和在途分片，再按同一 Bundle 内的物理位置排列缺片。不会等待后续调用来凑请求。

默认只合并紧邻分片，按批解压。设置正数后，每次合并请求的压缩跨度和目标展开量各不超过 2 MiB，所有间隙合计不超过 `read_gap_bytes`。间隙随单段 Range 取回，跳过解压、校验和缓存。单个超预算分片仍独自完整读取。这个选项与批量下载的 `gap_tolerance` 相互独立。

以本文开头的 GAME 16.24 清单为例，云顶地图中两个 48 字节的文件区间在 Bundle `4079E9202FC33DB5` 中各占 57 字节。

```python
from riotmanifest import Manifest

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
with Manifest(url, expected_id=0x71598DE0893FA296, read_gap_bytes=518) as manifest:
    with manifest.open("DATA/FINAL/Maps/Shipping/Map22.wad.client") as stream:
        first, second = stream.read_many([(1752204, 48), (1752753, 48)])
    stats = manifest.stats
    print(stats.requests, stats.useful_bytes, stats.transferred_bytes)
```

冷缓存且无重试时，示例发送 `Range: bytes=5049015-5049646`，输出 `1 114 632`。改为 517 或 0 时输出 `2 114 114`。多传 518 字节能省一次请求，实际耗时需在应用中测量。

## 读量与错误

`file.plan(ranges).transfer_bytes` 估算空缓存下去重后的目标分片压缩长度，不含间隙、重试和协议开销。`manifest.stats` 返回此清单所有区间读取的计数快照，批量下载另计。

| 字段 | 口径 |
| --- | --- |
| `requests`、`retries` | 物理请求总次数和其中的额外尝试次数，包含本地源 |
| `useful_bytes` | 校验成功并交付或预取的完整分片压缩量，缓存和在途复用不重复计入 |
| `transferred_bytes` | 收到的压缩正文，包含间隙、重试和校验失败前已读取的字节 |
| `decoded_bytes` | 校验通过并交付给等待者或预取的完整展开分片字节 |
| `logical_bytes` | 成功返回给调用方的逻辑字节，包含重复读取，不含预取 |
| `cache_hits`、`shared_hits` | 缓存命中和在途合并次数，按每次操作涉及的唯一分片计 |
| `cache_bytes` | 当前保留的展开正文量 |

捕获 `ManifestError` 后可直接读取 `code`、`stage`、`retryable`、`expected` 和 `actual`。例如 `range_ignored` 表示服务器忽略范围，`range_mismatch` 表示响应区间无法核实，`short_read` 表示接收长度不符，`hash_mismatch` 表示分片内容与目标清单不符。失败的分片不会进入缓存。

排查单次读取可单独启用 `riotmanifest.reader` 的 DEBUG 日志。

```python
import logging

logger = logging.getLogger("riotmanifest.reader")
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(operation_id)s %(stage)s %(event)s"))
logger.addHandler(handler)
logger.setLevel(logging.DEBUG)
```

用 `operation_id` 对应本次逻辑读取，按 `request_id` 和 `attempt` 跟踪物理请求、换镜像和在途合并。遇到失败时，`error.context` 中的 `logical_ranges` 使用原文件坐标，`compressed_offset` 与 `compressed_length` 使用 Bundle 坐标。`response_received` 和 `restore_finished` 分别记录请求与解压校验耗时。
