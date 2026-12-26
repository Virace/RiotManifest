# RiotManifest

[![PyPI](https://img.shields.io/pypi/v/riotmanifest?logo=pypi&logoColor=white)](https://pypi.org/project/riotmanifest/)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/riotmanifest?logo=pypi&logoColor=white)](https://pypi.org/project/riotmanifest/)
[![Release Workflow](https://github.com/Virace/RiotManifest/actions/workflows/python-publish.yml/badge.svg)](https://github.com/Virace/RiotManifest/actions/workflows/python-publish.yml)
[![GitHub Release](https://img.shields.io/github/v/release/Virace/RiotManifest?logo=github)](https://github.com/Virace/RiotManifest/releases)
RiotManifest 用于查询 Riot 的 RMAN 2.0 / 2.1 清单。可以按偏移读一个 WAD 的几字节，也可以按清单下载、验证和增量更新客户端。Python 和浏览器共用 Rust 索引及区间规划。WAD、BIN 和音频容器的解析由 [league-tools](https://pypi.org/project/league-tools/) 负责。

**Python 3.0 与 2.x 接口不兼容。** 升级前请阅读[3.0.0 发布说明](docs/release-3.0.0.md)和[迁移指南](#从-2x-迁移)。

## 从清单读取文件

使用 CPython 3.11 或更高版本，执行 `python -m pip install "riotmanifest==3.1.0"`。需要节点优选时安装 `riotmanifest[edge]==3.1.0`。使用兼容 wheel 无需本机编译。从源码构建需安装 Rust stable、平台 C/C++ 编译工具和 uv，在仓库根目录执行 `uv sync --locked`。

当前源码为 Python `3.2.0.dev0`。使用[单片校验与跨清单存储](docs/reader.md#校验和复用展开分片)、[按需多段请求](docs/reader.md#同一-bundle-的多段请求)或[从已打开的清单读取版本](docs/game.md#复用已打开的清单)时，请用这份源码或由它构建的 wheel。PyPI 的 3.1.0 尚无这些接口。

```python
from riotmanifest import Manifest

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
path = "DATA/FINAL/Champions/Yasuo.zh_CN.wad.client"

with Manifest(url, expected_id=0x71598DE0893FA296) as manifest:
    file = manifest.files[path]
    print(file.size, file.plan([(1038, 4)]).transfer_bytes)
    with file.open() as stream:
        print(stream.read_at(1038, 4).hex())  # 09ab28b5
    print(manifest.stats)
```

这次读取跨两个 RMAN 分片。打开文件时只查询索引，读取时才取覆盖目标的压缩区间，解压和验证后返回 4 字节。无需安装游戏或保存整份 WAD。原始清单的网络开销另计。

- 完全离线时使用 `Manifest("game.manifest", range_source="bundles")`，目录中使用 `<16 位大写十六进制 ID>.bundle` 文件名。
- Python 同步流、异步请求、取消和缓存见[区间读取](docs/reader.md)。读取皮肤或语音时，由应用把文件源交给 league-tools 3.0，见 [WAD 提取](docs/extractor.md)。
- 浏览器使用 [Web 包](docs/web.md)，支持本地字节、Fetch 和 Worker，64 位字段用 `bigint`。跨域响应未公开 `Content-Range` 时，默认严格模式会明确失败。
- GAME 版本接口缺少浏览器跨域许可。纯前端可[手填清单 ID](docs/web.md#从原始清单开始)，自动更新可由 [Node.js 或 Python 后端查询](docs/web.md#在网页中发现-game-版本)。

## 选择要做的操作

| 任务 | Python 入口 | 说明 |
| --- | --- | --- |
| 查语言、路径和物理分片 | `Manifest.files`、`filter_files`、`chunk_locations` | [清单与下载](docs/manifest.md) |
| 按缓存预算分批读取 | `file.plan_batches(...)`、`manifest.plan_batches(...)` | [单文件与跨文件分批](docs/reader.md#按预算分批) |
| 估算流量、完整下载 | `plan_download(manifest, files)`、`await manifest.download(files, output_dir)` | [作业规划与进度](docs/manifest.md#批量下载) |
| 仅验证、修复或增量更新 | `await ManifestUpdater(manifest, output_dir).sync(...)`、`sync_many` | [状态和原件保护](docs/update.md) |
| 比较两个版本的文件 | `diff_manifests` | [文件差异](docs/diff.md) |
| 查询 LoL 区域、版本和清单 | `LeagueManifestResolver`、`LeagueManifestInspector` | [游戏版本](docs/game.md) |
| 优选批量下载节点 | `EdgeSelector` | [边缘优选](docs/edge.md) |

## 从 2.x 迁移

- 用 `Manifest(source)` 打开清单，下载时显式传入输出目录。文件和分片是绑定到原生索引的只读视图。没有纯 Python 回退或旧类名适配层。
- 游戏入口从 `riotmanifest.game` 导入。基础安装可独立解析、读取、比较、下载和更新。节点优选可另装 `edge`。3.0 移除了 `wad` 扩展和 `WADExtractor`，批量提取和 [BIN 路径回填](docs/diff.md#diff_wad_headers) 见仓库里的[双库调用示例](scripts/wad/)。
- 用 `ManifestError.code` 和 `.stage` 判断失败，用进度回调显示传输和复用量。日志使用标准库 `logging`，默认静默。见[日志与排错](docs/diagnostics.md)。
- 3.0 使用新的安装状态。旧记录无法授权跳过验证、移动或删除文件。首次迁移建议先运行 `SyncMode.VERIFY_ONLY`，了解缺口后选择同步范围。见[更新说明](docs/update.md)。

## 开发与构建

| 目录 | 用途 |
| --- | --- |
| `crates/rman-core/` | Python 与 Web 共用的 RMAN 索引、区间规划和校验规则 |
| `crates/rman-native/`、`crates/rman-python/`、`src/riotmanifest/` | 原生执行、PyO3 绑定和 Python 公共接口 |
| `crates/rman-wasm/`、`web/` | Wasm 绑定和 TypeScript 读取器，包含 Fetch、缓存和 Worker |
| `tests/`、`web/test/`、`scripts/` | Python 测试、Web 测试、实网验证及维护脚本 |

在仓库根目录执行以下命令。

```sh
uv sync --locked --all-extras
uv run --locked --all-extras pytest -q
uv run --locked --all-extras ruff check
cargo fmt --all --check
cargo test --workspace --locked
uv build --no-sources
```

本地检查源码包可运行 `uv run --no-project --python 3.12 python -I .github/scripts/check_dist.py 版本号 sdist`，将版本号换成 `uv version --short` 的输出。检查 Windows x64 wheel 时把 `sdist` 换成 `win_amd64`。默认从 `dist/` 选择文件，另存的构建可用 `--dist 目录` 指定。脚本在隔离环境中安装所选文件，核对来源、原生模块和试装前后的 SHA-256。

在 [Package CI](https://github.com/Virace/RiotManifest/actions/workflows/package-ci.yml) 选择要验证的分支，手动勾选 `candidate`，可试装同一提交的源码包和五个 cp311-abi3 wheel。覆盖 Windows x64、manylinux2014 x86_64 / aarch64 和 macOS Intel / ARM64。查看各作业摘要中的提交、解释器、文件名和 SHA-256。试跑直接使用 GitHub 的原生运行器，仅记录结果，不上传分发包。

Apple Silicon 试跑默认使用 `macos-latest`，长时间排队时可在手动试跑中将 `candidate_arm` 选为 `macos-15`。正式发布的 Apple Silicon 排队与备用构建见[测试说明](docs/TESTING.md#apple-silicon-构建与重试)。

Web 使用 Node.js 24 和 `wasm32-unknown-unknown` 目标，通过独立的 `web-vX.Y.Z` 标签[发布到 npm](docs/web.md#发布到-npm)。

```sh
rustup target add wasm32-unknown-unknown
npm --prefix web ci --ignore-scripts
npm --prefix web run build
npm --prefix web test
npm --prefix web run size
```

根目录的 `dist/` 存放 Python wheel 和源码包。Web 构建输出到 `web/dist/`，浏览器直接加载其中的 JS 和 Wasm。需要 npm 压缩包时，在根目录已有 `dist/` 的情况下运行 `npm pack ./web --pack-destination dist --ignore-scripts`。两端编译 Rust 时共用 Cargo 的 `target/`，该目录可重新生成。实网演练、基准和差异报告默认写入 `.temp/` 下各自的子目录。

[API 参考](docs/API.md)列出模块、参数和返回类型。[测试与基准](docs/TESTING.md)说明离线验证、实网演练、安装检查和性能计量。

## 维护者

**Virace**

- GitHub: [Virace](https://github.com/Virace)
- Blog: [孤独的未知数](https://x-item.com)

## 感谢

- [@CommunityDragon](https://github.com/CommunityDragon/CDTB), **CDTB**
- [@moonshadow565](https://github.com/moonshadow565/rman), **rman**：增量更新的验证与同步语义参考了该项目的实现

## 许可证

[GPLv3](LICENSE)
