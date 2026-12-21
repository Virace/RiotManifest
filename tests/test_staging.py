"""验证批量写盘只替换成功目标，失败或取消时保留原件."""

import asyncio
import threading
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.downloader.staging import STAGING_SUFFIX, Staging, safe_output


def test_commit_replaces_existing_and_preserves_unowned_temporary(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"old-content")
    unrelated = tmp_path / f"a.bin{STAGING_SUFFIX}"
    unrelated.write_bytes(b"user")
    with Staging(tmp_path) as pending:
        path = pending.stage("a.bin", 11)
        path.write_bytes(b"new-content")
        pending.commit("a.bin")
    assert target.read_bytes() == b"new-content"
    assert not path.exists()
    assert unrelated.read_bytes() == b"user"


def test_discard_keeps_original(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"old-content")
    with Staging(tmp_path) as pending:
        path = pending.stage("a.bin", 6)
        path.write_bytes(b"broken")
    assert target.read_bytes() == b"old-content"
    assert not path.exists()


def test_native_writers_release_before_replace(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"aaaa")
    raw, bundles = build_manifest({"a.bin": [b"ne", b"wx"]}, chunks_per_bundle=1)
    with Manifest(raw, range_source=lambda bundle, *_: bundles[bundle]) as manifest:
        assert asyncio.run(manifest.download(["a.bin"], tmp_path)) == (True,)
    assert target.read_bytes() == b"newx"
    assert not list(tmp_path.glob(f"*{STAGING_SUFFIX}"))


def test_interrupted_batch_leaves_target_intact(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"aaaa")
    raw, _ = build_manifest({"a.bin": [b"newx"]})
    with Manifest(raw, range_source=lambda *_: b"", max_retries=0) as manifest:
        assert asyncio.run(manifest.download(["a.bin"], tmp_path, raise_on_error=False)) == (False,)
    assert target.read_bytes() == b"aaaa"
    assert not list(tmp_path.glob(f"*{STAGING_SUFFIX}"))


def test_cancelled_batch_waits_for_blocking_io_before_cleanup(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"aaaa")
    raw, bundles = build_manifest({"a.bin": [b"newx"]})
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def fetch(*_: int) -> bytes:
        entered.set()
        assert release.wait(5)
        finished.set()
        return bundles[1]

    async def run() -> None:
        with Manifest(raw, range_source=fetch) as manifest:
            task = asyncio.create_task(manifest.download(["a.bin"], tmp_path))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                assert list(tmp_path.glob(f"*{STAGING_SUFFIX}"))
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished.is_set()

    asyncio.run(run())
    assert target.read_bytes() == b"aaaa"
    assert not list(tmp_path.glob(f"*{STAGING_SUFFIX}"))


@pytest.mark.parametrize(
    "name", ["../escape.bin", r"sub\..\bad", "x:stream", "C:/abs", "/abs", ".rman/installed.json"]
)
def test_manifest_names_cannot_escape_or_replace_update_state(tmp_path: Path, name: str) -> None:
    with pytest.raises(ManifestError, match="unsafe_path"):
        safe_output(tmp_path, name)
    assert not list(tmp_path.iterdir())
