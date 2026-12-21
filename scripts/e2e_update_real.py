"""用两代真实 GAME 清单验证分批安装、定点修复和跨算法更新.

运行 uv run python scripts/e2e_update_real.py；可用 --samples 指定已下载的清单目录。
验证目录默认保留在 .temp/rust-core-3/update/，每次使用独立目录。
"""

from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from riotmanifest import Manifest
from riotmanifest.update import FileAction, ManifestArchive, ManifestUpdater, SyncMode, verify_file_chunks
from riotmanifest.utils.http_client import http_get_bytes

# 固定 Morilli/riot-manifests 的 16.3.7457600 与 16.4.7480682。独立单段 206 读取后，
# 分别用 hashlib + hmac / blake3 验证每个分片，再用 hashlib 汇总文件正文的 SHA-256。
OLD_ID = "65F094ADF9A65AD2"
NEW_ID = "BA80B75282F55531"
RELEASES = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/"
MIRRORS = (
    "https://lol.secure.dyn.riotcdn.net/channels/public/bundles/",
    "https://lol.dyn.riotcdn.net/channels/public/bundles/",
)
ALISTAR = "DATA/FINAL/Champions/Alistar.zh_CN.wad.client"
RAMMUS = "DATA/FINAL/Champions/Rammus.zh_CN.wad.client"
UNCHANGED = {
    ALISTAR: "430b805e8d8c0b36881709b59eebe1e64443a13a33d8e77fa39a4515d90c9a53",
    "DATA/FINAL/Maps/Shipping/Map35.zh_CN.wad.client": "a86e9f3d0753cbf65ccd9f5f57459920e738e93a814e2075d585264fe91a8b59",
    "DATA/FINAL/Champions/Orianna.zh_CN.wad.client": "469ebcc055db7107bf6f0289972e5979ecea777b7edaadf5196026b587cd0777",
}
OLD_HASHES = {**UNCHANGED, RAMMUS: "24b135f411d63958da007f97416560e69ccd54992841a7bbaf324478dec4a729"}
NEW_HASHES = {**UNCHANGED, RAMMUS: "871b64ec7c0650d1e4d5321066d55c95e2c8761670f3ab03e4e70fd916b0f6cd"}
INITIAL_BYTES = 3_594_800
REUSED_BYTES = 2_172_810
REPAIR_BYTES = 181_262
PATCH_BYTES = 1_078_654


def _check(condition: bool, message: str) -> None:
    """即使以 python -O 运行也必须报告真实验证失败."""
    if not condition:
        raise AssertionError(message)


def _verify(manifest: Manifest, output: Path, expected: dict[str, str]) -> None:
    """同时检查文件独立摘要及当前清单的全部分片，避免自写自读掩盖格式错误."""
    for name, digest in expected.items():
        path = output / name
        _check(sha256(path.read_bytes()).hexdigest() == digest, f"{name} 正文摘要不匹配")
        _check(verify_file_chunks(manifest.files[name], path).complete, f"{name} 分片验证失败")


def _fail_source(bundle: int, offset: int, length: int) -> bytes:
    """对可控的传输失败场景拒绝提供任何 Bundle 数据."""
    raise TimeoutError


