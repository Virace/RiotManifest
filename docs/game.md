# LoL 清单发现与版本检查

在仓库根目录执行 `uv sync --locked` 即可查询区域、检查清单和匹配版本。`riotmanifest.game` 提供两个入口。

- `LeagueManifestResolver` 读取 Riot 的客户端配置和 GAME 发布列表，按区域解析当前可用的一对 LCU 与 GAME 清单。
- `LeagueManifestInspector` 根据指定的清单路径或 URL 识别类型和版本。该入口不查当前区域配置，适合复核历史版本。

## 按区域发现清单

```python
from riotmanifest.game import LeagueManifestResolver, VersionDisplayMode

resolver = LeagueManifestResolver()
print(resolver.available_regions())
pair = resolver.resolve_manifest_pair("EUW")
print(pair.region, pair.version, pair.match_reason)
print(pair.lcu.manifest_id, pair.game.manifest_id)
print(pair.version.with_display_mode(VersionDisplayMode.LCU))
```

传入 `EUW`、`KR`、`BR` 或 `PBE` 等主区域名即可。区域别名由 Riot `clientconfig` 提供，常见的 `EUW1`、`BR1`、`PBE1` 也能映射到对应主区域。`available_regions()` 首次使用时加载配置。调用 `load_lcu_data()` 会刷新映射并清空旧的 GAME 候选缓存。

只需要 LCU 地址时，调用 `resolver.get_lcu_manifest("EUW")`。此时还没有读取精确版本，返回的 `ManifestRef.version` 为空。`resolver.list_game_candidates("EUW")` 可以查看 Sieve 当前发布窗口内的候选。

如果配对后还要读取 LCU，使用以下入口可省掉第二次 LCU 清单下载。

```python
with resolver.open_pair_with_lcu("EUW", cache_bytes=64 << 20) as (pair, lcu):
    print(pair.version, lcu.manifest_id)
    with lcu.open("LeagueClient.exe") as source:
        print(source.size)
```

`open_pair_with_lcu` 使用与 `resolve_manifest_pair` 相同的匹配和显示参数，其他选项（如 `range_source`、`expected_id`）交给本次 LCU 引用的 `open`。版本从本次清单读取，不使用按 URL 保存的版本缓存。上下文持有清单及其分片缓存，配对失败或退出时关闭。GAME 仍可用 `pair.game.open()` 独立打开。

常规配对后直接调用 `pair.lcu.open()` 或 `pair.game.open()`。每次打开都会创建一份清单，无需重新查询区域或配对。要让多次读取共享分片缓存，可以在同一个 `with` 中打开多个文件。

```python
with pair.game.open(cache_bytes=64 << 20) as manifest:
    with manifest.open("DATA/FINAL/Champions/Yasuo.wad.client") as source:
        print(source.size, source.read_at(0, 4))
```

`ManifestRef.open()` 按引用保存的 16 位十六进制 ID 校验 RMAN 头。即使本地文件使用自定义名称，检查后原路径换成另一份清单也会报 `open/version_mismatch`。引用没有完整 ID 时可用 `expected_id` 补充；与已有 ID 冲突会抛出 `ValueError`。其余读取选项与 [Manifest](API.md) 相同。应用可把文件源直接交给 [league-tools 读取 WAD](extractor.md)。

