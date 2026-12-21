"""核对原生计划与下载编排之间的固定位置复用、失败归属和多目标写入."""

import asyncio
from pathlib import Path

import pytest
from rman_sample import build_manifest, reference_id, zstd

from riotmanifest import DownloadBatchError, Manifest, _native
from riotmanifest.downloader import JobGroup, plan_download, run_job_groups
from riotmanifest.downloader.staging import STAGING_SUFFIX, Staging


def test_incremental_plan_only_requests_missing_region_and_leaves_commit_to_owner(tmp_path: Path) -> None:
    raw, bundles = build_manifest({"a.bin": [b"aaa", b"bbbb", b"cc"]})
    output = tmp_path / "a.bin"
    output.write_bytes(b"aaa----cc")
    requests = []

    def fetch(bundle: int, start: int, length: int) -> bytes:
        requests.append((bundle, start, length))
        return bundles[bundle][start : start + length]

    with Manifest(raw, range_source=fetch) as manifest, Staging(tmp_path) as staging:
        plan = _native.BatchPlan(manifest._index, [0], sources={0: output})
        assert plan.job_count == 1
        assert plan.chunk_count == 1
        assert plan.reused_bytes == 5
        assert plan.missing_bytes == 4
        temporary = staging.stage("a.bin", 9)
        plan.prepare({0: temporary})
        failures = asyncio.run(run_job_groups([JobGroup(manifest, plan)]))
        assert failures == [[]]
        assert requests == [(1, len(zstd.compress(b"aaa")), len(zstd.compress(b"bbbb")))]
        assert output.read_bytes() == b"aaa----cc"
        assert temporary.read_bytes() == b"aaabbbbcc"
        staging.commit("a.bin")
    assert output.read_bytes() == b"aaabbbbcc"
    assert not temporary.exists()


def test_one_verified_chunk_fans_out_to_every_destination(tmp_path: Path) -> None:
    raw, bundles = build_manifest({"a.bin": [b"abc", b"abc"], "b.bin": [b"abc"]}, hash_type=2)
    calls = []

    def fetch(bundle: int, start: int, length: int) -> bytes:
        calls.append((bundle, start, length))
        return bundles[bundle][start : start + length]

    with Manifest(raw, range_source=fetch) as manifest:
        files = ["b.bin", manifest.files["a.bin"], "b.bin"]
        plan = plan_download(manifest, files)
        assert plan.chunk_count == 1
        assert plan.target_count == 3
        assert asyncio.run(manifest.download(files, tmp_path)) == (True, True, True)
    assert calls == [(1, 0, len(bundles[1]))]
    assert (tmp_path / "a.bin").read_bytes() == b"abcabc"
    assert (tmp_path / "b.bin").read_bytes() == b"abc"
    assert not list(tmp_path.glob(f"*{STAGING_SUFFIX}"))


def test_failed_job_keeps_original_and_reports_precise_hash_and_paths(tmp_path: Path) -> None:
    raw, bundles = build_manifest(
        {"ok": [b"okay"], "bad": [b"bad!"], "same": [b"bad!"]},
        chunks_per_bundle=1,
        hash_type=2,
    )
    (tmp_path / "bad").write_bytes(b"prev")
    # 保持压缩与展开长度不变，只让内容校验失败，不能通过长度检查冒充成功。
    bundles[2] = zstd.compress(b"xxxx")
    with (
        Manifest(
            raw, range_source=lambda bundle, start, size: bundles[bundle][start : start + size], max_retries=0
        ) as manifest,
        pytest.raises(DownloadBatchError) as raised,
    ):
        asyncio.run(manifest.download(manifest.files.values(), tmp_path))
    (failure,) = raised.value.failures
    assert failure.bundle_id == 2
    assert set(failure.paths) == {"bad", "same"}
    assert failure.error.code == "hash_mismatch"
    assert failure.error.stage == "verify"
    assert failure.error.expected == reference_id(b"bad!", 2)
    assert failure.error.actual == reference_id(b"xxxx", 2)
    assert failure.error.chunk_id == failure.error.expected
    assert failure.error.context["hash_type"] == 2
    assert failure.error.bundle_id == 2
    assert (tmp_path / "ok").read_bytes() == b"okay"
    assert (tmp_path / "bad").read_bytes() == b"prev"
    assert not (tmp_path / "same").exists()
    assert not list(tmp_path.glob(f"*{STAGING_SUFFIX}"))


def test_empty_input_and_non_raising_link_skip(tmp_path: Path) -> None:
    raw, _ = build_manifest(
        {"file": [b"data"], "link": []},
        links={"link": "file"},
    )
    with Manifest(raw, range_source=lambda *_: b"", max_retries=0) as manifest:
        assert asyncio.run(manifest.download([], tmp_path)) == ()
        assert asyncio.run(manifest.download(["file", "link"], tmp_path, raise_on_error=False)) == (
            False,
            True,
        )
    assert not list(tmp_path.iterdir())