async def _exercise(output: Path, old: Manifest, new: Manifest, failed: Manifest) -> None:
    """在独立的全新目录执行真实入口，并在关键状态转换前后核对内容."""
    _check(not output.exists(), "冒烟目标必须为尚未创建的目录")
    archive = ManifestArchive(output)
    old_updater = ManifestUpdater(old, output)
    targets = list(OLD_HASHES)
    _check(
        all(old.files[name].hash_type == 3 and new.files[name].hash_type == 4 for name in targets), "算法有误"
    )
    _check(f"{old.manifest_id:016X}" == OLD_ID and f"{new.manifest_id:016X}" == NEW_ID, "清单身份不匹配")

    dry = await old_updater.sync(targets, mode=SyncMode.VERIFY_ONLY)
    _check(
        not output.exists() and dry.requests == 0 and dry.transferred_bytes == 0, "仅验证产生了写入或网络请求"
    )
    _check(dry.missing_bytes == INITIAL_BYTES and dry.incomplete_files == targets, "首次仅验证缺口不符")

    # 先装一个文件，第二次只提交其余文件，状态覆盖应累计。
    output.mkdir(parents=True, exist_ok=False)
    first = await old_updater.sync(targets[:1])
    state = archive.load_installed()
    _check(not first.failures and state is not None and state.files == targets[:1], "首批受管覆盖不符")
    second = await old_updater.sync(targets[1:])
    state = archive.load_installed()
    _check(
        not second.failures and first.downloaded_bytes + second.downloaded_bytes == INITIAL_BYTES,
        "分批下载不符",
    )
    _check(state is not None and state.manifest_id == OLD_ID and state.files == sorted(targets), "分批覆盖不符")
    _verify(old, output, OLD_HASHES)
    print(
        f"分批安装通过，下载 {INITIAL_BYTES} B，实际传输 {first.transferred_bytes + second.transferred_bytes} B"
    )

    # 反转固定位置的一位，确保只命中已确认的第六个分片。
    target = output / ALISTAR
    midpoint = old.files[ALISTAR].size // 2
    with target.open("r+b") as stream:
        stream.seek(midpoint)
        damaged = stream.read(1)[0] ^ 1
        stream.seek(midpoint)
        stream.write(bytes([damaged]))

    dry = await old_updater.sync(targets, mode=SyncMode.VERIFY_ONLY)
    _check(dry.missing_bytes == REPAIR_BYTES and dry.incomplete_files == [ALISTAR], "损坏范围识别错误")
    repair = await old_updater.sync(targets, mode=SyncMode.REPAIR)
    _check(not repair.failures and repair.downloaded_bytes == REPAIR_BYTES, "修复下载量不符")
    _check(repair.committed_files == [ALISTAR], "修复改写了其他文件")
    _verify(old, output, OLD_HASHES)
    print(f"定点修复通过，下载 {repair.downloaded_bytes} B，复用 {repair.reused_bytes} B")

    # 版本切换时主动制造传输超时，旧内容、状态和用户文件均应保留。
    unrelated = output / "unmanaged.txt"
    unrelated.write_bytes(b"unmanaged")
    before = archive.installed_file.read_bytes()
    failure = await ManifestUpdater(failed, output).sync([RAMMUS])
    _check(failure.failed == [RAMMUS] and failure.failures[0].error.code == "timeout", "失败归属错误")
    _check(not failure.committed_files and archive.installed_file.read_bytes() == before, "失败推进了安装状态")
    _check(not list(output.rglob("*.rman-tmp")), "失败后遗留未提交文件")
    _verify(old, output, OLD_HASHES)

    update = await ManifestUpdater(new, output).sync(targets)
    _check(not update.failures and update.committed_files == [RAMMUS], "新版本提交范围不符")
    _check(update.downloaded_bytes == PATCH_BYTES and update.reused_bytes == REUSED_BYTES, "跨算法复用量不符")
    _check(all(update.actions[name] is FileAction.PATCH for name in targets), "跨算法迁移跳过了必要的校验")
    _check(unrelated.read_bytes() == b"unmanaged", "改动了非受管文件")
    state = archive.load_installed()
    _check(
        state is not None and state.manifest_id == NEW_ID and state.files == sorted(targets), "新版本状态错误"
    )
    _verify(new, output, NEW_HASHES)
    print(
        f"升级通过，下载 {update.downloaded_bytes} B，复用 {update.reused_bytes} B，"
        f"实际传输 {update.transferred_bytes} B，请求 {update.requests} 次，重试 {update.retries} 次",
    )


def main() -> None:
    """从固定版本清单或其本地副本执行端到端验证.

    Raises:
        AssertionError: 验证结果与独立样本不符。
        ManifestError: 清单不可用或本地安装失败。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, help="包含两个 <ID>.manifest 的目录，默认从 Riot CDN 读取")
    parser.add_argument("--output", type=Path, help="尚未创建的独立测试目录")
    args = parser.parse_args()
    output = args.output or Path(".temp/rust-core-3/update") / f"e2e-{uuid4().hex[:10]}"
    print(f"本次验证目录 {output.resolve()}", flush=True)

    if args.samples:
        old_source = args.samples / f"{OLD_ID}.manifest"
        new_bytes = (args.samples / f"{NEW_ID}.manifest").read_bytes()
    else:
        old_source = f"{RELEASES}{OLD_ID}.manifest"
        new_bytes = http_get_bytes(f"{RELEASES}{NEW_ID}.manifest")
    with (
        Manifest(old_source, expected_id=int(OLD_ID, 16), bundle_urls=MIRRORS) as old,
        Manifest(new_bytes, expected_id=int(NEW_ID, 16), bundle_urls=MIRRORS) as new,
        Manifest(new_bytes, expected_id=int(NEW_ID, 16), range_source=_fail_source, max_retries=0) as failed,
    ):
        asyncio.run(_exercise(output, old, new, failed))


if __name__ == "__main__":
    main()
