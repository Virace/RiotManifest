"""受管文件状态的解析、边界与原子更新."""

import json
from pathlib import Path

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.update.state import STATE_SCHEMA, FileStamp, InstalledFile, ManifestArchive


def _record(root: Path, name: str, data: bytes = b"sample") -> InstalledFile:
    """为已知正文和磁盘身份准备受管记录，不靠读取状态本身生成预期."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    raw, _ = build_manifest({name: [data]})
    with Manifest(raw) as manifest:
        return InstalledFile.capture(manifest.files[name], FileStamp.read(path))


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    archive = ManifestArchive(tmp_path)
    names = ["DATA/b.bin", "Config/a.json"]
    records = {name: _record(tmp_path, name) for name in names}
    archive.save(0x037EC59D5BD7C5D3, records)

    state = archive.load_installed()
    assert state is not None
    assert state.schema == STATE_SCHEMA
    assert state.manifest_id == "037EC59D5BD7C5D3"
    assert state.updated_at
    assert state.files == ["Config/a.json", "DATA/b.bin"]
    assert state.records == records
    assert str(tmp_path) not in archive.installed_file.read_text(encoding="utf-8")


def test_load_missing_or_corrupt_returns_none(tmp_path: Path) -> None:
    archive = ManifestArchive(tmp_path)
    assert archive.load_installed() is None

    archive.root.mkdir()
    archive.installed_file.write_text("{broken json", "utf-8")
    assert archive.load_installed() is None


@pytest.mark.parametrize("schema", [1, 2, 99, True, 3.0])
def test_unsupported_schema_grants_no_ownership(tmp_path: Path, schema: int | float) -> None:
    archive = ManifestArchive(tmp_path)
    archive.root.mkdir()
    archive.installed_file.write_text(
        json.dumps(
            {
                "schema": schema,
                "manifest_id": "0000000000000001",
                "manifest_file": "manifests/0000000000000001.manifest",
                "files": ["user.bin"],
                "updated_at": "2026-01-01T00:00:00Z",
                "records": {},
            },
        ),
        "utf-8",
    )
    assert archive.load_installed() is None


@pytest.mark.parametrize(
    "path",
    [
        "/absolute.bin",
        "trailing/",
        "double//segment.bin",
        "./dot.bin",
        "parent/../escape.bin",
        "bad:segment/file.bin",
        "dir/bad:segment.bin",
        r"..\outside.bin",
        ".rman/installed.json",
    ],
)
def test_state_paths_reject_malformed_segments(tmp_path: Path, path: str) -> None:
    archive = ManifestArchive(tmp_path)
    record = _record(tmp_path, "a.bin")
    with pytest.raises(ManifestError, match="unsafe_path"):
        archive.save(1, {path: record})
    assert not archive.root.exists()

    archive.save(1, {"a.bin": record})
    value = json.loads(archive.installed_file.read_text("utf-8"))
    value["records"][path] = value["records"].pop("a.bin")
    archive.installed_file.write_text(json.dumps(value), encoding="utf-8")
    assert archive.load_installed() is None


@pytest.mark.parametrize("bad_id", ["/absolute.manifest", "manifests//bad.manifest", "bad:id.manifest", "1"])
def test_load_rejects_invalid_manifest_id(tmp_path: Path, bad_id: str) -> None:
    archive = ManifestArchive(tmp_path)
    archive.save(1, {})
    value = json.loads(archive.installed_file.read_text("utf-8"))
    value["manifest_id"] = bad_id
    archive.installed_file.write_text(json.dumps(value), "utf-8")
    assert archive.load_installed() is None


@pytest.mark.parametrize("records", [None, "missing", [], {"a.bin": {}}, {"a.bin": "not a record"}])
def test_load_requires_managed_records(tmp_path: Path, records: object) -> None:
    archive = ManifestArchive(tmp_path)
    archive.save(1, {})
    value = json.loads(archive.installed_file.read_text("utf-8"))
    if records == "missing":
        del value["records"]
    else:
        value["records"] = records
    archive.installed_file.write_text(json.dumps(value), "utf-8")
    assert archive.load_installed() is None


def test_save_rejects_string_instead_of_file_records(tmp_path: Path) -> None:
    archive = ManifestArchive(tmp_path)
    with pytest.raises(ValueError):
        archive.save(1, "a.bin")  # type: ignore[arg-type]


def test_save_never_cleans_old_manifest_directory(tmp_path: Path) -> None:
    """3.0 不取用旧存档目录，不能再按后缀删除其中的未知文件."""
    archive = ManifestArchive(tmp_path)
    existing = archive.root / "manifests" / "user.manifest"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"user")
    for version in range(1, 4):
        archive.save(version, {})
    state = archive.load_installed()
    assert state is not None and state.manifest_id == "0000000000000003"
    assert existing.read_bytes() == b"user"


def test_save_atomicity_keeps_old_state_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = ManifestArchive(tmp_path)
    archive.save(1, {"a.bin": _record(tmp_path, "a.bin")})
    before = archive.installed_file.read_bytes()

    def broken_replace(src: Path, dst: Path) -> None:
        raise OSError("mock replace failure")

    monkeypatch.setattr("riotmanifest.update.state.os.replace", broken_replace)
    with pytest.raises(OSError):
        archive.save(2, {})
    assert archive.installed_file.read_bytes() == before
    state = archive.load_installed()
    assert state is not None and state.manifest_id == "0000000000000001"
    assert not list(archive.root.glob("*.tmp"))


def test_cleanup_checks_content_even_if_metadata_matches(tmp_path: Path) -> None:
    """身份与大小相同仍不足以证明内容可删，强制用旧分片边界复核."""
    record = _record(tmp_path, "a.bin", b"abcd")
    path = tmp_path / "a.bin"
    path.write_bytes(b"edit")
    # 模拟时间戳精度不足，编辑后可见的元数据仍与记录一致。
    stale = InstalledFile(FileStamp.read(path), record.digest, record.hash_type, record.chunk_sizes)

    assert not stale.remove_if_unchanged(tmp_path, "a.bin")
    assert path.read_bytes() == b"edit"


def test_state_id_matches_input_stored_on_disk(tmp_path: Path) -> None:
    raw, _ = build_manifest({"file.bin": [b"data"]}, manifest_id=0xABCD)
    path = tmp_path / "a.manifest"
    path.write_bytes(raw)
    with Manifest(path) as manifest:
        assert manifest.manifest_id == 0xABCD
        assert manifest.files["file.bin"].size == 4
