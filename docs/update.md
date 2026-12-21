# 增量更新与修复

`ManifestUpdater` 按目标版本的分片位置验证本地数据，只取回缺口。需要把多个产品的下载放进同一个并发池时，使用 `sync_many`。只想完整下载指定文件、完全不读写安装状态时，可以直接调用 [`Manifest.download`](manifest.md)。

## 预估流量并同步

```python
import asyncio
from pathlib import Path

from riotmanifest import Manifest
from riotmanifest.update import ManifestUpdater, SyncMode


async def main() -> None:
    source = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/BA80B75282F55531.manifest"
    with Manifest(source) as manifest:
        updater = ManifestUpdater(manifest, Path("game"))
        files = ["DATA/FINAL/Champions/Alistar.zh_CN.wad.client"]
        estimate = await updater.sync(files, mode=SyncMode.VERIFY_ONLY)
        print(estimate.incomplete_files, estimate.missing_bytes, estimate.planned_bytes)

        result = await updater.sync(files)
        print(result.committed_files, result.downloaded_bytes, result.reused_bytes)
        for failure in result.failures:
            print(failure.paths, failure.error.stage, failure.error.code)
        for name, error in result.cleanup_failures.items():
            print(name, error.code, error.context.get("errno"))


if __name__ == "__main__":
    asyncio.run(main())
```

`files` 接受逻辑路径或属于该清单的 `File` 对象，传 `None` 表示全部文件。更新器按首次出现的顺序去重，跳过清单链接。重复使用一次筛选的结果时，先把 `manifest.filter_files(...)` 的迭代器转为列表。

### 同步模式

| `SyncMode` | 读取与写入行为 |
| --- | --- |
| `AUTO` | 默认。已受管文件的内容标识和本地元数据均未变化时直接跳过，其余执行固定位置验证 |
| `REPAIR` | 逐片验证全部选中文件，修复损坏、截断、缺失或多余的内容 |
| `VERIFY_ONLY` | 只读本地目标，不请求 Bundle、不创建目录、不变更状态或读取旧清单。即使没有网络传输缺口，也应检查 `incomplete_files` |
| `FORCE_FULL` | 忽略本地内容，重新获取所有已选普通文件 |

怀疑磁盘损坏时使用 `REPAIR`。快速跳过只检查上次记录的内容标识和当前文件大小、设备号、文件身份与时间戳。元数据未变的内容损坏仍可能被跳过。

`verify_file_chunks(file, path)` 是单文件的同步只读入口，返回 `exists`、`complete`、`reused_bytes`、`missing_bytes`。例如空文件缺失、文件正文正确但尾部多出若干字节时，`missing_bytes` 可以为零，`complete` 仍为假。

### 原生验证和写入

Rust 按新清单中的逻辑偏移读取本地文件，用目标算法校验每个分片。跨版本算法切换会使旧摘要失效，但相同位置的实际内容仍可能命中。相同分片出现在多个位置时，每个位置独立核对。下载时同一清单内的相同需求合并传输，解压校验后写入所有目标。

文件省略参数索引且存在有效第 0 项时采用该项。参数表缺失、显式越界和未知算法分别报告 `missing_parameters`、`invalid_parameter`、`unsupported_hash`，阶段为 `parameters`。无法验证的数据不计为命中。

## 安装状态和文件保护

`ManifestUpdater(manifest, output_dir, *, old_manifest=None, archive=True)` 直接接收安装目录。默认在该目录维护 `.rman/installed.json`。若只使用本地校验和补洞，可以传 `archive=False`，此时不访问状态目录，不依据历史记录跳过、移动或清理文件。

3.0 的 schema 3 记录清单 ID、更新时间以及已确认文件的相对路径、文件身份、校验算法、有序分片摘要和分片长度。读取覆盖范围的公开入口如下。

```python
from riotmanifest.update import ManifestArchive

state = ManifestArchive("game").load_installed()
if state is not None:
    print(state.manifest_id, state.files)
```

