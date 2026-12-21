"""复核固定 RMAN 的结构与跨分片字节，可选实网版本配对和 WAD 提取。默认只读已有清单."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from collections import Counter
from collections.abc import Iterable
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from riotmanifest import Chunk, Manifest
from riotmanifest.utils.http_client import http_get_bytes

_BASE = "https://lol.secure.dyn.riotcdn.net/channels/public/"
_CHUNK = struct.Struct("<QQQII")
_GAME_16_4 = "BA80B75282F55531"
_MIN_SKINS = 3


def _digest(chunks: Iterable[Chunk]) -> str:
    """按 2.10.7 样本的物理记录顺序编码，每个位置都计入摘要."""
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(_CHUNK.pack(chunk.bundle_id, chunk.id, chunk.offset, chunk.compressed_size, chunk.size))
    return digest.hexdigest()


def _check(key: str, actual: object, expected: object) -> None:
    """让手动检查在解释器开启优化时也保留预期值和失败位置."""
    if actual != expected:
        raise ValueError(f"{key} 预期 {expected!r}，实际 {actual!r}")


def _check_index(manifest: Manifest, sample: dict[str, Any]) -> None:
    """分别验证物理副本和逻辑文件引用，避免两者互相抵消."""
    index = sample["index"]
    _check("fileCount", manifest.file_count, index["fileCount"])
    _check("chunkCount", manifest.chunk_count, index["chunkCount"])
    _check("referenceCount", manifest.reference_count, index["referenceCount"])
    physical = _digest(chunk for bundle in manifest.bundles for chunk in bundle.chunks)
    _check("physicalDigest", physical, index["physicalDigest"])

    files = {}
    omitted = 0
    for file in manifest.files.values():
        _check(file.name, file.hash_type, sample["hashType"])
        omitted += int(file.parameter is None)
        files[file.name] = [file.size, file.flags, file.link, file.chunk_count, _digest(file.chunks)]
    canonical = json.dumps(files, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    _check("fileDigest", hashlib.sha256(canonical).hexdigest(), index["fileDigest"])
    _check("omitted", omitted, index["omitted"])
    _check("requests", manifest.stats.requests, 0)


def _check_range(manifest: Manifest, sample: dict[str, Any]) -> None:
    """按独立解压所得结果检查真实区间，核实重复命中不产生额外请求."""
    file = manifest.files[sample["path"]]
    _check("size", file.size, sample["size"])
    span = sample["start"], sample["length"]
    _check("compressedBytes", file.plan([span]).transfer_bytes, sample["compressedBytes"])
    with file.open() as source:
        content = source.read_at(*span)
        _check(file.name, content.hex(), sample["hex"])
        before = manifest.stats.requests
        _check("cached", source.read_at(*span), content)
        _check("requests", manifest.stats.requests, before)


def _check_annie(manifest: Manifest) -> None:
    """在固定 GAME 16.4 中按需提取皮肤，允许部分编号不存在."""
    from wad.extract import extract_files

    wad = "DATA/FINAL/Champions/Annie.wad.client"
    paths = [f"data/characters/Annie/skins/skin{index}.bin" for index in range(101)]
    result = extract_files(manifest, {wad: paths})
    success = sum(1 for data in result.files.get(wad, {}).values() if data)
    failures = Counter(failure.code for failure in result.failures)
    print(f"{wad}  非空 {success}/{len(paths)}  失败原因 {dict(failures)}", flush=True)
    if success < _MIN_SKINS:
        raise RuntimeError(f"{wad} 至少需要 {_MIN_SKINS} 个非空条目，实际 {success} 个")


def _check_current_pair() -> None:
    """先核实提取示例可用，再从 EUW 发布窗口解析一对清单."""
    try:
        from league_tools import WAD
    except ModuleNotFoundError as exc:
        if exc.name != "league_tools":
            raise
        raise RuntimeError("--game 需要 league-tools 3.0，请参照 docs/TESTING.md 配置双库环境") from None
    if not hasattr(WAD, "from_source"):
        raise RuntimeError("--game 需要支持 WAD.from_source 的 league-tools 3.0")

    from riotmanifest.game import LeagueManifestResolver

    pair = LeagueManifestResolver().resolve_manifest_pair("EUW")
    print(f"EUW LCU   {pair.version.lcu.normalized_build}  {pair.lcu.url}")
    print(f"EUW GAME  {pair.version.game.normalized_build}  {pair.game.url}")


def main() -> None:
    """检查固定样本。只有显式提供 --online 时允许访问 CDN."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, help="已有的 <ID>.manifest 文件目录")
    parser.add_argument("--bundles", type=Path, help="离线 Bundle 目录，提供后同时核对区间")
    parser.add_argument("--online", action="store_true", help="允许从 CDN 读取未指定本地来源的清单或区间")
    parser.add_argument("--game", action="store_true", help="另查当前 EUW 版本并提取 Annie 皮肤，需 --online 和 league-tools 3.0")
    args = parser.parse_args()
    if args.game and not args.online:
        parser.error("--game 会查询实时版本，请同时指定 --online")
    if not args.samples and not args.online:
        parser.error("请提供 --samples 或启用 --online")
    samples = json.loads(Path(__file__).with_name("manifest_samples.json").read_bytes())
    if args.game:
        if not any(row["manifest"] == _GAME_16_4 for row in samples):
            raise ValueError(f"缺少 Annie 提取所需的 GAME 16.4 样本 {_GAME_16_4}")
        _check_current_pair()
    for identity, group in groupby(samples, key=itemgetter("manifest")):
        rows = list(group)
        name = identity + ".manifest"
        raw = (args.samples / name).read_bytes() if args.samples else http_get_bytes(_BASE + "releases/" + name)
        _check(identity, hashlib.sha256(raw).hexdigest(), rows[0]["manifestSha256"])
        with Manifest(
            raw, expected_id=int(identity, 16), range_source=args.bundles, bundle_urls=[_BASE + "bundles/"]
        ) as manifest:
            _check_index(manifest, rows[0])
            reads = 0
            if args.bundles or args.online:
                for row in rows:
                    _check_range(manifest, row)
                    reads += 1
            if args.game and identity == _GAME_16_4:
                _check_annie(manifest)
            print(
                f"{identity}  文件 {manifest.file_count}  引用 {manifest.reference_count}  区间 {reads}  "
                f"传输 {manifest.stats.transferred_bytes} B",
                flush=True,
            )


if __name__ == "__main__":
    main()
