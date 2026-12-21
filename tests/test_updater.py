"""通过公开更新入口核对本地复用、真实分片还原、状态和失败保护."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from rman_sample import build_manifest, zstd

from riotmanifest import DownloadProgress, Manifest, ManifestError
from riotmanifest.downloader.staging import Staging
from riotmanifest.update import FileAction, ManifestArchive, ManifestUpdater, SyncMode
from riotmanifest.update.state import STATE_SCHEMA


def _manifest(
    files: dict[str, list[bytes]],
    manifest_id: int = 1,
    *,
    hash_type: int = 4,
    fail: int | None = None,
) -> tuple[Manifest, list[bytes]]:
    """每个物理 Bundle 存一个独立分片，记录实际请求的明文，不替代原生验证与写入."""
    raw, bundles = build_manifest(files, manifest_id=manifest_id, hash_type=hash_type, chunks_per_bundle=1)
    downloaded = []

    def source(bundle: int, offset: int, length: int) -> bytes:
        if fail == bundle:
            raise TimeoutError("private/path?secret=hidden")
        data = bundles[bundle][offset : offset + length]
        downloaded.append(zstd.decompress(data))
        return data

    return Manifest(raw, range_source=source, max_retries=0), downloaded


def _install(root: Path, files: dict[str, list[bytes]], *, hash_type: int = 4) -> ManifestArchive:
    """以真实更新入口建立可信基线，避免伪造状态绕过验证."""
    manifest, _ = _manifest(files, hash_type=hash_type)
    with manifest:
        result = asyncio.run(ManifestUpdater(manifest, root).sync())
    assert not result.failures
    return ManifestArchive(root)


def test_incremental_sync_downloads_only_missing_chunks(tmp_path: Path) -> None:
    d1, d2, d3, d4, d5 = b"aaaa", b"bbbb", b"cccc", b"dddd", b"eeee"
    archive = _install(tmp_path, {"keep.bin": [d1], "patch.bin": [d1, d2, d3], "gone.bin": [d2]})
    keep_mtime = (tmp_path / "keep.bin").stat().st_mtime_ns
    new, downloaded = _manifest({"keep.bin": [d1], "patch.bin": [d1, d2, d3, d4, d5]}, 2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())

    assert sorted(downloaded) == [d4, d5]
    assert result.downloaded_bytes == 8 and result.reused_bytes == 12
    assert (tmp_path / "patch.bin").read_bytes() == d1 + d2 + d3 + d4 + d5
    assert result.actions["keep.bin"] == FileAction.SKIP
    assert (tmp_path / "keep.bin").stat().st_mtime_ns == keep_mtime
    assert result.removed == ["gone.bin"]
    assert not (tmp_path / "gone.bin").exists()
    assert result.failed == [] and result.failures == []
    assert result.committed_files == ["patch.bin"]
    state = archive.load_installed()
    assert state is not None and state.files == ["keep.bin", "patch.bin"]


def test_moved_file_copied_without_download(tmp_path: Path) -> None:
    pieces = [b"aaaa", b"bbbb"]
    _install(tmp_path, {"old/name.bin": pieces})
    new, downloaded = _manifest({"new/name.bin": pieces}, 2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert downloaded == []
    assert result.actions["new/name.bin"] == FileAction.MOVE
    assert (tmp_path / "new/name.bin").read_bytes() == b"aaaabbbb"
    assert result.reused_bytes == 8
    assert not (tmp_path / "old/name.bin").exists()
    assert result.committed_files == ["new/name.bin"]


def test_verify_only_reports_without_writing(tmp_path: Path) -> None:
    new, downloaded = _manifest({"a.bin": [b"aaaa", b"bbbb"]})
    (tmp_path / "a.bin").write_bytes(b"aaaaXXXX")
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(mode=SyncMode.VERIFY_ONLY))
    assert result.verify_only
    assert result.missing_bytes == 4
    assert result.incomplete_files == ["a.bin"]
    assert downloaded == []
    assert (tmp_path / "a.bin").read_bytes() == b"aaaaXXXX"
    assert not list(tmp_path.glob("**/*.rman-tmp"))
    assert not (tmp_path / ".rman").exists()
    assert result.committed_files == []


def test_verify_only_no_output_and_no_old_manifest_fetch(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    new, downloaded = _manifest({"empty.bin": [], "missing.bin": [b"data"]})
    with new:
        updater = ManifestUpdater(new, root, old_manifest=b"not-an-RMAN")
        result = asyncio.run(updater.sync(mode=SyncMode.VERIFY_ONLY))
    assert not root.exists()
    assert result.incomplete_files == ["empty.bin", "missing.bin"]
    assert result.missing_bytes == 4 and not downloaded


def test_force_full_downloads_everything(tmp_path: Path) -> None:
    new, downloaded = _manifest({"a.bin": [b"aaaa", b"bbbb"]})
    (tmp_path / "a.bin").write_bytes(b"aaaabbbb")
    events = []
    with new:
        result = asyncio.run(
            ManifestUpdater(new, tmp_path).sync(mode=SyncMode.FORCE_FULL, progress_callback=events.append),
        )
    assert sorted(downloaded) == [b"aaaa", b"bbbb"]
    assert result.downloaded_bytes == 8 and result.reused_bytes == 0
    assert result.committed_files == ["a.bin"]
    assert "verify" not in {event.phase for event in events}


def test_no_old_manifest_verifies_locally(tmp_path: Path) -> None:
    new, downloaded = _manifest({"a.bin": [b"aaaa", b"bbbb"]})
    (tmp_path / "a.bin").write_bytes(b"aaaabbbb")
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert downloaded == [] and result.downloaded_bytes == 0
    assert result.actions["a.bin"] == FileAction.PATCH
    assert result.reused_bytes == 8 and result.committed_files == []


def test_partial_failure_keeps_old_file_and_state(tmp_path: Path) -> None:
    new, _ = _manifest({"ok.bin": [b"aaaa"], "bad.bin": [b"bbbb"]}, 2, fail=2)
    (tmp_path / "bad.bin").write_bytes(b"old!")
    events = []
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(progress_callback=events.append))

    assert result.failed == ["bad.bin"]
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.bundle_id == 2 and failure.paths == ("bad.bin",)
    assert (failure.error.code, failure.error.stage, failure.error.context["reason"]) == (
        "timeout",
        "fetch",
        "TimeoutError",
    )
    assert failure.error.operation_id == result.operation_id
    assert "secret" not in str(failure.error)
    assert (tmp_path / "ok.bin").read_bytes() == b"aaaa"
    assert (tmp_path / "bad.bin").read_bytes() == b"old!"
    assert not list(tmp_path.glob("**/*.rman-tmp"))
    assert result.committed_files == ["ok.bin"]
    assert result.downloaded_bytes == result.missing_bytes == 4
    assert ManifestArchive(tmp_path).load_installed() is None
    assert events[-1].phase == "sync_failed" and events[-1].failed_jobs == 1


def test_repair_mode_fixes_corruption_auto_skips(tmp_path: Path) -> None:
    files = {"a.bin": [b"aaaa", b"bbbb"]}
    _install(tmp_path, files)
    new, downloaded = _manifest(files, 2)
    with new:
        updater = ManifestUpdater(new, tmp_path)
        automatic = asyncio.run(updater.sync())
        assert automatic.actions["a.bin"] == FileAction.SKIP
        assert (tmp_path / "a.bin").read_bytes() == b"aaaabbbb"
        assert downloaded == [] and automatic.committed_files == []
        (tmp_path / "a.bin").write_bytes(b"aaaaXXXX")
        repaired = asyncio.run(updater.sync(mode=SyncMode.REPAIR))
    assert repaired.actions["a.bin"] == FileAction.PATCH
    assert downloaded == [b"bbbb"]
    assert repaired.downloaded_bytes == repaired.reused_bytes == 4
    assert (tmp_path / "a.bin").read_bytes() == b"aaaabbbb"
    assert repaired.committed_files == ["a.bin"]


def test_repair_mode_still_cleans_managed_removed_files(tmp_path: Path) -> None:
    _install(tmp_path, {"keep.bin": [b"aaaa"], "gone.bin": [b"aaaa"]})
    new, _ = _manifest({"keep.bin": [b"aaaa"]}, 2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(["keep.bin"], mode=SyncMode.REPAIR))
    assert result.actions["keep.bin"] == FileAction.PATCH
    assert result.actions["gone.bin"] == FileAction.REMOVE
    assert result.removed == ["gone.bin"]
    assert not (tmp_path / "gone.bin").exists()


def test_hash_type_migration_same_size_is_patched(tmp_path: Path) -> None:
    """16.3 HKDF 到 16.4 BLAKE3 迁移时，同大小不能跳过分片核验."""
    _install(tmp_path, {"a.bin": [b"aaaa", b"bbbb"]}, hash_type=3)
    new, downloaded = _manifest({"a.bin": [b"aaaa", b"cccc"]}, 2, hash_type=4)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert result.actions["a.bin"] == FileAction.PATCH
    assert downloaded == [b"cccc"] and result.reused_bytes == 4
    assert (tmp_path / "a.bin").read_bytes() == b"aaaacccc"


def test_successful_sync_archives_managed_identity(tmp_path: Path) -> None:
    new, _ = _manifest({"a.bin": [b"aaaa"]}, 0xABCD)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert result.failed == []
    archive = ManifestArchive(tmp_path)
    state = archive.load_installed()
    assert state is not None
    assert state.manifest_id == "000000000000ABCD"
    assert state.schema == STATE_SCHEMA and state.files == ["a.bin"]
    assert state.records["a.bin"].matches(tmp_path, "a.bin")
    assert not (archive.root / "manifests").exists()


def test_progress_events_cover_full_lifecycle(tmp_path: Path) -> None:
    new, _ = _manifest({"a.bin": [b"aaaa", b"bbbb"]})
    (tmp_path / "a.bin").write_bytes(b"aaaaXXXX")
    events = []
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(progress_callback=events.append))
    assert result.failed == []
    phases = [event.phase for event in events]
    assert phases.index("verify") < phases.index("plan_ready") < phases.index("start")
    assert phases.index("completed") < phases.index("finalize")
    assert phases[-1] == "sync_completed"
    ready = events[phases.index("plan_ready")]
    start = events[phases.index("start")]
    assert ready.total_jobs == start.total_jobs
    assert ready.total_bytes == start.total_bytes == len(zstd.compress(b"bbbb"))
    verify = [event for event in events if event.phase == "verify"][-1]
    assert verify.total_bytes == verify.finished_bytes == 8
    assert events[-1].expanded_bytes == events[-1].reused_bytes == 4
    assert {event.operation_id for event in events} == {result.operation_id}


def test_progress_events_when_nothing_to_download(tmp_path: Path) -> None:
    new, _ = _manifest({"a.bin": [b"aaaa"]})
    (tmp_path / "a.bin").write_bytes(b"aaaa")
    events = []
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(progress_callback=events.append))
    assert result.downloaded_bytes == 0
    phases = [event.phase for event in events]
    ready = events[phases.index("plan_ready")]
    assert ready.total_jobs == ready.total_bytes == 0
    assert "start" not in phases and phases[-1] == "sync_completed"


def test_verify_only_emits_plan_ready_with_pending_bytes(tmp_path: Path) -> None:
    new, _ = _manifest({"a.bin": [b"aaaa", b"bbbb"]})
    (tmp_path / "a.bin").write_bytes(b"aaaaXXXX")
    events = []
    with new:
        result = asyncio.run(
            ManifestUpdater(new, tmp_path).sync(mode=SyncMode.VERIFY_ONLY, progress_callback=events.append),
        )
    assert result.verify_only and result.missing_bytes == 4
    phases = [event.phase for event in events]
    ready = events[phases.index("plan_ready")]
    assert ready.total_jobs == 1 and ready.total_bytes == len(zstd.compress(b"bbbb"))
    assert events[-1].transferred_bytes == events[-1].succeeded_jobs == 0
    assert "start" not in phases and "finalize" not in phases
    assert phases[-1] == "sync_completed"


def test_archive_disabled_skips_rman(tmp_path: Path) -> None:
    new, _ = _manifest({"a.bin": [b"aaaa"]})
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path, archive=False).sync())
    assert result.failed == []
    assert (tmp_path / "a.bin").read_bytes() == b"aaaa"
    assert not (tmp_path / ".rman").exists()


def test_repeated_partial_sync_accumulates_same_manifest_coverage(tmp_path: Path) -> None:
    files = {"Config/description.json": [b"aaaa"], "DATA/game.wad": [b"bbbb"]}
    manifest, downloaded = _manifest(files)
    archive = ManifestArchive(tmp_path)
    with manifest:
        first = asyncio.run(ManifestUpdater(manifest, tmp_path).sync(["Config/description.json"]))
        state = archive.load_installed()
        assert first.failed == []
        assert state is not None and state.files == ["Config/description.json"]
        second = asyncio.run(ManifestUpdater(manifest, tmp_path, old_manifest=manifest).sync(["DATA/game.wad"]))
    state = archive.load_installed()
    assert second.failed == []
    assert second.actions["DATA/game.wad"] == FileAction.PATCH
    assert downloaded == [b"aaaa", b"bbbb"]
    assert state is not None and state.files == sorted(files)


def test_managed_unchanged_missing_from_disk_is_downloaded(tmp_path: Path) -> None:
    files = {"missing.bin": [b"aaaa"]}
    _install(tmp_path, files)
    (tmp_path / "missing.bin").unlink()
    manifest, downloaded = _manifest(files)
    with manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path).sync())
    assert result.actions["missing.bin"] == FileAction.PATCH
    assert downloaded == [b"aaaa"] and (tmp_path / "missing.bin").read_bytes() == b"aaaa"


def test_explicit_old_manifest_without_state_cannot_authorize_managed_actions(tmp_path: Path) -> None:
    old, _ = _manifest({"keep.bin": [b"aaaa"], "gone.bin": [b"aaaa"]})
    new, _ = _manifest({"keep.bin": [b"aaaa"]}, 2)
    (tmp_path / "keep.bin").write_bytes(b"aaaa")
    (tmp_path / "gone.bin").write_bytes(b"aaaa")
    with old, new:
        result = asyncio.run(ManifestUpdater(new, tmp_path, old_manifest=old).sync())
    assert result.actions["keep.bin"] == FileAction.PATCH
    assert "gone.bin" not in result.actions
    assert result.reused_bytes == 4 and (tmp_path / "gone.bin").is_file()


def test_unmanaged_move_source_is_not_reused(tmp_path: Path) -> None:
    old, _ = _manifest({"old.bin": [b"aaaa"]})
    new, downloaded = _manifest({"new.bin": [b"aaaa"]}, 2)
    (tmp_path / "old.bin").write_bytes(b"aaaa")
    with old, new:
        result = asyncio.run(ManifestUpdater(new, tmp_path, old_manifest=old).sync())
    assert result.actions["new.bin"] == FileAction.PATCH
    assert downloaded == [b"aaaa"]
    assert (tmp_path / "new.bin").read_bytes() == (tmp_path / "old.bin").read_bytes() == b"aaaa"


@pytest.mark.parametrize("schema", [1, 2, 999])
def test_unknown_state_requires_verification_and_cannot_delete(tmp_path: Path, schema: int) -> None:
    manifest, _ = _manifest({"a.bin": [b"aaaa"]})
    (tmp_path / "a.bin").write_bytes(b"aaaa")
    (tmp_path / "user.bin").write_bytes(b"user")
    archive = ManifestArchive(tmp_path)
    archive.root.mkdir()
    archive.installed_file.write_text(
        json.dumps(
            {
                "schema": schema,
                "manifest_id": "0000000000000001",
                "manifest_file": "manifests/0000000000000001.manifest",
                "files": ["a.bin", "user.bin"],
            },
        ),
        encoding="utf-8",
    )
    with manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path, old_manifest=manifest).sync())
    state = archive.load_installed()
    assert result.actions == {"a.bin": FileAction.PATCH}
    assert result.reused_bytes == 4
    assert state is not None and state.schema == STATE_SCHEMA and state.files == ["a.bin"]
    assert (tmp_path / "user.bin").read_bytes() == b"user"


def test_cross_version_carries_only_valid_unchanged_coverage(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"keep.bin": [b"aaaa"], "change.bin": [b"bbbb"], "later.bin": [b"old!"]})
    new, _ = _manifest({"keep.bin": [b"aaaa"], "change.bin": [b"cccc"], "later.bin": [b"new!"]}, 2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(["change.bin"]))
    state = archive.load_installed()
    assert result.failed == []
    assert state is not None and state.files == ["change.bin", "keep.bin"]
    assert (tmp_path / "later.bin").read_bytes() == b"old!"


def test_symlink_is_not_carried_as_managed_coverage(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"keep.bin": [b"keep"]})
    real = (tmp_path / "keep.bin").rename(tmp_path / "real.bin")
    try:
        (tmp_path / "keep.bin").symlink_to(real)
    except OSError as exc:
        pytest.skip(f"当前环境不允许创建符号链接: {exc}")

    new, _ = _manifest({"keep.bin": [b"keep"], "new.bin": [b"new!"]}, 2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync(["new.bin"]))
    state = archive.load_installed()
    assert result.failed == []
    assert state is not None and state.files == ["new.bin"]
    assert real.read_bytes() == b"keep"


def test_matching_managed_state_takes_precedence_over_stale_explicit_hint(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"keep.bin": [b"keep"]})
    stale, _ = _manifest({}, 9)
    manifest, _ = _manifest({"keep.bin": [b"keep"], "new.bin": [b"new!"]})
    with stale, manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path, old_manifest=stale).sync(["new.bin"]))
    state = archive.load_installed()
    assert result.failed == []
    assert state is not None and state.files == ["keep.bin", "new.bin"]


def test_failed_batch_does_not_cleanup_or_advance_state(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"gone.bin": [b"old!"], "ok.bin": [b"orig"]})
    before = archive.installed_file.read_bytes()
    new, _ = _manifest({"ok.bin": [b"good"], "bad.bin": [b"bad!"]}, 2, fail=2)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert result.failed == ["bad.bin"]
    assert (tmp_path / "ok.bin").read_bytes() == b"good"
    assert (tmp_path / "gone.bin").read_bytes() == b"old!"
    assert archive.installed_file.read_bytes() == before

    # 已提交的同长度文件不再是旧状态所见的原件，切回旧版本时必须重新验证。
    original, _ = _manifest({"gone.bin": [b"old!"], "ok.bin": [b"orig"]})
    with original:
        rollback = asyncio.run(ManifestUpdater(original, tmp_path).sync())
    assert rollback.actions["ok.bin"] is FileAction.PATCH
    assert (tmp_path / "ok.bin").read_bytes() == b"orig"


def test_archive_false_ignores_and_preserves_existing_state(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"a.bin": [b"aaaa"]})
    before = archive.installed_file.read_bytes()
    old, _ = _manifest({"a.bin": [b"aaaa"]})
    with old:
        result = asyncio.run(ManifestUpdater(old, tmp_path, old_manifest=old, archive=False).sync())
    assert result.actions["a.bin"] == FileAction.PATCH
    assert result.reused_bytes == 4
    assert archive.installed_file.read_bytes() == before


def test_raw_downloader_preserves_existing_installed_state(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"managed.bin": [b"old!"]})
    before = archive.installed_file.read_bytes()
    manifest, _ = _manifest({"standalone.bin": [b"new!"]}, 2)
    with manifest:
        result = asyncio.run(manifest.download(["standalone.bin"], tmp_path))
    assert result == (True,)
    assert (tmp_path / "standalone.bin").read_bytes() == b"new!"
    assert archive.installed_file.read_bytes() == before


def test_full_verify_all_complete_commits_nothing(tmp_path: Path) -> None:
    files = {"a.bin": [b"aaaa"], "b.bin": [b"bbbb"], "c.bin": [b"cccc"]}
    manifest, downloaded = _manifest(files)
    for name, pieces in files.items():
        (tmp_path / name).write_bytes(b"".join(pieces))
    with manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path, archive=False).sync())
    assert result.committed_files == [] and downloaded == [] and result.downloaded_bytes == 0
    assert all(action is FileAction.PATCH for action in result.actions.values())


def test_committed_files_lists_only_rebuilt_files(tmp_path: Path) -> None:
    files = {
        "complete-a.bin": [b"aaaa"],
        "partial.bin": [b"bbbb", b"cccc"],
        "complete-b.bin": [b"dddd"],
        "damaged.bin": [b"eeee"],
        "absent.bin": [b"ffff"],
    }
    manifest, _ = _manifest(files)
    (tmp_path / "complete-a.bin").write_bytes(b"aaaa")
    (tmp_path / "partial.bin").write_bytes(b"bbbbXXXX")
    (tmp_path / "complete-b.bin").write_bytes(b"dddd")
    (tmp_path / "damaged.bin").write_bytes(b"YYYY")
    with manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path, archive=False).sync([*files, "partial.bin"]))
    assert result.committed_files == ["partial.bin", "damaged.bin", "absent.bin"]
    assert len(result.committed_files) == len(set(result.committed_files))
    assert result.downloaded_bytes == result.reused_bytes == 12


def test_new_file_rebuilt_from_local_hits_is_committed(tmp_path: Path) -> None:
    old, _ = _manifest({})
    manifest, downloaded = _manifest({"a.bin": [b"aaaa"]}, 2)
    (tmp_path / "a.bin").write_bytes(b"aaaa")
    with old, manifest:
        result = asyncio.run(ManifestUpdater(manifest, tmp_path, old_manifest=old, archive=False).sync())
    assert result.actions["a.bin"] is FileAction.NEW
    assert downloaded == []
    assert result.downloaded_bytes == 0 and result.reused_bytes == 4
    assert result.committed_files == ["a.bin"]


def test_commit_failure_propagates_without_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _install(tmp_path, {"gone.bin": [b"keep"]})
    before = archive.installed_file.read_bytes()
    manifest, _ = _manifest({"a.bin": [b"aaaa"]}, 2)

    def broken_commit(self: Staging, name: str) -> None:
        raise PermissionError("private/path")

    monkeypatch.setattr(Staging, "commit", broken_commit)
    with manifest, pytest.raises(ManifestError) as failure:
        asyncio.run(ManifestUpdater(manifest, tmp_path).sync())
    error = failure.value
    assert (error.code, error.stage, error.context["reason"]) == ("io_error", "commit", "PermissionError")
    assert "private/path" not in str(error)
    assert not (tmp_path / "a.bin").exists()
    assert archive.installed_file.read_bytes() == before
    assert (tmp_path / "gone.bin").read_bytes() == b"keep"
    assert not list(tmp_path.rglob("*.rman-tmp"))


def test_cancel_after_staging_leaves_original_and_archive(tmp_path: Path) -> None:
    archive = _install(tmp_path, {"a.bin": [b"old!"], "gone.bin": [b"keep"]})
    before = archive.installed_file.read_bytes()
    manifest, _ = _manifest({"a.bin": [b"new!"]}, 2)
    events = []

    async def exercise() -> None:
        started = asyncio.Event()

        async def progress(event: DownloadProgress) -> None:
            events.append(event.phase)
            if event.phase == "start":
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(ManifestUpdater(manifest, tmp_path).sync(progress_callback=progress))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with manifest:
        asyncio.run(exercise())
    assert events[-1] == "sync_cancelled"
    assert (tmp_path / "a.bin").read_bytes() == b"old!"
    assert (tmp_path / "gone.bin").read_bytes() == b"keep"
    assert archive.installed_file.read_bytes() == before
    assert not list(tmp_path.rglob("*.rman-tmp"))


@pytest.mark.parametrize("changed", ["staging", "state"])
def test_changes_during_finalize_cannot_overwrite_files(tmp_path: Path, changed: str) -> None:
    """回调期间有人修改临时文件或状态时，禁止提交和清理."""
    archive = _install(tmp_path, {"a.bin": [b"old!"], "gone.bin": [b"keep"]})
    before = archive.installed_file.read_bytes()
    new, _ = _manifest({"a.bin": [b"new!"]}, 2)

    def change_during_finalize(event: DownloadProgress) -> None:
        if event.phase != "finalize":
            return
        if changed == "state":
            archive.save(3, {})
        else:
            staging = next(tmp_path.rglob("*.rman-tmp"))
            original = staging.stat().st_mtime_ns
            staging.write_bytes(b"edit")
            # 显式区分修改时间，避免文件系统的时间戳精度影响此用例。
            os.utime(staging, ns=(original, original + 2_000_000_000))

    with new, pytest.raises(ManifestError, match=f"{changed}_changed"):
        asyncio.run(ManifestUpdater(new, tmp_path).sync(progress_callback=change_during_finalize))
    assert (tmp_path / "a.bin").read_bytes() == b"old!"
    assert (tmp_path / "gone.bin").read_bytes() == b"keep"
    if changed == "state":
        current = archive.load_installed()
        assert current is not None and current.manifest_id == "0000000000000003"
    else:
        assert archive.installed_file.read_bytes() == before
    assert not list(tmp_path.rglob("*.rman-tmp"))


def test_locked_old_file_reports_cleanup_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """系统拒绝清理时提供确切的遗留路径，保留旧文件."""
    archive = _install(tmp_path, {"gone.bin": [b"keep"]})
    obsolete = tmp_path / "gone.bin"
    original = Path.unlink
    new, _ = _manifest({"a.bin": [b"new!"]}, 2)

    def locked(path: Path, *, missing_ok: bool = False) -> None:
        if path == obsolete:
            raise PermissionError(13, "locked")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)
    with new:
        result = asyncio.run(ManifestUpdater(new, tmp_path).sync())
    assert not result.failures and not result.removed and result.committed_files == ["a.bin"]
    assert obsolete.read_bytes() == b"keep"
    error = result.cleanup_failures["gone.bin"]
    assert (error.stage, error.code, error.context["errno"]) == ("cleanup", "io_error", 13)
    state = archive.load_installed()
    assert state is not None and state.files == ["a.bin"]