浏览器跨域读取 GAME 的 Sieve 接口会被 CORS 拦截。网页可以[直接填写清单 ID](web.md#从原始清单开始)，也可以由 Node.js 或 Python 后端查询后提供 `pair.game.manifest_id` 对应的十六进制字符串。详见 [Web 版本查询限制](web.md#在网页中发现-game-版本)。

### 匹配与显示

`resolve_manifest_pair`、`resolve_version` 和 `inspect_pair` 默认使用 `VersionMatchMode.IGNORE_REVISION`。各模式都会先查找完全一致的 `normalized_build`。没有精确匹配时再根据模式处理。

| `VersionMatchMode` | 无精确匹配时的行为 |
|---|---|
| `IGNORE_REVISION` | 在同一补丁内选择不高于 LCU build 的最新 GAME 候选 |
| `PATCH_LATEST` | 选择同一补丁内最新的 GAME 候选，允许高于 LCU build |
| `STRICT` | 抛出 `ConsistentGameManifestNotFoundError` |

```python
from riotmanifest.game import LeagueManifestResolver, VersionMatchMode

resolver = LeagueManifestResolver()
version = resolver.resolve_version("PBE", match_mode=VersionMatchMode.PATCH_LATEST)
print(version.lcu.normalized_build, version.game.normalized_build)
```

`pair.version` 是 `ResolvedVersion`。`with_display_mode` 返回另一个显示视图，保留参与配对的两个 `VersionInfo`。

| `VersionDisplayMode` | `str(pair.version)` 示例 |
|---|---|
| `IGNORE_REVISION`（默认） | `16.5` |
| `LCU` | `16.5.751.8496` |
| `GAME` | `16.5.7511533` |

## 检查已有清单

```python
from riotmanifest.game import LeagueManifestInspector

base = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/"
inspector = LeagueManifestInspector()
pair = inspector.inspect_pair(
    base + "8E78E3C2EFDB30F0.manifest",
    base + "79CFFE595C2B0C01.manifest",
)
print(pair.lcu.version.exe_version, pair.game.version.metadata_version)
# 16.5.751.8496 16.5.7511533
```

`inspect_manifest(source)` 返回单个 `ManifestRef`，清单标识取自 RMAN 头，保留 16 位大写十六进制。清单地址或本地文件名带完整 16 位十六进制标识时，还会在解压前校验头部标识。自定义名称的清单无需遵循这种命名规则。`inspect_pair(first, second)` 接受任意顺序的一份 LCU 与一份 GAME 清单。

| 类型 | 文件特征与读取顺序 |
|---|---|
| `game` | 优先读取 `content-metadata.json`，文件缺失时读取 `League of Legends.exe` |
| `lcu` | 优先读取 `LeagueClient.exe`，文件缺失时读取 `Contents/LoL/LeagueClient.app/Contents/Info.plist` |
| `unknown` | 未命中上述任一文件，`version` 为 `None` |

清单只记录文件索引。即使使用本地清单，提取版本也可能访问 Bundle。Windows 客户端从文件尾向前分窗口查找 UTF-16 的 `ProductVersion` 或 `FileVersion`，找到版本就停止，无需指定安装目录。`system.yaml` 的补丁号仅供诊断，无法替代精确 build。

### 复用已打开的清单

Python 开发版 `3.2.0.dev0` 支持 `inspect_open`。应用已经从上传的 RMAN 字节或指定 ID 打开清单时，直接传入它，版本读取沿用该清单的区间源、校验和缓存。调用后仍可继续读取普通文件。清单由应用关闭。

```python
from riotmanifest import Manifest
from riotmanifest.game import LeagueManifestInspector


def inspect_game(raw: bytes, source, path: str):
    with Manifest(raw, range_source=source) as manifest:
        result = LeagueManifestInspector().inspect_open(manifest)
        if result.artifact_group != "game" or result.version is None:
            raise ValueError("需要带精确版本的 GAME 清单")
        with manifest.open(path) as stream:
            return result.version.normalized_build, stream.read_at(0, 4)
```

`ManifestInspection` 只包含 `artifact_group`、16 位大写十六进制 `manifest_id` 和 `version`。检测 LCU 用同一入口。无特征时返回 `unknown` 和 `None`，载体损坏或读取失败会抛出异常。要保存可重新打开的路径或 URL 引用，使用上面的 `inspect_manifest`。

需要复用应用持有的只读窗口或检查取消信号时，可提供同步回调。下面的 `streams` 由调用方持有，按文件名保存从本清单打开的完整 `FileSource`。只关闭临时窗口。

```python
def inspect_with_windows(manifest, streams, check_cancelled):
    def read_at(file, offset, length):
        check_cancelled()
        source = streams[file.name]
        if source.version != (manifest.manifest_id, file.index, 0, file.size):
            raise ValueError("窗口与目标文件不符")
        with source.window(offset, length) as window:
            return window.read()

    return LeagueManifestInspector().inspect_open(manifest, read_at=read_at)
```

回调接收目标 `File` 和文件内的偏移、长度，负责确保来源与内容已验证。返回值必须是等长的 `bytes`。短读或超长报 `read/short_read`，回调抛出的取消或读取错误原样传递，不改用默认来源重试。

### 处理失败

区域和版本错误都继承自 `LeagueManifestError`。

- `RegionConfigNotFoundError` 表示指定区域缺少配置或 GAME version-set。
- `LcuVersionUnavailableError` 表示无法读出精确的客户端版本。
- `ConsistentGameManifestNotFoundError` 表示没有符合规则的 GAME 候选或给定两份清单的版本不兼容。
- `ManifestInspectionError` 表示清单同时具有两类特征、传入了错误的配对组合或内容元数据损坏。

读取清单或 Bundle 时发生的 `ManifestError` 保留 `code`、`stage`、`retryable` 与 `context`，可以直接检查这些字段。

## 从 2.x 迁移

3.0 移除了之前标记弃用的名称。以下类型从 `riotmanifest.game` 导入。

| 旧名称 | 3.0 用法 |
|---|---|
| `RiotGameData` | `LeagueManifestResolver` |
| `LiveManifestPair` | `ResolvedManifestPair` |
| `RiotGameDataError` | `LeagueManifestError` |
| `PatchlineConfigNotFoundError` / `LiveConfigNotFoundError` | `RegionConfigNotFoundError` |
| `available_lcu_regions()` | `available_regions()` |
| `latest_lcu(region)` | `get_lcu_manifest(region)` 或 `resolve_manifest_pair(region).lcu` |
| `latest_game(region)` | `list_game_candidates(region)` 或 `resolve_manifest_pair(region).game` |
