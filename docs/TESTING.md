# 测试、安装与性能验证

从项目根目录执行。Python 包使用 Maturin 和 PyO3，开发环境需要 CPython 3.11+、uv、Rust stable 和平台 C/C++ 构建工具。使用 Web 时另需 Node.js 24、npm 和 `wasm32-unknown-unknown`。运行网络样本前先看数据量与输出路径。

与 league-tools 联合开发时，每次开始或恢复工作先按[开发入口](../AGENTS.md#开发入口)核对两个工作树和共同约定。检查[文件区间源](reader.md)的变化时，从 `Manifest.open()` 接到 `WAD.from_source()`，核实实际加载的两份原生扩展。下方的 `--all-extras` 仅启用 `edge`。两个独立包的[组合验证](#双库离线验证)单独运行。

## 日常离线检查

```sh
uv lock --check
uv sync --locked --all-extras
uv run --locked --all-extras ruff check
uv run --locked --all-extras pytest -q
cargo fmt --all --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
```

首次准备环境可能需要下载依赖。pytest 默认使用离线输入，两个实网测试分别由环境变量启用。原生行为主要通过 Python 和 Web 的实际绑定检查，Cargo 命令同时核对工作区构建。范围明确时可只运行相关文件，例如 `uv run --locked --all-extras pytest -q tests/test_reader.py`。

`uv sync` 跟踪项目的 Python 元数据、Cargo 清单、锁文件以及 Python 扩展所用 Rust 源码。切换工具链或怀疑本机仍加载旧扩展时，先退出正在使用该模块的 Python 进程，执行 `uv sync --locked --all-extras --reinstall-package riotmanifest`。常规 Python 修改无需重新编译。

```sh
rustup target add wasm32-unknown-unknown
npm --prefix web ci --ignore-scripts
npm --prefix web run build
npm --prefix web test
npm --prefix web run size
npm pack ./web --dry-run --ignore-scripts
```

Web 普通构建输出到 `web/dist`，调试构建和体积统计见 [Web 文档](web.md)。原生符号与脱敏材料见[诊断说明](diagnostics.md)。

验证[共享区间重试](web.md#共享区间的有限重试)时，可用本地 16.24 LCU 清单 `02E01938AE89B069` 及 Bundle `4149FE4D28F76484` 的原始压缩区间 `[8789855, 8797599)`。第二个参数只含该段的 7,744 字节。脚本核对输入摘要，用 Node Zstd 独立展开作为读取预期，模拟 161 字节短读、共享取消、限流、超时、永久错误和坏内容。无需把原件放入版本库。

```powershell
node web/scripts/retry.mjs <清单文件> <压缩区间文件> [解包后的包根目录]
```

省略包目录时使用 `web/dist`。仅显式追加 `--online` 时另向 Riot CDN 读取同一区间，结果与故障注入分开报告。

## 从源码包安装

```sh
uv build --no-sources
uv run --locked --all-extras python scripts/native_notices.py --check
```

`uv build` 先生成源码包，再从源码包构建本机 wheel。源码包保留共享的 Cargo 工作区和锁文件，wheel 只装 Python 包、对应平台的原生扩展、类型声明和元数据。Rust 依赖更新后，用 `python scripts/native_notices.py` 重新生成第三方声明并核对变更。Web 包的声明在打包时独立生成。

下面用 PowerShell 确认安装的是本次构建的文件。已有多个平台的 wheel 时按实际平台指定文件名。

```powershell
$version = uv version --short
$wheel = (Get-Item -Path "dist/riotmanifest-$version-cp311-abi3-win_amd64.whl").FullName
uv run --isolated --no-project --python 3.11 --with $wheel python -I .github/scripts/check_wheel.py $version
uv run --isolated --no-project --python 3.12 --with "${wheel}[edge]" python -I .github/scripts/check_wheel.py $version --extra edge
```

检查版本、ABI 标签、原生模块、类型声明、许可证和第三方声明、依赖隔离及截断清单的错误字段。CI 在独立环境安装 wheel 后运行 pytest。发布工作流另行校验标签与 main 的关系，并为 Windows、Linux 和 macOS 构建 wheel。开发快照不能触发正式发布。

### Apple Silicon 构建与重试

[macOS ARM64 工作流](../.github/workflows/macos-arm.yml)先请求 GitHub 机器。手动运行主工作流时，`arm_queue_minutes` 可设为 1 至 60，默认 5。只有首次排队超时、确认取消且从未分配机器时，才请求一次 Codemagic M2。两处执行同一份[构建脚本](../.github/scripts/arm_build.sh)。GitHub 核对提交、SHA-256、文件集合和 ARM64 架构后再归集。已开始的编译、测试或校验失败会停止发布。

从 Codemagic 取回的 `macos-arm-release.zip` 先按运行尝试编号保存到 GitHub Actions 的 `codemagic-raw-<编号>`，后续核验失败也可下载排查。该归档未经验证，不参与 PyPI 发布。使用附注标签发布时，Codemagic 有时返回标签对象 ID。此时还要核对远端同名标签的对象 ID 和它最终指向的工作流提交。归档中的 `source-commit.txt` 仍须匹配实际发行提交。

启用时，默认分支须包含调度工作流。在 GitHub 设置环境 `macos-arm-retry` 的等待时间为 120 分钟。使用 M2 时，在 Codemagic 个人账户关联本仓的 [codemagic.yaml](../codemagic.yaml)，在 GitHub Actions 配置变量 `CODEMAGIC_APP_ID` 和密钥 `CODEMAGIC_API_TOKEN`。缺少令牌、免费分钟耗尽或 M2 排队 30 分钟仍未启动时，回到 GitHub，每隔至少两小时重试，最多三次。未配置等待时间时脚本拒绝提前重试。Codemagic 只负责编译和验证，上传权限仍在 GitHub。

手动发布时，工作流所在提交可以晚于标签。Mac 构建机检出主任务核实的标签提交，用 CPython 3.12 隔离安装并运行 `check_wheel.py`。Intel 仍由原矩阵构建。五个 wheel 与源码包齐全后才上传。

## 双库离线验证

仅联调时需要两份安装包。先各自在本仓构建对应平台的 wheel，下面接续上面的 PowerShell 变量。显式设置测试辅助模块和脚本路径，不把任一仓库的 `src` 放到搜索路径上。

```powershell
$ltVersion = uv version --directory ../league-tools --short
$lt = (Get-Item -LiteralPath "../league-tools/dist/league_tools-$ltVersion-cp310-abi3-win_amd64.whl").FullName
uv run --isolated --locked --only-group dev --python 3.11 --with $wheel --with $lt python -I -m pytest -q -o 'pythonpath=tests scripts' scripts/wad/tests
```

切换到 3.15 时替换 `--python` 的值。组合测试用内存中的 RMAN、WAD 和本地输出目录，验证条目读取、来源失效、目录比较、显式传入两份清单、BIN 回填和落盘保护。开发中也可执行 `uv run --isolated --locked --with ../league-tools python -I -m pytest -q -o "pythonpath=tests scripts" scripts/wad/tests`。

## 固定的真实 RMAN

[共享样本表](../scripts/manifest_samples.json)保留清单 SHA-256、结构预期、目标区间和期望字节。原始文件可从 `https://lol.secure.dyn.riotcdn.net/channels/public/releases/<ID>.manifest` 获取。四份清单共约 62 MiB，五个区间另需 13,443 字节 Bundle 正文，重试和 HTTP 开销另计。

| 清单 ID | 版本 | 文件 | 物理分片 | 有序引用 | 缺省参数文件 |
| --- | --- | ---: | ---: | ---: | ---: |
| `02E01938AE89B069` | LCU 16.24 | 196 | 97,833 | 171,421 | 115 |
| `65F094ADF9A65AD2` | GAME 16.3 | 4,720 | 1,183,956 | 1,600,778 | 254 |
| `BA80B75282F55531` | GAME 16.4 | 4,720 | 540,896 | 1,255,383 | 4,466 |
| `71598DE0893FA296` | GAME 16.24 | 4,057 | 619,778 | 1,280,203 | 3,836 |

```sh
uv run --locked --all-extras python scripts/check_manifest_samples.py --online
npm --prefix web run smoke
```

Python 也可用 `--samples <目录>` 仅读本地清单。附加 `--bundles <目录>` 可在本地读取完整 Bundle 的指定位置，附加 `--online` 则只从 CDN 读取缺少本地来源的部分。Web 的 `smoke` 为显式联网检查。

需要连同当前版本配对和 WAD 提取一起验证时，使用下面的命令。

```sh
uv run --isolated --locked --with ../league-tools python scripts/check_manifest_samples.py --online --game
```

`--game` 先查询 EUW 的实时 LCU / GAME 配对，输出版本和清单地址。随后复用固定的 GAME 16.4 样本，按需提取 Annie 的 `skin0.bin` 到 `skin100.bin`。允许部分编号不存在，至少要有 3 个非空结果，失败项按错误码汇总。这一步需要同级 league-tools 3.0，实时清单和皮肤读取流量另计。传入 `--samples` 只复用固定清单，实时配对仍需联网。

Python 对照 2.10.7 的全部物理记录和每个文件的引用顺序。分片摘要按小端 `<QQQII` 编码 Bundle ID、Chunk ID、压缩偏移、压缩长度和展开长度。文件摘要按完整路径排序，保留长度、语言、链接、引用数及每个文件的有序分片摘要。真实区间的字节来自独立解压。缺省和显式参数的差异另用 `tests/rman_sample.py` 构造不同算法的参数表验证。不要从待验实现重新生成预期值。

## 下载、修复与跨版本更新

```sh
uv run --locked --all-extras python scripts/e2e_update_real.py
```

固定 16.3 和 16.4 两代 GAME 清单，验证仅检查、首次安装、单字节损坏修复、失败不推进状态和 HKDF → BLAKE3 的增量更新。每步使用真实目标分片和独立 SHA-256 检查四个中文 WAD。可传 `--samples <目录>` 复用原始清单，Bundle 仍需网络。默认在 `.temp/update-real/` 下建立新目录，或用 `--output` 指定尚未存在的目录。请勿传入实际安装目录。

## 规划与下载基准

以下命令假设本地已有 `71598DE0893FA296.manifest`。第一条只创建计划，无需 Bundle 和磁盘预分配。第二条仅下载一个版本文件，使用独立的新输出路径。

```sh
uv run --locked --all-extras python scripts/bench_downloader.py 71598DE0893FA296.manifest --flag '' --pattern '.*' --plan-only
uv run --locked --all-extras python scripts/bench_downloader.py 71598DE0893FA296.manifest --flag '' --pattern '^compat-version-metadata\.json$' --rounds 3 --keep-output
```

下载基准默认把报告写入 `.temp/download-bench/result.json`，保留的下载文件位于同目录的 `files/`。单独运行 `scripts/select_cdn_ip.py` 时，节点探测报告默认写入 `.temp/cdn-probe/report.json`。

`--dry-run` 也只输出计划。用 `--flag zh_CN --pattern '\.wad\.client$' --max-files 3` 限制真实样本。省略 `--flag` 的默认筛选为 `ja_JP`。比较 `--gap-tolerance`、`--full-bundle-threshold`、`--bundle-urls` 和 `--concurrency` 时固定其余参数，记录设备、版本、节点、输入、轮次及缓存状态。

区分纯规划时间、请求数、有效压缩字节、合并间隙、实际响应体和最终展开量。端到端吞吐包含写盘。作业 P50、P95 和 P99 用于观察重试及尾部等待，样本很少时只看实际耗时。

### 可选联网测试

以下为 Bash 示例。用环境变量控制测试当次的样本，避免误跑全部中文 WAD。测速测试会查询实时 GAME 版本，默认目标为 512 MiB。传输对照的 `both` 顺序轮换 aiohttp 和 urllib3 并核对输出。选择 `rust` 或 `all` 时需外部实验模块 `RIOT_TRANSPORT_NATIVE_MODULE`，发行包不提供 Rust HTTP 后端。

```sh
RIOT_PERF_RUN=1 RIOT_PERF_TARGET_MB=32 uv run --locked --all-extras pytest -q -s tests/test_manifest_download_speed.py
RIOT_TRANSPORT_BENCH_RUN=1 RIOT_TRANSPORT_MODE=both RIOT_TRANSPORT_ROUNDS=2 RIOT_TRANSPORT_PATTERN='/(Akshan|Alistar|Rammus)\.zh_CN\.wad\.client$' uv run --locked --all-extras pytest -q -s tests/test_downloader_transport_compare.py
```

## 版本与包内路径

[版本检查示例](game.md#检查已有清单)给出 16.5 的固定 EUW1 Windows LCU / GAME 清单。核对 BIN 回填时，可指定单个 Akshan 中文 WAD。

```sh
uv run --isolated --locked --with ../league-tools python scripts/test_wad_diff_with_bin_report.py --target-wad DATA/FINAL/Champions/Akshan.zh_CN.wad.client --max-skin-id 0
```

默认从 CDN 获取 GAME 16.3 和 16.4 清单，按需读取条目，向 `.temp/wad-diff/` 写入 `manifest.json`、`wad.json` 和 `timing.json`。已有本地清单时用 `--old-manifest` 和 `--new-manifest` 指定路径。选择 `download_root_wad` 会下载完整根包，流量和磁盘需求见[差异分析](diff.md)。
