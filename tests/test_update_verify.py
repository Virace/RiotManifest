"""通过原生计划验证固定位置命中、参数选择和重复分片."""

import asyncio
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.update import ManifestUpdater, SyncMode, verify_file_chunks


def test_variable_chunk_boundaries(tmp_path: Path) -> None:
    raw, _ = build_manifest({"a.bin": [b"aaaa", b"bbbbbb", b"cc"]})
    path = tmp_path / "a.bin"
    path.write_bytes(b"aaaaXXXXXXcc")
    with Manifest(raw) as manifest:
        file = manifest.files["a.bin"]
        parts = file.plan([(0, file.size)]).parts
        assert [part.output for part in parts] == [0, 4, 10]
        assert [part.length for part in parts] == [4, 6, 2]
        result = verify_file_chunks(file, path)
    assert result.reused_bytes == 6
    assert result.missing_bytes == 6


@pytest.mark.parametrize(
    ("data", "complete", "reused", "missing"),
    [
        pytest.param(b"aaaabbbbbb", True, 10, 0, id="all-hits"),
        pytest.param(b"aaaaXXXXXX", False, 4, 6, id="corrupt-tail"),
        pytest.param(None, False, 0, 10, id="absent"),
        pytest.param(b"aaaabbb", False, 4, 6, id="short"),
        pytest.param(b"aaaabbbbbbtail", False, 10, 0, id="extra-tail"),
    ],
)
def test_verify_fixed_offsets(
    tmp_path: Path, data: bytes | None, complete: bool, reused: int, missing: int
) -> None:
    raw, _ = build_manifest({"a.bin": [b"aaaa", b"bbbbbb"]})
    path = tmp_path / "a.bin"
    if data is not None:
        path.write_bytes(data)
    with Manifest(raw) as manifest:
        result = verify_file_chunks(manifest.files["a.bin"], path)

    assert result.exists == (data is not None)
    assert result.complete is complete
    assert result.reused_bytes == reused
    assert result.missing_bytes == missing
    assert (path.read_bytes() if path.exists() else None) == data


@pytest.mark.parametrize(
    ("parameters", "index", "code"),
    [
        ((), 0, "missing_parameters"),
        ((4,), 2, "invalid_parameter"),
        ((9,), 0, "unsupported_hash"),
    ],
)
def test_unverifiable_input_cannot_be_reused(
    tmp_path: Path,
    parameters: tuple[int, ...],
    index: int,
    code: str,
) -> None:
    """即使另一个算法恰好会命中也不能猜测成功."""
    raw, _ = build_manifest({"a.bin": [b"aaaa"]}, parameters=parameters, indices={"a.bin": index})
    path = tmp_path / "a.bin"
    path.write_bytes(b"aaaa")
    with Manifest(raw) as manifest:
        with pytest.raises(ManifestError) as error:
            verify_file_chunks(manifest.files["a.bin"], path)
        assert error.value.code == code
        with pytest.raises(ManifestError) as error:
            asyncio.run(ManifestUpdater(manifest, tmp_path).sync())
        assert error.value.code == code
        assert error.value.stage == "parameters"
    assert path.read_bytes() == b"aaaa"
    assert not (tmp_path / ".rman").exists()


def test_default_and_explicit_algorithms_in_same_manifest(tmp_path: Path) -> None:
    raw, _ = build_manifest(
        {"old.bin": [b"aaaa"], "new.bin": [b"aaaa"]},
        parameters=(3, 4),
        indices={"new.bin": 1},
    )
    path = tmp_path / "local.bin"
    path.write_bytes(b"aaaa")
    with Manifest(raw) as manifest:
        assert verify_file_chunks(manifest.files["old.bin"], path).complete
        assert verify_file_chunks(manifest.files["new.bin"], path).complete
        path.write_bytes(b"XXXX")
        assert verify_file_chunks(manifest.files["old.bin"], path).missing_bytes == 4
        assert verify_file_chunks(manifest.files["new.bin"], path).missing_bytes == 4


def test_verify_progress_accounts_for_all_positions_and_missing_files(tmp_path: Path) -> None:
    raw, _ = build_manifest({"a.bin": [b"aaaa", b"bbbbbb"], "absent.bin": [b"cccc"]})
    (tmp_path / "a.bin").write_bytes(b"aaaaXXXXXX")
    events = []
    with Manifest(raw) as manifest:
        result = asyncio.run(
            ManifestUpdater(manifest, tmp_path).sync(
                mode=SyncMode.VERIFY_ONLY, progress_callback=events.append
            ),
        )
    final = [event for event in events if event.phase == "verify"][-1]
    assert final.finished_jobs == final.total_jobs == 2
    assert final.finished_bytes == final.total_bytes == 14
    assert result.reused_bytes == 4
    assert result.missing_bytes == 10


def test_verify_duplicate_chunk_judged_per_position(tmp_path: Path) -> None:
    raw, bundles = build_manifest({"a.bin": [b"aaaa", b"aaaa"]})
    path = tmp_path / "a.bin"
    path.write_bytes(b"aaaaXXXX")

    def read(bundle: int, offset: int, length: int) -> bytes:
        return bundles[bundle][offset : offset + length]

    with Manifest(raw, range_source=read) as manifest:
        result = verify_file_chunks(manifest.files["a.bin"], path)
        assert not result.complete
        assert result.reused_bytes == result.missing_bytes == 4
        repaired = asyncio.run(ManifestUpdater(manifest, tmp_path).sync(mode=SyncMode.REPAIR))
    assert repaired.downloaded_bytes == repaired.reused_bytes == 4
    assert path.read_bytes() == b"aaaaaaaa"
