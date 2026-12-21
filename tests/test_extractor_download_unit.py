"""用带已知分片边界的真实 RMAN 和 WAD 验证按需读取、校验与缓存."""

from pathlib import Path

import pytest
from league_tools.formats.wad.builder import WADBuilder
from rman_sample import build_manifest

from riotmanifest.errors import ManifestError
from riotmanifest.extractor import WADExtractor
from riotmanifest.manifest import Manifest, restore

WAD_PATH = "DATA/FINAL/Test.wad.client"
ENTRY = "assets/Test.bin"
BODY = b"ABCDEFGHI"


def _wad(data: bytes = BODY) -> bytes:
    return WADBuilder().add(ENTRY, data, compression="raw").to_bytes()


def _manifest(files: dict[str, list[bytes]], *, cache_bytes: int = 1024) -> Manifest:
    raw, bundles = build_manifest(files)
    return Manifest(raw, range_source=lambda b, o, n: bundles[b][o : o + n], cache_bytes=cache_bytes)


def test_extractor_instances_are_independent() -> None:
    raw, bundles = build_manifest({WAD_PATH: [_wad()]})
    with Manifest(raw, range_source=lambda b, o, n: bundles[b][o : o + n]) as manifest:
        with (
            WADExtractor(manifest) as borrowed,
            WADExtractor(raw, range_source=lambda b, o, n: bundles[b][o : o + n]) as owned,
        ):
            assert borrowed.manifest is manifest
            assert owned.manifest is not manifest
            assert borrowed.get_wad_header(WAD_PATH).files
            assert owned.manifest.stats.requests == 0

        assert owned.manifest.closed
        assert not manifest.closed
        with pytest.raises(ManifestError, match="closed"):
            borrowed.get_wad_header(WAD_PATH)
        with WADExtractor(manifest) as reopened:
            assert reopened.extract_files({WAD_PATH: [ENTRY]}).files[WAD_PATH][ENTRY] == BODY
        assert manifest.stats.requests == 1


def test_init_requires_valid_manifest_or_source() -> None:
    with pytest.raises(TypeError, match="Manifest"):
        WADExtractor(object())
    with _manifest({WAD_PATH: [_wad()]}) as manifest, pytest.raises(TypeError, match="Manifest"):
        WADExtractor(manifest, cache_bytes=4)


@pytest.mark.parametrize("cache_bytes", [0, 3])
def test_disabled_or_too_small_cache_does_not_retain_chunks(cache_bytes: int) -> None:
    with (
        _manifest({WAD_PATH: [BODY]}, cache_bytes=cache_bytes) as manifest,
        manifest.open(WAD_PATH) as source,
    ):
        assert source.read_at(0, len(BODY)) == source.read_at(0, len(BODY)) == BODY
        assert manifest.stats.cache_bytes == 0
        assert manifest.stats.requests == 2


def test_chunk_cache_lru_eviction() -> None:
    with (
        _manifest({WAD_PATH: [b"ABC", b"DEF", b"GHI"]}, cache_bytes=6) as manifest,
        manifest.open(WAD_PATH) as source,
    ):
        for offset in (0, 3, 0, 6, 0):
            assert source.read_at(offset, 3) == BODY[offset : offset + 3]
        assert manifest.stats.requests == 3
        assert manifest.stats.cache_bytes == 6
        assert source.read_at(3, 3) == b"DEF"
        assert manifest.stats.requests == 4


def test_get_wad_header_without_fetching_the_body_then_cross_chunk() -> None:
    archive = _wad()
    header = archive[: -len(BODY)]
    with _manifest({WAD_PATH: [header, BODY[:5], BODY[5:]]}) as manifest, WADExtractor(manifest) as extractor:
        file = manifest.files[WAD_PATH]
        snapshot = extractor.get_wad_header(file)
        assert snapshot.files[0].offset == len(header)
        assert snapshot.files[0].path_hash == snapshot.get_hash(ENTRY)
        assert manifest.stats.decoded_bytes == len(header)
        with extractor.open_entry(file, snapshot.files[0].path_hash) as stream:
            stream.seek(3)
            assert stream.read(5) == b"DEFGH"
        assert manifest.stats.decoded_bytes == len(archive)
        requests = manifest.stats.requests
        results = extractor.extract_files({"test.wad.client": [ENTRY, ENTRY]})
        assert not results.failures
        assert results.files == {"test.wad.client": {ENTRY: BODY}}
        assert manifest.stats.requests == requests


def test_read_wad_range_boundaries() -> None:
    with _manifest({WAD_PATH: [b"ABC", b"DEF", b"GHI"]}) as manifest, manifest.open(WAD_PATH) as source:
        assert source.read_at(9, 0) == b""
        with pytest.raises(ManifestError, match="invalid_range"):
            source.read_at(-1, 1)
        with pytest.raises(ManifestError, match="out_of_bounds"):
            source.read_at(7, 3)
        assert manifest.stats.requests == 0
        assert tuple(source.read_many([(3, 3), (2, 4), (3, 3)])) == (b"DEF", b"CDEF", b"DEF")
        assert manifest.stats.decoded_bytes == 6


