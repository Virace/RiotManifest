# 应用如何按需读取 WAD

RiotManifest 与 league-tools 3.0 分别构建和安装。前者提供固定清单中的文件，后者通过 `WAD.from_source` 借用文件源。应用选择版本、根包和语言包，决定输出路径。只处理清单时，安装 RiotManifest 基础包即可。

下面的直接调用只需两份 3.0 包。开发中可在本仓根目录执行 `uv run --isolated --locked --with ../league-tools python`，使用同级工作树。也可以按[双库离线验证](TESTING.md#双库离线验证)选择两份本地 wheel。

## 直接读取一条语音

固定 GAME 16.24 的清单 ID，从亚索英文包读取一条 WEM。示例会访问 CDN。

```python
from league_tools import WAD, WPK
from riotmanifest import Manifest

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
name = "DATA/FINAL/Champions/Yasuo.en_US.wad.client"
path = "assets/sounds/wwise2016/vo/en_us/characters/yasuo/skins/base/yasuo_base_vo_audio.wpk"

with (
    Manifest(url, expected_id=0x71598DE0893FA296) as manifest,
    manifest.open(name) as source,
    WAD.from_source(source) as wad,
):
    snapshot = wad.snapshot()
    with WPK(wad.open_entry(wad.get_entry(path))) as media:
        wem = media.read_wem(133696230)
    print(manifest.stats.requests, manifest.stats.transferred_bytes)

print(snapshot.file_count, len(wem))  # 24 11331
```

`get_entry` 只接受唯一命中。缺失时抛出 `KeyError`，重复时抛出 `ValueError`。需要自己消歧时，用 `wad.find_entries(path)` 查看全部匹配。类型 0 可直接读指定区间，类型 4 按需解压子块，其他压缩类型可能需要完整解压一条记录。传输量还取决于 RMAN 的分片边界和缓存命中情况。

## 从旧提取器迁移

3.0 移除了 `riotmanifest[wad]`、`riotmanifest.extractor` 及专用构造方法。调用方显式管理清单和文件源。

| 旧入口 | 现在的做法 |
| --- | --- |
| `build_game_extractor`、`build_lcu_extractor` | [先配对](game.md#按区域发现清单)，再用 `pair.game.open()` 或 `pair.lcu.open()` |
| `WADExtractor(source, **options)` | `Manifest(source, expected_id=..., **options)`，已知 ID 时显式传入 |
| `open_wad(name)` | `manifest.open(name)` 获取源，再交给 `WAD.from_source(source)` |
| `get_wad_header(name)` | `wad.snapshot()` 导出独立目录，两版用 `old_snapshot.diff(new_snapshot, paths=...)` 比较 |
| `open_entry(name, path)` | `wad.open_entry(wad.get_entry(path))`，读取完整并校验的字节可用 `wad.read_entry(entry)` |
| 批量提取、两版报告与路径回填 | 仓库的 [scripts/wad](../scripts/wad/) 调用示例，见下文和[差异分析](diff.md#diff_wad_headers) |

`WAD.from_source` 退出时释放自己的窗口，调用方仍可复用文件源。源、父窗口或清单提前关闭时，活动目录和条目读取会报 `read/closed`，即使命中缓存。已经导出的快照和独立字节继续有效。换版后重新打开清单、文件和 WAD。多次查询共享同一份清单的分片缓存，用 `cache_bytes=0` 关闭热缓存。

## 批量提取与失败明细

[提取示例](../scripts/wad/extract.py)随仓库提供，不进入任一发行包。下面的代码可放在本仓 `scripts/` 下执行，或把 `wad/` 示例放在应用自己的脚本旁。

```python
from riotmanifest import Manifest
from wad.extract import extract_files

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
wad = "DATA/FINAL/Champions/Yasuo.wad.client"
path = "data/characters/yasuo/skins/skin0.bin"

with Manifest(url, expected_id=0x71598DE0893FA296, cache_bytes=64 << 20) as manifest:
    result = extract_files(manifest, {wad: [path]})
    payload = result.files[wad][path]
    for failure in result.failures:
        print(failure.code, failure.stage, failure.retryable)
    if payload is not None:
        print(len(payload))
```

建议提供清单完整路径，仅给文件名或忽略大小写时必须唯一匹配。`result.files` 保留输入的两层路径。缺失、目录损坏、下载或解码失败时，对应值为 `None`，其余条目继续处理。`result.failures` 中每个 `ExtractionFailure` 都有 `wad`、`path`、`code`、`stage`、`retryable` 和 `context`。

`extract_files_to_disk(manifest, targets, output_dir)` 按 `<输出目录>/<WAD 文件名>/<包内路径>` 写入，复用 `riotmanifest.downloader.staging` 的路径校验和原子提交。写盘时拒绝绝对路径、设备名、目录越界和途经符号链接或 Windows 重解析点的路径。同一批的多个目标如果落在相同路径或互为父子，所有冲突项都会失败。安全的条目独立原子替换，成功项返回绝对路径。需要完整 WAD 时，使用 `await manifest.download([wad], output_dir)`。
