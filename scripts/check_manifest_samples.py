"""复核 2.x 记录的四份 RMAN 结构与跨分片字节。默认只读已有清单."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from collections.abc import Iterable
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from riotmanifest import Chunk, Manifest
from riotmanifest.utils.http_client import http_get_bytes

_BASE = "https://lol.secure.dyn.riotcdn.net/channels/public/"
_CHUNK = struct.Struct("<QQQII")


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


def main() -> None:
    """检查固定样本。只有显式提供 --online 时允许访问 CDN."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, help="已有的 <ID>.manifest 文件目录")
    parser.add_argument("--bundles", type=Path, help="离线 Bundle 目录，提供后同时核对区间")
    parser.add_argument("--online", action="store_true", help="允许从 CDN 读取未指定本地来源的清单或区间")
    args = parser.parse_args()
    if not args.samples and not args.online:
        parser.error("请提供 --samples 或启用 --online")
    samples = json.loads(Path(__file__).with_name("manifest_samples.json").read_bytes())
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
            print(
                f"{identity}  文件 {manifest.file_count}  引用 {manifest.reference_count}  区间 {reads}  "
                f"传输 {manifest.stats.transferred_bytes} B",
                flush=True,
            )


if __name__ == "__main__":
    main()