- 状态仅覆盖已确认的文件。同一版本分批同步时会累积覆盖。切换版本时，未选中文件只有在内容标识和本地元数据仍匹配时才继承。
- 旧版、未知或损坏的状态不授予管理权限。首次成功同步后写入新格式。更新器不再存放原始 RMAN、清单 URL 或完整本机路径，也不清理历史 `.rman/manifests/` 目录。
- `old_manifest` 可传清单、路径、URL 或字节，在缺少受管信息时帮助区分新增文件和可能的改名。它本身不授权跳过、移动或删除。只有显式指定的同步目标可能被替换。
- `remove_deleted=True` 默认启用。成功后，仅清理已从新清单消失、仍符合原文件身份且正文重新验证通过的旧受管路径，包括移动源。这个范围由两版清单及受管记录决定，**不会因只同步部分文件而缩小**。不希望清理旧文件时传 `remove_deleted=False`，旧路径留在磁盘上并退出管理。
- 每个重建目标使用同目录独占的 `.rman-*.rman-tmp`。本地命中会在复制时再次验证，下载部分按分片解压校验，再逐文件原子替换。预留空间应覆盖本批所有需要重建的文件。文件、临时文件或状态在收尾前被替换时可能收到 `target_changed`、`staging_changed` 或 `state_changed`。
- 发生下载错误时，该目标的失败文件保留原件，其他已成功文件可以提交。只要该目标出现失败，就不推进其安装状态，也不清理其旧文件。单清单提交失败抛出 `ManifestError`，已经原子替换的其他文件不会被回滚。
- 安装状态写入成功后，若系统拒绝删除已确认的旧文件，`cleanup_failures` 按原相对路径提供错误和系统错误码。旧文件仍在磁盘上，后续不会自动重试。处理前请确认该文件确实不再需要且未被其他程序修改。

## 多清单共享下载

```python
from riotmanifest.update import SyncTarget, sync_many

results = await sync_many(
    [
        SyncTarget(lcu_manifest, "client", files=lcu_files),
        SyncTarget(game_manifest, "game", files=game_files, archive=False),
    ],
    concurrency=16,
    progress_callback=on_progress,
)
```

返回值顺序与 `targets` 一致。各清单独立管理文件、失败和安装状态。默认共享并发上限取各清单设置中的最大值。相同 Bundle ID 在不同清单中仍分别读取。

不同清单不能共用输出根。允许使用独立的产品子目录，例如游戏根和其中的 `LeagueClient/` 目录，但父清单不能写入或清理子清单的范围。路径冲突、验证参数异常或无法完成准备时，会在网络传输前中止。下载失败或收尾阶段的文件提交错误按目标分别报告，其他目标仍可提交。

## 如何解读结果

| `UpdateResult` 字段 | 单位或意义 |
| --- | --- |
| `operation_id` | 关联本次验证、传输、提交、诊断和失败记录 |
| `actions` | 计划操作。跳过 `SKIP`、本地验证及补洞 `PATCH`、新增 `NEW`、复用原路径内容 `MOVE`、过期 `REMOVE` |
| `committed_files` | 实际原子替换的相对路径，按选择顺序去重。完全命中且无需重建的 `PATCH` 不在其中 |
| `planned_bytes` | 压缩域的预计传输量，包含合并间隙 |
| `transferred_bytes`、`requests`、`retries` | 实际传输正文字节数、请求次数和重试次数 |
| `downloaded_bytes` | 通过下载补齐且已提交的展开字节数，按写入位置分别累计 |
| `reused_bytes` | 本地固定位置命中的展开字节数，不包含快速跳过的文件 |
| `missing_bytes` | 仅验证时的展开缺口，或下载后仍未提交的缺口 |
| `verify_only`、`incomplete_files` | 是否仅验证，以及只读校验发现的不完整文件 |
| `failed`、`failures` | 未提交的失败文件、带清单和作业归属的结构化失败明细。安装状态错误可能没有对应文件，应检查 `failures` |
| `removed`、`cleanup_failures` | 已清理的过期路径（不含移动源）及未能清理的原路径和原因 |

## 进度与排错

`sync` 和 `sync_many` 均接受 `progress_callback` 和 `progress_interval_seconds`。回调可同步或异步，周期默认 1 秒，设为 `None` 或非正值关闭周期事件。同步模式和网络任务决定具体的事件序列。

1. `verify` 按文件和展开字节汇总原生校验进度。强制全量或无待验证文件时略过。
2. `plan_ready` 给出压缩传输量与作业数。只读验证也会报告，未实际发送的作业不计成功。
3. 存在下载任务时发送 `start`、`tick`、`bundle_completed` 或 `bundle_failed`，网络阶段以 `completed` 或 `failed` 结束。
4. `finalize` 表示开始提交和状态更新，仅验证会略过。
5. 全程终态为 `sync_completed`、`sync_failed` 或 `sync_cancelled`。取消时停止后续写入并等待已启动的工作线程释放句柄，未提交的临时文件由本轮清理。已完成的原子替换不会回滚。

日志默认静默。可通过 `logging.getLogger("riotmanifest.update")` 和 `logging.getLogger("riotmanifest.downloader")` 分别跟踪更新和传输事件，用 `operation_id` 关联。程序应直接读取 `failure.error.code`、`stage`、`retryable` 和 `context`；失败详情不依赖日志。

真实版本验证可按 [测试说明](TESTING.md) 单独运行 `scripts/e2e_update_real.py`。固定 16.3 和 16.4 的四个中文 WAD，同步检查文件正文 SHA-256 以及目标版本分片校验结果。
