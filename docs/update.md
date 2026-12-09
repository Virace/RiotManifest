# 增量更新参考

本文件说明基于本地校验与状态存档的增量更新流程，完整签名与字段表见 [API.md](./API.md#2-增量更新与状态存档)。

核心入口：
- `ManifestUpdater` — 单清单增量更新 / 修复
- `SyncTarget` / `sync_many` — 多清单联合同步（共享 worker 池与统一进度流）
- `SyncMode` / `FileAction` / `UpdateResult` — 同步模式与结果模型
- `ManifestArchive` / `InstalledState` — `.rman/` 状态存档管理

## 与直接下载的区别

- **`PatcherManifest.download_files_concurrently()`**：无状态下载，不读写 `.rman/` 状态，也不删除旧文件。
- **`ManifestUpdater.sync()`**：受管理增量同步，会复用本地已有数据、仅下载缺失 chunk，并默认维护 `.rman/installed.json` 记录已确认落盘的文件，以便后续快速跳过未变化文件和安全清理过期文件。

同步时的单文件处理逻辑：

| 本地情况 | 行为 |
|---|---|
| 目标文件不存在 | 全量下载 |
| 目标文件已存在（未记录在安装状态中，或清单显示已变更） | 按新清单 chunk 偏移逐块校验本地数据，命中复用、缺失补洞下载 |
| 清单显示未变化、已记录在当前安装状态中，且本地普通文件大小一致 | 直接快速跳过，不重复读取校验 |

校验采用固定偏移比对：按新清单中每个 chunk 的文件偏移读取本地对应位置并核对哈希（不做滑动窗口搜索）。只要块位置未变即可命中，通常能复用版本间绝大多数数据。

## 快速上手

```python
import asyncio
from riotmanifest import ManifestUpdater, PatcherManifest


async def main() -> None:
    manifest = PatcherManifest(
        "https://lol.secure.dyn.riotcdn.net/channels/public/releases/CB3A1B2A17ED9AAB.manifest",
        path="./out",
    )
    updater = ManifestUpdater(manifest)

    files = list(manifest.filter_files(flag="zh_CN", pattern="wad.client"))
    result = await updater.sync(files)

    print(f"下载 {result.downloaded_bytes} 字节，复用 {result.reused_bytes} 字节")


if __name__ == "__main__":
    asyncio.run(main())
```

首次运行没有历史状态时，会自动对已存在文件执行“逐块校验 + 缺口下载”；成功后将清单与本次确认的文件写入 `.rman/installed.json`。后续对同一清单分批同步其他文件时会累积记录，不会把一次部分同步误记为完整安装。

## `ManifestUpdater`

### 构造参数

- `manifest`：目标（新）清单，其 `path` 即输出根目录。
- `old_manifest`：可选旧清单（路径 / URL / `PatcherManifest` 实例）。不传时自动从 `<output>/.rman/installed.json` 加载。注意：仅传 `old_manifest` 只提供 diff 提示，只有同时命中本地受管文件记录的路径才允许快速跳过、移动或删除。
- `archive`（keyword-only，默认 `True`）：是否在输出目录读写 `.rman/` 存档。设为 `False` 时完全不接触 `.rman/`，不执行跳过、移动或清理，适合输出目录不由本库管理的场景。

### `sync(...)`

- `files`：目标文件列表（如 `filter_files` 的结果）；`None` 表示全部文件。
- `mode`：同步模式，见下方 [`SyncMode`](#syncmode)。
- `remove_deleted`（默认 `True`）：是否删除旧清单有、新清单不再需要的受管文件（含移动后的旧路径）。**只删除安装状态中明确记录的受管路径，不会碰目录里的陌生文件。** 设为 `False` 时保留磁盘文件，但新状态不再继续管理它们。
- `concurrency_limit` / `progress_callback` / `progress_interval_seconds`：透传给下载调度器。

返回 `UpdateResult`。部分文件失败时**不抛异常**：失败文件记入 `failed`，bundle 失败详情记入 `failures`，对应旧文件保持原样，且本轮不执行清理、不更新 `installed.json`。

## 多清单联合同步 `sync_many`

需要同时同步多个清单（例如 LCU + GAME）时，使用 `sync_many` 共享同一个下载 worker 池和一条按字节加权的全局进度流：

```python
from riotmanifest import SyncTarget, sync_many

results = await sync_many(
    [
        SyncTarget(manifest=manifest_lcu, files=files_lcu),
        SyncTarget(manifest=manifest_game, files=files_game, archive=False),
    ],
    concurrency_limit=16,           # 全局并发，缺省取各清单上限的最大值
    progress_callback=on_progress,  # 跨清单合计的单一进度流
)
```

- 返回与 `targets` 顺序一致的 `list[UpdateResult]`；某个目标失败只影响该目标自身结果与存档。
- 每个清单保持独立的输出根与 `.rman/` 存档设置（`archive` / `old_manifest` 可分别指定）。

> **输出根目录要求**：清单内路径相对各自产品的原生安装根，**不同清单不可共用同一输出目录**。例如国服客户端将 LCU 放在 `LeagueClient\` 子目录下，同步 LCU 清单应以 `<游戏根>\LeagueClient` 为输出根，GAME 清单以 `<游戏根>` 为输出根，否则会把 LCU 文件错写到游戏根目录。

## 进度事件生命周期

`progress_callback` 收到的 `DownloadProgress` 覆盖整个同步过程，按 `phase` 区分阶段（各阶段内部 `total` / `finished` 口径自洽）：

| 层 | `phase` | 含义 | `total` / `finished` 口径 |
|---|---|---|---|
| 编排层 | `verify` | 本地逐 chunk 校验进度（周期上报 + 结束快照） | `jobs`=待校验文件数；`bytes`=解压域字节 |
| 编排层 | `plan_ready` | 计划确定，下载总量已知（包括总量为 0） | `jobs`=bundle 作业数；`bytes`=压缩域字节 |
| 调度层 | `start` / `tick` / `bundle_completed` / `bundle_failed` / `completed` / `failed` | 网络下载批次 | `jobs`=bundle 作业数；`bytes`=压缩域字节 |
| 编排层 | `finalize` | staging 提交与清理开始 | 同 `plan_ready`，`finished == total` |
| 编排层 | `sync_completed` / `sync_failed` | 全程终态（最后一条事件） | 同 `plan_ready`，`finished == total` |

要点：
- 标准顺序：`verify` → `plan_ready` → 下载阶段 → `finalize` → `sync_completed` / `sync_failed`。
- `plan_ready` 与下载阶段口径完全一致，可直接用来初始化下载进度条分母；无内容需下载时也会发出（总量为 0），便于区分“尚未开始”和“无需下载”。
- `FORCE_FULL` 跳过校验，无 `verify` 事件；`VERIFY_ONLY` 顺序为 `verify` → `plan_ready` → `sync_completed`，无下载与 `finalize`。
- 失败明细以下载阶段事件与最终 `UpdateResult`（`failed` / `failures`）为准。

## `SyncMode`

| 模式 | 行为 |
|---|---|
| `AUTO`（默认） | 受管且未变化的文件按类型/大小快速跳过，其余逐 chunk 验证补洞。快速跳过能发现缺失或截断，但无法发现同大小内容损坏；怀疑损坏请用 `REPAIR` |
| `REPAIR` | 关闭文件级快速跳过，对全部目标逐 chunk 验证并补齐缺口 |
| `VERIFY_ONLY` | 仅验证并报告缺失字节，不下载、不写盘、不改存档（dry-run） |
| `FORCE_FULL` | 跳过本地验证，强制全量重新下载 |

## `UpdateResult` 关键字段

- `actions`：`dict[str, FileAction]`，计划阶段动作（`SKIP` / `PATCH` / `NEW` / `MOVE` / `REMOVE`）。
- `committed_files`：本轮实际经 staging 原子提交到目标路径的文件清单。完全命中跳写的 `PATCH`、`REMOVE` 及下载失败文件不计入；统计“实际更新了哪些文件”应使用此字段而非 `actions`。
- `downloaded_bytes` / `reused_bytes` / `missing_bytes`：解压域下载字节、本地复用字节、未补齐缺口字节。
- `removed`：实际删除的旧路径列表。
- `failed` / `failures`：下载失败的文件路径列表，以及 bundle 维度失败详情（底层异常沿 `failure.error.__cause__` 保留）：

```python
for failure in result.failures:
    print(f"bundle {failure.bundle_id:016X}: {failure.error}")
    print(f"  底层原因: {failure.error.__cause__!r}")
```

- `verify_only`：本次是否为 `VERIFY_ONLY` 运行。

## 哈希校验细节

- 清单中部分文件未显式声明哈希类型（`hash_type=0`），但 `chunk_id` 仍是内容哈希；校验时会自动尝试支持的哈希算法，命中即复用。
- Riot 跨版本迁移哈希算法（如 HKDF 迁移到 BLAKE3）时，`chunk_id` 会整体变化；内部 diff 采用 `strict` 模式确保不漏检，同时本地校验仍能按内容复用未变化的块。

## 本地状态与磁盘布局

不依赖数据库，全部状态保存在输出目录内：

```text
<output>/.rman/installed.json              当前安装状态指针
<output>/.rman/manifests/<ID>.manifest     清单原文存档（仅保留当前与上一份）
<output>/<file>.rman-tmp                   下载时的临时文件（staging）
```

- **原子写入**：所有写盘先落入 `.rman-tmp`，整文件就绪后原子替换到目标路径，中断或失败不会损坏已有文件。峰值额外磁盘占用约等于当前正在写入的单个文件大小。
- **状态格式（schema 2）**：与 Go 项目 `RiotManifestGo` 共享同一格式，两个工具指向同一目录时状态可互认。`files` 字段为排序去重、统一使用 `/` 的 manifest 相对路径：

  ```json
  {
    "schema": 2,
    "manifest_id": "037EC59D5BD7C5D3",
    "manifest_file": "manifests/037EC59D5BD7C5D3.manifest",
    "source": "https://example.invalid/releases/037EC59D5BD7C5D3.manifest",
    "updated_at": "2026-07-29T12:00:00Z",
    "files": [
      "Config/description.json",
      "DATA/FINAL/Maps/Shipping.wad.client"
    ]
  }
  ```

- **旧版状态兼容**：读取到旧版 schema 1 状态（不含 `files` 列表）时，仍可复用其旧清单作 diff 提示，但首次会逐文件校验而不直接跳过或删除；同步成功后自动升级写入 schema 2。
- **跨版本继承**：升级到新清单时，仅继承内容未变化、仍存在于新清单且磁盘大小正常的受管文件；已变更但本轮未选中的旧文件留在磁盘，不会被新状态误记为已更新。

## 日志与 diff 联动

- 开启 `DEBUG` 日志后，每个 bundle 作业完成会记录 `bundle_id`、`bytes`、`elapsed`、`speed`、`retries`，可按 `record["name"].startswith("riotmanifest")` 路由到独立日志文件排查波动。
- `ManifestUpdater` 内部直接复用 `diff_manifests` 计算变更；如需单独导出资源变更清单（JSON），直接调用 [`diff_manifests`](./diff.md) 即可。

## 致谢

本模块的校验与同步语义（chunk 固定偏移校验、`hash_type` 自动探测与模式划分）参考了 [moonshadow565/rman](https://github.com/moonshadow565/rman) 的实现。