def test_extract_files_reuses_chunks_across_wads() -> None:
    other = "DATA/FINAL/Other.wad.client"
    header = _wad()[: -len(BODY)]
    other_header = WADBuilder().add("other.bin", BODY, compression="raw").to_bytes()[: -len(BODY)]
    with (
        _manifest({WAD_PATH: [header, BODY], other: [other_header, BODY]}) as manifest,
        WADExtractor(manifest) as extractor,
    ):
        results = extractor.extract_files({WAD_PATH: [ENTRY], other: ["other.bin"]})
        assert results.files == {WAD_PATH: {ENTRY: BODY}, other: {"other.bin": BODY}}
        assert manifest.stats.decoded_bytes == len(header) + len(other_header) + len(BODY)


def test_download_chunk_bytes_source_error_raises() -> None:
    raw, _ = build_manifest({WAD_PATH: [_wad()]})

    def failing_source(*args) -> bytes:
        raise TimeoutError("do-not-echo")

    with WADExtractor(raw, range_source=failing_source, max_retries=2) as extractor:
        with pytest.raises(ManifestError, match="timeout") as raised:
            extractor.get_wad_header(WAD_PATH)
        assert raised.value.retryable
        assert raised.value.bundle_id == 1
        assert extractor.manifest.stats.requests == 3
        assert "do-not-echo" not in repr(raised.value.context)


@pytest.mark.parametrize("mode,expected", [("short", "short_read"), ("bad", "decompression_failed")])
def test_extract_files_keeps_corruption_and_short_read_errors(mode: str, expected: str) -> None:
    raw, bundles = build_manifest({WAD_PATH: [_wad()]})
    payload = bundles[1][:-1] if mode == "short" else b"!" * len(bundles[1])
    with WADExtractor(raw, range_source=lambda b, o, n: payload, max_retries=0) as extractor:
        results = extractor.extract_files({WAD_PATH: [ENTRY]})
        assert results.files[WAD_PATH][ENTRY] is None
        (failure,) = results.failures
        assert failure.code == expected
        assert failure.wad == WAD_PATH
        assert failure.path == ENTRY
        assert failure.context["bundle_id"] == 1


def test_download_chunk_bytes_target_size_mismatch() -> None:
    raw, bundles = build_manifest({WAD_PATH: [b"HELLO"]})
    with Manifest(raw) as manifest:
        file = manifest.files[WAD_PATH]
        chunk = file.chunks[0]._replace(size=32)
        with pytest.raises(ManifestError, match="size_mismatch") as raised:
            restore(chunk, file.hash_type, bundles[1])
        assert raised.value.expected == 32
        assert raised.value.actual == 5


def test_extract_files_errors_are_local_to_the_target() -> None:
    files = {WAD_PATH: [_wad()], "broken.wad.client": [b"broken"], "sub/Test.wad.client": [_wad()]}
    with _manifest(files) as manifest, WADExtractor(manifest) as extractor:
        targets = {
            WAD_PATH: [ENTRY, "missing"],
            "missing.wad.client": [ENTRY],
            "broken.wad.client": [ENTRY],
            "Test.wad.client": [ENTRY],
        }
        results = extractor.extract_files(targets)
        assert results.files[WAD_PATH] == {ENTRY: BODY, "missing": None}
        assert {(f.wad, f.path, f.code) for f in results.failures} == {
            (WAD_PATH, "missing", "wad_entry_not_found"),
            ("missing.wad.client", ENTRY, "wad_not_found"),
            ("broken.wad.client", ENTRY, "invalid_wad"),
            ("Test.wad.client", ENTRY, "ambiguous_wad"),
        }


def test_extract_files_to_disk_rejects_escape_and_keeps_siblings(tmp_path: Path) -> None:
    unsafe = ("../escape.bin", "/abs.bin", "C:/file.bin", "NUL.bin", "file:alternate", "name.")
    builder = WADBuilder().add(ENTRY, BODY)
    for path in unsafe:
        builder.add(path, b"unsafe")
    with _manifest({WAD_PATH: [builder.to_bytes()]}) as manifest, WADExtractor(manifest) as extractor:
        results = extractor.extract_files_to_disk({WAD_PATH: [ENTRY, *unsafe, "missing"]}, tmp_path)
    output = tmp_path / "Test.wad.client" / ENTRY
    assert output.read_bytes() == BODY
    assert results.files[WAD_PATH][ENTRY] == output
    assert all(results.files[WAD_PATH][path] is None for path in (*unsafe, "missing"))
    assert {f.path for f in results.failures if f.code == "invalid_output_path"} == set(unsafe)
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == {output}


def test_extract_files_to_disk_rejects_both_sides_of_collisions(tmp_path: Path) -> None:
    same_basename = "other/Test.wad.client"
    parent = tmp_path / "Test.wad.client"
    parent.mkdir()
    original = parent / ENTRY
    original.parent.mkdir()
    original.write_bytes(b"keep")
    conflicts = [ENTRY, ENTRY + "/child", "dir", "dir/child", "case.bin", "CASE.bin"]
    with (
        _manifest({WAD_PATH: [_wad()], same_basename: [_wad(b"other")]}) as manifest,
        WADExtractor(manifest) as extractor,
    ):
        result = extractor.extract_files_to_disk({WAD_PATH: conflicts, same_basename: [ENTRY]}, tmp_path)
        assert manifest.stats.requests == 0
    assert original.read_bytes() == b"keep"
    assert len(result.failures) == len(conflicts) + 1
    assert all(item.code == "duplicate_target" for item in result.failures)
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == {original}
