# RiotManifest 3.0.0 · Python

从 2.10.7 升级时，请先迁移调用代码和安装状态。此版本只发布 Python 包，Web 包独立维护。

## 升级前

- 使用 CPython 3.10 或更高版本。Python 包通过 PyO3 调用 Rust 原生索引，支持 RMAN 2.0 和 2.1。没有兼容 wheel 的平台需要 Rust 和本机编译工具。
- 用 `Manifest(source)` 打开清单，下载时显式指定输出目录。旧类名和纯 Python 回退已移除。异常处理改用 `ManifestError.code` 和 `stage`。
- 更新器使用新安装状态。首次升级建议用 `SyncMode.VERIFY_ONLY` 只读核对已有文件，再决定下载范围。见[更新说明](update.md)。
- 移除 `wad` 扩展和 `WADExtractor`。需要 WAD、BIN 或音频解析的应用请独立安装 league-tools 3.0，按[提取示例](extractor.md)组合文件源和格式库。节点优选仍使用 `edge` 扩展。

## 读取与比较

- [文件源和借用窗口](reader.md)支持精确区间读取、分片校验与缓存。可并发调用独立的 `read_at`、访问版本和长度，普通游标操作仍需串行。
- [版本配对](game.md)可通过 `open_pair_with_lcu` 复用发现版本时打开的 LCU 清单，退出上下文时关闭。
- [文件比较](diff.md)默认保留跨算法未核实的 `unverified` 条目。有明确变化的文件仍归 `changed`，两组都能通过 `chunk_compare_skip_reason` 识别跳过原因。`target_files` 和 `flags` 的空集合不选文件，单字符串只选一项。
