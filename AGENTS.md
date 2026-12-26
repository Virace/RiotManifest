# RiotManifest

## 开发入口

- 每次开始或恢复开发，先在本仓和同级 `../league-tools` 核对 `git status --short --branch`、HEAD 和对方近期相关提交，检查暂存、未暂存及未跟踪变化。读双方 `AGENTS.md`，一次检查覆盖两仓。
- 两仓共用 PyManifest 文档区的 `specs/joint-development.md`。在本仓根目录执行 `python "$HOME/.agents/scripts/resolve_project_document_root.py" --project .`，从返回的 `document_root` 读取该文件，按「当前对接状态」核对增量。涉及对方的接口、依赖或行为时，交付前复查对方最新变化、验证受影响的组合并更新同一份记录。无法核实时说清缺口，独立工作照常推进。
- 常规开发在 `test` 分支进行，验证后通过 `test` 到 `main` 的 PR 合入。范围明确的小型热修复可在 `main` 上处理。提交、推送、创建 PR 和发布分别按用户授权执行。
- 项目入口见 [README.md](README.md)，验证命令见 [docs/TESTING.md](docs/TESTING.md)。

## 3.0 实现约束

- RMAN 2.0 / 2.1 解析、索引、区间规划和校验规则集中在 `crates/rman-core`，保持无 I/O。原生执行放在 `rman-native`，由 `rman-python` 接入 Python。浏览器通过 `rman-wasm` 使用同一核心，传输、解压、缓存和 Worker 调度由 `web/` 负责。
- Python 支持 CPython 3.11+，以 Maturin 和 PyO3 构建 `riotmanifest._native`（abi3）。不恢复纯 Python 回退或 2.x 适配层。提供通用文件区间源，WAD / BIN 格式和目录比较由 league-tools 维护，跨库编排由应用负责。两库独立构建和安装。跨库示例和组合测试放在 `scripts/wad/`，不随包分发。`edge` 保持可选。公共接口变动同步检查类型声明和 [API 文档](docs/API.md)。
- 区间采用左闭右开语义，Web 的 64 位字段使用 `bigint`。保留长度、范围和分片内容校验，按 `code` 和 `stage` 报告错误。Web 只读，应用传入清单，浏览器跨域查询 GAME 版本有 [CORS 限制](docs/web.md#在网页中发现-game-版本)。
- 修改[更新器](docs/update.md)时保留只读验证、原件保护和逐文件原子替换。目标失败时不推进其安装状态或清理旧文件。旧版及损坏状态不能授权跳过校验、移动或删除文件。

## 验证与输出

- 按改动范围选择检查，pytest 和 Web 单元测试默认离线。共享核心变更需核对 Python 和 Web 两端。涉及格式兼容时用[固定样本](scripts/manifest_samples.json)验证，不从待验实现刷新预期。实网检查显式运行，入口放在 `scripts/` 或 `web/scripts/`。
- 构建产物按工具链保留在 `target/`、`dist/` 和 `web/dist/`。临时输出放在 `.temp/<任务名>/`。不提交生成的二进制、依赖目录、清单原件或运行报告。
