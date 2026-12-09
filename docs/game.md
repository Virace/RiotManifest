# LoL 清单解析与检查参考

本文件说明 `riotmanifest.game` 面向英雄联盟（LoL）的两套工具，完整方法签名与字段表见 [API.md](./API.md#5-lol-清单解析与检查)。

- **`LeagueManifestResolver`**：从 Riot 官方接口获取指定区域当前可用的 LCU / GAME 清单并按规则配对。
- **`LeagueManifestInspector`**：根据已有 manifest 文件或 URL 识别类型（`lcu` / `game` / `unknown`）和版本，不依赖线上配置。

源码位置：
- [src/riotmanifest/game/factory.py](../src/riotmanifest/game/factory.py)
- [src/riotmanifest/game/inspection.py](../src/riotmanifest/game/inspection.py)
- [src/riotmanifest/game/metadata.py](../src/riotmanifest/game/metadata.py)

## 区域参数 `region`

调用 `LeagueManifestResolver` 时只需统一传一个 `region`（例如 `EUW`、`KR`、`BR`、`PBE`），内部会自动映射到对应的 LCU `patchline`、客户端配置 ID 和 GAME `version-set`。

- **推荐写法**：正式服传主区域名（`EUW`、`KR`、`NA`、`BR` 等），测试服传 `PBE`。
- **别名兼容**：`EUW1 -> EUW`、`NA1 -> NA`、`BR1 -> BR`、`EUN1 -> EUNE`、`JP1 -> JP`、`TR1 -> TR`、`PBE1 -> PBE` 等常见平台后缀也会自动归一化。
- **动态列表**：当前实际可用区域来自 Riot `clientconfig` 接口，调用 `resolver.available_regions()` 即可获取最新列表。
- **不可用标识**：历史路由或大区聚合名（如 `PH2`、`TH2`、`SEA`）不在官方 patchline 配置中，传入会抛出 `RegionConfigNotFoundError`。

## 上游数据源与边界

- **LCU 配置**（`clientconfig.rpg.riotgames.com`）：提供当前各区域 LCU 清单地址、区域别名以及对应的 GAME `version-set`。精确 LCU 版本通过读取清单内的 `LeagueClient.exe`（macOS 回退 `Info.plist`）提取。
- **GAME 候选**（`sieve.services.riotcdn.net`）：按 `version-set` 返回当前滚动窗口内的少量 GAME 发布版本（并非完整历史库）。
- **Inspector 边界**：只根据清单自身内容得出类型与版本结论，不验证 URL 是否来自官方，也不要求该清单属于当前线上版本。

## 版本匹配模式（`VersionMatchMode`）

Riot 线上发布经常出现“GAME 先更新、LCU 稍后更新”的窗口期，且 `sieve` 只保留滚动窗口内的少量候选。按需求选择匹配模式：

| 模式 | 匹配规则 | 适用场景 |
|---|---|---|
| `IGNORE_REVISION`（默认） | 同补丁（`major.minor`）内选不高于 LCU build 的最新 GAME 候选 | 下载 WAD、语言包、贴图、音频等资源，避免拿到超前于 LCU 的 GAME build |
| `PATCH_LATEST` | 同补丁内直接选最新 GAME 候选（可能高于 LCU build） | 明确需要当前同补丁最新 GAME 资源 |
| `STRICT` | LCU 与 GAME 的 `normalized_build` 必须完全一致 | 要求 EXE / DLL / build 级严格对齐（线上窗口期可能抛 `ConsistentGameManifestNotFoundError`） |

## 统一版本显示模式（`VersionDisplayMode`）

`pair.version`（`ResolvedVersion`）支持按模式格式化输出：

| 模式 | `str(pair.version)` 示例 | 说明 |
|---|---|---|
| `IGNORE_REVISION`（默认） | `16.5` | 补丁号 |
| `LCU` | `16.5.751.8496` | 四段点分版本号 |
| `GAME` | `16.5.7511533` | 三段紧凑版本号 |

可随时通过 `pair.version.with_display_mode(VersionDisplayMode.GAME)` 切换显示格式，或直接读取 `pair.version.lcu` / `pair.version.game`（`VersionInfo`）。

## 常用示例

### 获取当前可用的一对 LCU / GAME 清单

```python
from riotmanifest import LeagueManifestResolver

resolver = LeagueManifestResolver()
pair = resolver.resolve_manifest_pair("EUW")

print(pair.region)
print(str(pair.version))
print(pair.lcu.url)
print(pair.game.url)
```

### 指定匹配模式或仅获取版本号

```python
from riotmanifest import LeagueManifestResolver, VersionMatchMode

resolver = LeagueManifestResolver()

# 仅获取版本号
version = resolver.resolve_version("EUW")
print(str(version))

# 获取 PBE 同补丁最新 GAME
pair = resolver.resolve_manifest_pair("PBE", match_mode=VersionMatchMode.PATCH_LATEST)
```

### 直接基于区域构造 `WADExtractor`

```python
resolver = LeagueManifestResolver()
lcu_extractor = resolver.build_lcu_extractor("EUW")
game_extractor = resolver.build_game_extractor("EUW")
```

### 检查已有清单的类型与版本

```python
from riotmanifest import LeagueManifestInspector

inspector = LeagueManifestInspector()

# 单个清单
ref = inspector.inspect_manifest(
    "https://lol.secure.dyn.riotcdn.net/channels/public/releases/example.manifest"
)
print(ref.artifact_group)  # "lcu" / "game" / "unknown"
print(ref.version.display_version if ref.version else "unknown")

# 任意顺序传入两个清单配对
pair = inspector.inspect_pair(first_manifest, second_manifest)
print(pair.match_reason, str(pair.version))
```

## Inspector 的识别与版本提取规则

- **类型判定**：
  - `game`：清单包含 `content-metadata.json` 或 `League of Legends.exe`
  - `lcu`：清单包含 `LeagueClient.exe` 或 `Contents/LoL/LeagueClient.app/Contents/Info.plist`
  - `unknown`：未命中上述特征
  - 同时命中两侧特征时抛出 `ManifestInspectionError`
- **版本提取优先级**：
  - GAME：`content-metadata.json` → `League of Legends.exe`
  - LCU：`LeagueClient.exe` → macOS `Info.plist`

## 错误类型

均继承自 `LeagueManifestError`：

- `RegionConfigNotFoundError`：指定 `region` 无可用配置或缺少 GAME `version-set`
- `LcuVersionUnavailableError`：无法从 LCU 清单提取精确版本
- `ConsistentGameManifestNotFoundError`：未找到满足 `match_mode` 规则的 GAME 清单（或双清单版本不兼容）
- `ManifestInspectionError`：清单类型冲突，或 `inspect_pair` 无法组成一对 LCU + GAME

## 已弃用接口与迁移（计划 `v3.0.0` 移除）

以下 2.x 旧名称目前仍保留兼容（其中类与方法会发出 `FutureWarning`），新代码请迁移：

| 旧接口 / 别名 | 推荐替代 |
|---|---|
| `RiotGameData` | `LeagueManifestResolver` |
| `LiveManifestPair` | `ResolvedManifestPair` |
| `RiotGameDataError` | `LeagueManifestError` |
| `PatchlineConfigNotFoundError` / `LiveConfigNotFoundError` | `RegionConfigNotFoundError` |
| `available_lcu_regions()` | `available_regions()` |
| `latest_lcu(region)` | `get_lcu_manifest(region)` 或 `resolve_manifest_pair(region)` |
| `latest_game(region)` | `resolve_manifest_pair(region, match_mode=VersionMatchMode.PATCH_LATEST)` |

迁移示例（无需再分别传 `EUW` 和 `EUW1`）：

```python
# 旧写法
# resolver.load_lcu_data()
# resolver.load_game_data(regions=["EUW1"])
# lcu = resolver.latest_lcu("EUW")
# game = resolver.latest_game("EUW1")

# 新写法
resolver = LeagueManifestResolver()
pair = resolver.resolve_manifest_pair("EUW")
```
