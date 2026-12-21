# 按需读取 WAD

在仓库根目录执行 `uv sync --locked --extra wad`，然后从 `riotmanifest.extractor` 导入 `WADExtractor`。清单查询、版本发现和文件级差异分析只需基础安装。

## 直接读取一条语音

以下示例使用固定的 GAME 清单，通过 WAD 条目流打开 WPK，再按媒体 ID 读取一条 WEM。中文资源位于 `zh_CN` 语言包，包内路径沿用该版本 BIN 记录的 `en_US`。

```python
from league_tools.formats import WPK

from riotmanifest import Manifest
from riotmanifest.extractor import WADExtractor

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
wad = "DATA/FINAL/Champions/Yasuo.zh_CN.wad.client"
wpk = "ASSETS/Sounds/Wwise2016/VO/en_US/Characters/Yasuo/Skins/Base/Yasuo_Base_VO_audio.wpk"

with Manifest(url, expected_id=0x71598DE0893FA296) as manifest, WADExtractor(manifest) as extractor:
    with extractor.open_entry(wad, wpk) as stream, WPK(stream) as media:
        wem = media.read_wem(1578307795)
        print(len(wem))  # 16074
    print(manifest.stats.requests, manifest.stats.transferred_bytes)
```

`Manifest` 负责定位并校验 RMAN 分片。`league-tools` 解析 WAD 目录和条目压缩格式。类型 0 可直接读取指定区间，类型 4 按所需子块解压。单独压缩为一个流的条目可能需要先完整解压。实际传输量还受 RMAN 分片边界和缓存命中情况影响。

## 选择读取入口

| 方法 | 返回结果和有效期 |
|---|---|
| `get_wad_header(wad_file)` | `WADHeader` 目录快照。离开上下文后仍可检查 `version`、`files` 和 `get_hash(path)` |
| `open_wad(wad)` | 在 `with` 内使用 `league_tools.formats.WAD`，适合在同一个目录中打开多个条目 |
| `open_entry(wad, path)` | 在 `with` 内使用支持 `read`、`seek` 和 `tell` 的条目流。`path` 可传包内路径或整数路径哈希 |
| `extract_files(wad_file_paths)` | `ExtractionResult[bytes]`，完整读取指定条目，适合少量 BIN、JSON 等小文件 |
| `extract_files_to_disk(wad_file_paths, output_dir)` | `ExtractionResult[Path]`，逐条写入 `<output_dir>/<WAD 文件名>/<包内路径>` |

传入 WAD 时优先使用清单完整路径。仅给文件名或忽略大小写时必须能唯一匹配。前三个方法也接受所属清单的 `File`。同一包内如果一个哈希命中多个条目，`open_entry` 会报告歧义。使用 `open_wad` 后可通过 `archive.find_entries(path)` 查看全部匹配并自行选择。

## 批量提取与失败明细

```python
from riotmanifest.extractor import WADExtractor

url = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/71598DE0893FA296.manifest"
wad = "DATA/FINAL/Champions/Yasuo.wad.client"
path = "data/characters/yasuo/skins/skin0.bin"

with WADExtractor(url, cache_bytes=64 << 20) as extractor:
    result = extractor.extract_files({wad: [path]})
    payload = result.files[wad][path]
    for failure in result.failures:
        print(failure.code, failure.stage, failure.retryable)
    if payload is not None:
        print(len(payload))
```

`result.files` 保留输入的两层路径。缺失、目录损坏、下载或解码失败时，对应值为 `None`，其余条目继续处理。`result.failures` 中每个 `ExtractionFailure` 都有 `wad`、`path`、`code`、`stage`、`retryable` 和 `context`。写盘时拒绝绝对路径、设备名、目录越界和途经符号链接或 Windows 重解析点的路径。同一批的多个目标如果落在相同路径或互为父子，所有冲突项都会失败。安全的条目独立原子替换，成功项返回绝对路径。需要在首个失败时停止，可直接使用 `get_wad_header` 或 `open_entry` 并捕获 `ManifestError`。

## 生命周期与缓存

- `WADExtractor(manifest)` 借用现有 `Manifest`，提取器退出后清单仍可用。可在同一清单上复用已验证的分片，通过 `manifest.stats` 查看传输量、命中次数和缓存字节数。
- `WADExtractor(source, **options)` 接受清单路径、URL 或 RMAN 字节。文件名包含完整 16 位十六进制清单标识时，默认使用这个标识校验输入。显式 `expected_id` 优先。它把 `bundle_urls`、`range_source`、`cache_bytes`、`max_retries` 等选项传给新建的 `Manifest`，退出时关闭清单。传入现有清单时，应在创建清单时设置这些选项。
- 需要完整 WAD 落盘时，在异步函数中调用 `await manifest.download([wad], output_dir)`。只想比较目录或回填 BIN 引用，可使用 [WAD 差异分析](./diff.md#diff_wad_headers)。

3.0 的提取器复用清单缓存。原来的 `cache_stats()`、`clear_cache()`、独立预取阈值和缓存条目数选项已移除。用 `cache_bytes=0` 关闭已验证分片的热缓存，或关闭拥有该缓存的 `Manifest` 释放资源。
