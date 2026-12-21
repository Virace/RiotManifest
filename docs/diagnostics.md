# 诊断与复现

先查调用返回的错误和进度。没有配置日志、DEBUG 队列溢出或监听器出错时，业务结果仍有独立的交付路径。

## Python 失败字段

```python
from riotmanifest import Manifest, ManifestError

try:
    Manifest(b"RMAN")
except ManifestError as error:
    print(error.stage, error.code, error.expected, error.actual)
    print(error.retryable, error.operation_id)
```

这次输入只有四字节，结果应为 `header truncated 28 4`。普通程序应根据 `code`、`stage` 和 `retryable` 分支处理。检查压缩长度、校验值等数值时使用 `expected`、`actual`。其他可用字段在 `context` 中。

| 范围 | 常见失败 | 可以检查什么 |
| --- | --- | --- |
| 清单 | `invalid_magic`、`truncated`、`version_mismatch` | 是否为原始 RMAN、正文是否完整、固定的清单 ID |
| 参数 | `missing_parameters`、`invalid_parameter`、`unsupported_hash` | 文件行号、参数表与索引，换镜像无法修复清单本身 |
| 读取 | `invalid_range`、`overflow`、`out_of_bounds`、`closed` | 窗口起点与长度，父流和清单的生命周期 |
| 传输 | `timeout`、`range_ignored`、`range_mismatch`、`short_read` | 尝试编号、响应状态、返回的压缩范围与长度 |
| 还原 | `decompression_failed`、`size_mismatch`、`hash_mismatch` | `stage`、Bundle ID、Chunk ID、算法、期望与实际值 |
| 提交 | `target_changed`、`staging_changed`、`state_changed` | 任务执行期间是否有其他程序修改文件、临时文件或安装状态 |

批量下载捕获 `DownloadBatchError` 后逐项检查 `failures` 中的 `paths`、`job_index` 和 `error`。更新还应检查 `UpdateResult.failed` 与 `cleanup_failures`。[WAD 批量提取示例](extractor.md)中的  `ExtractionResult.failures` 保留每个条目的失败原因。

## 只跟踪一个组件

库默认静默，不设置根日志器或写日志文件。下面的应用代码把一次区间读取转交给标准库日志处理器。选用的字段不包含 URL 和文件正文。

```python
import logging

from riotmanifest import Manifest

logger = logging.getLogger("riotmanifest.reader")
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter(
    "%(levelname)s %(operation_id)s %(stage)s %(event)s request=%(request_id)s attempt=%(attempt)s",
    defaults={"request_id": "-", "attempt": "-"},
))
previous = logger.level
logger.addHandler(handler)
logger.setLevel(logging.DEBUG)
try:
    url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
    with Manifest(url) as manifest, manifest.open("DATA/FINAL/Champions/Yasuo.zh_CN.wad.client") as stream:
        first = stream.read_at(1038, 4)
        assert first == stream.read_at(1038, 4)
finally:
    logger.removeHandler(handler)
    logger.setLevel(previous)
    handler.close()
```

| 日志器 | 用途 |
| --- | --- |
| `riotmanifest.index` | 打开清单。DEBUG 时 Rust 一次返回头部、解压和建索引三段 `native_stage_completed`，`index_ready` 另含总耗时 |
| `riotmanifest.reader` | 精确区间、缓存、共享等待者、镜像、传输与分片还原 |
| `riotmanifest.downloader` | INFO 批次摘要、WARNING 重试和单段降级、ERROR 批次失败、DEBUG 作业明细 |
| `riotmanifest.update` | 验证、计划、提交、状态和清理阶段 |
| `riotmanifest.game`、`riotmanifest.edge` | 版本查询与可选节点探测 |

按 `operation_id` 查找 `read_planned`，从 `logical_ranges` 取得原文件内的偏移和长度。缓存复用产生 `cache_hit`。若出现 `request_joined`，按 `request_id` 联查多个逻辑操作共用的物理请求。用 `attempt` 和 `mirror` 区分多次尝试。

例如第一次请求超时，第二次收到 206，随后校验失败。先检查 `retry` 和 `response_received`，确认压缩区间 `compressed_offset`、`compressed_length` 及耗时。再查看终态异常中 `chunk_id`、`hash_type`、`expected` 与 `actual`。成功读取的 `restore_finished` 单独计量解压和校验。批量作业对应的传输与本地处理事件为 `fetched` 和 `processed`。

批量 DEBUG 明细最多排队 128 条，按批次交给应用处理器。队满时 `diagnostics_dropped` 和进度中的 `dropped_events` 报告丢弃量，慢处理器可能延迟任务收尾。应用应自行设置输出、采样和保存策略。业务进度来自回调，成功与失败由返回值和异常决定。

## 原生异常

常规坏输入通过 `ManifestError` 返回。原生 panic 表示内部异常。PyO3 边界可能抛出 `PanicException`，读取工作线程会将该情况交还等待者并标为 `native_panic`。进程崩溃或 Worker 中止后可能丢失最后一批事件。遇到这类异常应保留最后一个操作标识和与二进制匹配的调试材料。

以下 PowerShell 命令从当前源码建立带符号的独立开发 wheel。调试时将它安装到隔离环境。保留该轮的 wheel、对应原生模块、符号文件、源代码版本和锁文件。

```powershell
uv sync --locked --all-extras
$env:RUST_BACKTRACE = "full"
uv run --locked --all-extras maturin build --profile diagnostic --locked -i python -o .temp/native-debug/wheels
Get-FileHash -LiteralPath target/diagnostic/_native.dll, target/diagnostic/_native.pdb
```

Windows 上记录实际加载的 `.pyd` 的 SHA-256，调试器加载 PDB 时核对二进制记录的 GUID 与 Age。其他平台保留相同构建的原生库及其调试符号。不同 profile 或重新编译得到的符号可能无法匹配。浏览器使用单独的 [Web 调试构建](web.md)，通过 `build.wasmSha256` 和失败帧核对位置。

提交复现材料前，保留操作系统、架构、运行时、包版本、构建标识、清单 ID、阶段、区间、错误字段与重现步骤。删除令牌、签名参数、Cookie、完整本机路径和文件正文。原生调用栈可能包含源码路径，发送前单独检查。
