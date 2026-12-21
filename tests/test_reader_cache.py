"""用带已知分片边界的 RMAN 验证按需读取、校验与缓存."""

import pytest
from rman_sample import build_manifest

from riotmanifest.errors import ManifestError
from riotmanifest.manifest import Manifest, restore

FILE_PATH = "DATA/FINAL/Test.bin"
BODY = b"ABCDEFGHI"


def _manifest(files: dict[str, list[bytes]], *, cache_bytes: int = 1024) -> Manifest:
    raw, bundles = build_manifest(files)
    return Manifest(raw, range_source=lambda b, o, n: bundles[b][o : o + n], cache_bytes=cache_bytes)


@pytest.mark.parametrize("cache_bytes", [0, 3])
def test_disabled_or_too_small_cache_does_not_retain_chunks(cache_bytes: int) -> None:
    with (
        _manifest({FILE_PATH: [BODY]}, cache_bytes=cache_bytes) as manifest,
        manifest.open(FILE_PATH) as source,
    ):
        assert source.read_at(0, len(BODY)) == source.read_at(0, len(BODY)) == BODY
        assert manifest.stats.cache_bytes == 0
        assert manifest.stats.requests == 2


def test_chunk_cache_lru_eviction() -> None:
    with (
        _manifest({FILE_PATH: [b"ABC", b"DEF", b"GHI"]}, cache_bytes=6) as manifest,
        manifest.open(FILE_PATH) as source,
    ):
        for offset in (0, 3, 0, 6, 0):
            assert source.read_at(offset, 3) == BODY[offset : offset + 3]
        assert manifest.stats.requests == 3
        assert manifest.stats.cache_bytes == 6
        assert source.read_at(3, 3) == b"DEF"
        assert manifest.stats.requests == 4


def test_read_range_boundaries() -> None:
    with _manifest({FILE_PATH: [b"ABC", b"DEF", b"GHI"]}) as manifest, manifest.open(FILE_PATH) as source:
        assert source.read_at(9, 0) == b""
        with pytest.raises(ManifestError, match="invalid_range"):
            source.read_at(-1, 1)
        with pytest.raises(ManifestError, match="out_of_bounds"):
            source.read_at(7, 3)
        assert manifest.stats.requests == 0
        assert tuple(source.read_many([(3, 3), (2, 4), (3, 3)])) == (b"DEF", b"CDEF", b"DEF")
        assert manifest.stats.decoded_bytes == 6


def test_download_chunk_bytes_target_size_mismatch() -> None:
    raw, bundles = build_manifest({FILE_PATH: [b"HELLO"]})
    with Manifest(raw) as manifest:
        file = manifest.files[FILE_PATH]
        chunk = file.chunks[0]._replace(size=32)
        with pytest.raises(ManifestError, match="size_mismatch") as raised:
            restore(chunk, file.hash_type, bundles[1])
        assert raised.value.expected == 32
        assert raised.value.actual == 5
