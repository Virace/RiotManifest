# RiotManifest

[![PyPI](https://img.shields.io/pypi/v/riotmanifest?logo=pypi&logoColor=white)](https://pypi.org/project/riotmanifest/)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/riotmanifest?logo=pypi&logoColor=white)](https://pypi.org/project/riotmanifest/)
[![Release Workflow](https://github.com/Virace/RiotManifest/actions/workflows/python-publish.yml/badge.svg)](https://github.com/Virace/RiotManifest/actions/workflows/python-publish.yml)
[![GitHub Release](https://img.shields.io/github/v/release/Virace/RiotManifest?logo=github)](https://github.com/Virace/RiotManifest/releases)

面向 Riot manifest（RMAN）的解析、并发下载、增量更新、WAD 按需提取与差异分析工具。

- [安装](#安装)
- [30 秒上手](#30-秒上手)
- [常见任务](#常见任务)
- [实践建议](#实践建议)
- [文档导航](#文档导航)
- [维护者](#维护者)
- [感谢](#感谢)
- [许可证](#许可证)

## 安装

```bash
pip install riotmanifest
```

如需启用可选的边缘 IP 优选层（见 [docs/edge.md](docs/edge.md)）：

```bash
pip install riotmanifest[edge]
```

## 30 秒上手

最常用的下载入口是 `PatcherManifest`：

```python
import asyncio
from riotmanifest import PatcherManifest


async def main() -> None:
    manifest = PatcherManifest(
        "https://lol.secure.dyn.riotcdn.net/channels/public/releases/CB3A1B2A17ED9AAB.manifest",
        path="./out",
        bundle_urls=[
            "https://lol.dyn.riotcdn.net/channels/public/bundles/",
            "https://lol.secure.dyn.riotcdn.net/channels/public/bundles/",
        ],
    )

    files = list(manifest.filter_files(flag="zh_CN", pattern="wad.client"))
    await manifest.download_files_concurrently(files)


if __name__ == "__main__":
    asyncio.run(main())
```

默认并发为 `16`。`bundle_urls` 为可选参数，传入多个等价镜像地址时会自动分摊请求并在重试时切换域名；单一地址可继续用 `bundle_url`。更多下载策略参数见 [docs/manifest.md](docs/manifest.md)。

## 常见任务

### 1. 批量下载 manifest 中的文件

- 入口：`PatcherManifest`
- 适合批量拉取 `wad.client`、语言包、配置文件
- 无状态下载：不读写本地状态目录 `.rman/`，也不清理目录内其他文件

### 2. 增量更新 / 修复本地文件

```python
from riotmanifest import ManifestUpdater

updater = ManifestUpdater(manifest)
result = await updater.sync(files)
print(result.downloaded_bytes, result.reused_bytes)
```

- 本地已有文件会逐 chunk 校验复用，仅下载缺失或变化部分
- 默认在输出目录维护 `.rman/installed.json`，记录受管文件以加速跳过与清理，不会动目录内陌生文件；传入 `archive=False` 可关闭状态管理
- 需要同时同步多个清单（如 LCU + GAME）并汇总统一进度时，使用 `sync_many`
- 详见 [docs/update.md](docs/update.md)

### 3. 从 WAD 中按需提取少量文件

```python
from riotmanifest import PatcherManifest, WADExtractor

manifest = PatcherManifest(manifest_url, path="")
extractor = WADExtractor(manifest)

data = extractor.extract_files(
    {
        "DATA/FINAL/Champions/Ahri.wad.client": [
            "data/characters/ahri/skins/skin0.bin",
        ]
    }
)
```

详见 [docs/extractor.md](docs/extractor.md)。

### 4. 比较两个版本的 manifest / WAD 差异

```python
from riotmanifest import diff_manifests, diff_wad_headers

manifest_report = diff_manifests(old_manifest, new_manifest, flags="zh_CN", pattern="wad.client")
changed_wads = [entry.path for entry in manifest_report.changed]
wad_report = diff_wad_headers(manifest_report=manifest_report, target_wad_files=changed_wads)
```

详见 [docs/diff.md](docs/diff.md)。

### 5. 获取指定 LoL 区域当前可用的一对 LCU / GAME manifest

```python
from riotmanifest import LeagueManifestResolver

resolver = LeagueManifestResolver()
pair = resolver.resolve_manifest_pair("EUW")

print(str(pair.version))  # 例如 16.5
print(pair.lcu.url)
print(pair.game.url)
```

> 默认匹配模式为 `VersionMatchMode.IGNORE_REVISION`（同补丁内选不高于 LCU build 的最新 GAME）。Riot 线上常出现 GAME 与 LCU 错峰更新的情况，`STRICT` 仅建议在要求 EXE / DLL build 完全一致时使用；需要同补丁最新 GAME 可改用 `PATCH_LATEST`。详见 [docs/game.md](docs/game.md)。

### 6. 识别单个或两个 LoL manifest 的类型与版本

```python
from riotmanifest import LeagueManifestInspector

inspector = LeagueManifestInspector()

manifest = inspector.inspect_manifest(
    "https://lol.secure.dyn.riotcdn.net/channels/public/releases/79CFFE595C2B0C01.manifest"
)
print(manifest.artifact_group)           # game
print(manifest.version.display_version)  # 16.5.7511533

pair = inspector.inspect_pair(
    "https://lol.secure.dyn.riotcdn.net/channels/public/releases/8E78E3C2EFDB30F0.manifest",
    "https://lol.secure.dyn.riotcdn.net/channels/public/releases/79CFFE595C2B0C01.manifest",
)
print(str(pair.version))  # 16.5
```

> `LeagueManifestInspector` 仅根据清单文件内容判断类型与版本，不依赖当前线上配置，也不验证上游来源可信度。当前 `riotmanifest.game` 仅支持英雄联盟（LoL）。

## 实践建议

### 下载

- 默认并发 `16` 在大多数网络环境下即可打满带宽；弱网或机械硬盘环境可降到 `8~12`。
- 只下载单个或少量文件时受请求延迟主导，速率低于批量下载属正常现象。
- 建议配置 `bundle_urls` 双镜像域名，提升容错并支持重试跨域名切换。
- 遇到劣质边缘节点或 DNS 异常时段，可启用可选的边缘 IP 优选层（见 [docs/edge.md](docs/edge.md)）。

### 日志与错误处理

- 库内日志默认关闭，不会污染调用方输出。
- 排查问题时可开启：`from loguru import logger; logger.enable("riotmanifest")`，级别说明见 [docs/manifest.md](docs/manifest.md#日志)。
- 结构化失败详情直接读取 `DownloadBatchError.failures` 或 `UpdateResult.failures`，无需解析日志。

### WAD 提取与差异分析

- `WADExtractor` 适合从 WAD 中按需提取少量小文件；单个 WAD 需要提取大量文件时，先下载完整 WAD 再本地解包通常更快。
- 差异分析推荐按 `diff_manifests` → `diff_wad_headers` → `resolve_wad_diff_paths` 逐层深入；路径回填默认推荐 `extractor` 模式。

### LoL 清单解析

- `region` 优先传 `EUW`、`KR`、`PBE` 等主区域名（兼容 `EUW1` / `PBE1`）。
- `str(pair.version)` 默认输出补丁号（如 `16.5`）；完整版本可读取 `pair.version.lcu.display_version` 或 `pair.version.game.display_version`。
- 旧类名 `RiotGameData` 仍保留为兼容别名（会触发 `FutureWarning`），计划在 `v3.0.0` 移除。

## 文档导航

- [docs/API.md](docs/API.md)：完整 API 参考（签名、参数、返回值与模型字段）
- [docs/manifest.md](docs/manifest.md)：Manifest 解析与并发下载
- [docs/update.md](docs/update.md)：增量更新、进度事件与本地状态
- [docs/extractor.md](docs/extractor.md)：WAD 按需提取
- [docs/diff.md](docs/diff.md)：Manifest / WAD 差异分析与路径回填
- [docs/game.md](docs/game.md)：LoL 清单解析、检查与版本匹配
- [docs/edge.md](docs/edge.md)：可选边缘 IP 优选层
- [docs/TESTING.md](docs/TESTING.md)：测试、真实冒烟与基准脚本

## 维护者

**Virace**

- GitHub: [Virace](https://github.com/Virace)
- Blog: [孤独的未知数](https://x-item.com)

## 感谢

- [@CommunityDragon](https://github.com/CommunityDragon/CDTB), **CDTB**
- [@moonshadow565](https://github.com/moonshadow565/rman), **rman**：增量更新的验证与同步语义参考了该项目的实现

## 许可证

[GPLv3](LICENSE)
