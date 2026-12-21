"""多清单同步，物理 Bundle 编号相同也不能混用版本或错误归属."""

import asyncio
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import DownloadProgress, Manifest, ManifestError
from riotmanifest.update import ManifestArchive, SyncTarget, sync_many


def _manifest(name: str, data: bytes, manifest_id: int, *, fail: bool = False) -> tuple[Manifest, int]:
    """每份清单独立声明编号为 1 的 Bundle，记录其外部已知压缩正文长度."""
    raw, bundles = build_manifest({name: [data]}, manifest_id=manifest_id)

    def source(bundle: int, offset: int, length: int) -> bytes:
        if fail:
            raise TimeoutError("timed out")
        return bundles[bundle][offset : offset + length]

    return Manifest(raw, range_source=source, max_retries=0), len(bundles[1])


def test_sync_many_downloads_into_separate_roots(tmp_path: Path) -> None:
    lcu, lcu_size = _manifest("client.dat", b"aaaa", 1)
    game, game_size = _manifest("Game/data.wad", b"bbbb", 2)
    events = []
    with lcu, game:
        results = asyncio.run(
            sync_many(
                [SyncTarget(lcu, tmp_path / "lcu"), SyncTarget(game, tmp_path / "game", archive=False)],
                progress_callback=events.append,
            ),
        )

    assert len(results) == 2
    assert results[0].failed == [] and results[1].failed == []
    assert (tmp_path / "lcu/client.dat").read_bytes() == b"aaaa"
    assert (tmp_path / "game/Game/data.wad").read_bytes() == b"bbbb"
    assert [result.committed_files for result in results] == [["client.dat"], ["Game/data.wad"]]
    assert [result.transferred_bytes for result in results] == [lcu_size, game_size]
    phases = [event.phase for event in events]
    start = events[phases.index("start")]
    ready = events[phases.index("plan_ready")]
    assert start.total_jobs == ready.total_jobs == 2
    assert start.total_bytes == ready.total_bytes == lcu_size + game_size
    assert phases.count("start") == 1
    assert phases[-1] == "sync_completed"
    assert events[-1].expanded_bytes == 8
    assert {event.operation_id for event in events} == {results[0].operation_id, results[1].operation_id}

    lcu_state = ManifestArchive(tmp_path / "lcu").load_installed()
    assert lcu_state is not None
    assert lcu_state.files == ["client.dat"]
    assert not (tmp_path / "game/.rman").exists()


def test_sync_many_partial_failure_isolated_per_target(tmp_path: Path) -> None:
    lcu, _ = _manifest("client.dat", b"aaaa", 1)
    game, _ = _manifest("Game/data.wad", b"bbbb", 2, fail=True)
    events = []
    with lcu, game:
        results = asyncio.run(
            sync_many(
                [SyncTarget(lcu, tmp_path / "lcu"), SyncTarget(game, tmp_path / "game")],
                progress_callback=events.append,
            ),
        )
    assert results[0].failed == [] and results[0].committed_files == ["client.dat"]
    assert results[1].failed == ["Game/data.wad"] and results[1].committed_files == []
    assert len(results[1].failures) == 1
    failure = results[1].failures[0]
    assert (failure.manifest_id, failure.bundle_id, failure.error.code) == (2, 1, "timeout")
    assert (tmp_path / "lcu/client.dat").read_bytes() == b"aaaa"
    lcu_state = ManifestArchive(tmp_path / "lcu").load_installed()
    assert lcu_state is not None
    assert lcu_state.files == ["client.dat"]
    assert ManifestArchive(tmp_path / "game").load_installed() is None
    assert events[-1].phase == "sync_failed"
    assert events[-1].failed_jobs == events[-1].succeeded_jobs == 1


def test_sync_many_empty_targets_returns_empty() -> None:
    assert asyncio.run(sync_many([])) == []


def test_sync_many_committed_files_split_after_failed_commit(tmp_path: Path) -> None:
    """第一个目标在传输期间被修改，第二个仍应独立收尾."""
    lcu, _ = _manifest("client.dat", b"aaaa", 1)
    game, _ = _manifest("Game/data.wad", b"bbbb", 2)
    client = tmp_path / "lcu/client.dat"

    def write_during_download(event: DownloadProgress) -> None:
        if event.phase == "finalize":
            client.write_bytes(b"user edit")

    with lcu, game:
        results = asyncio.run(
            sync_many(
                [SyncTarget(lcu, tmp_path / "lcu"), SyncTarget(game, tmp_path / "game")],
                progress_callback=write_during_download,
            ),
        )
    assert results[0].failed == ["client.dat"] and not results[0].committed_files
    assert results[0].failures[0].error.code == "target_changed"
    assert results[0].downloaded_bytes == 0 and results[0].missing_bytes == 4
    assert client.read_bytes() == b"user edit"
    assert ManifestArchive(tmp_path / "lcu").load_installed() is None
    assert results[1].committed_files == ["Game/data.wad"] and not results[1].failed
    assert (tmp_path / "game/Game/data.wad").read_bytes() == b"bbbb"
    assert ManifestArchive(tmp_path / "game").load_installed() is not None


@pytest.mark.parametrize("nested", [True, False])
def test_conflicting_roots_rejected_before_writes(tmp_path: Path, nested: bool) -> None:
    root = tmp_path / "installation"
    lcu, _ = _manifest("client.dat", b"aaaa", 1)
    game, _ = _manifest("lcu/client.dat", b"bbbb", 2)
    with lcu, game, pytest.raises(ManifestError, match="conflicting"):
        asyncio.run(sync_many([SyncTarget(lcu, root / "lcu" if nested else root), SyncTarget(game, root)]))
    assert not root.exists()
