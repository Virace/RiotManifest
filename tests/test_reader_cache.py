"""用带已知分片边界的 RMAN 验证按需读取、校验与缓存."""

import asyncio
from threading import Event

import pytest
from rman_sample import build_manifest, reference_id

from riotmanifest import ChunkKey, Manifest, ManifestError, verify_chunk
from riotmanifest.manifest import restore

FILE_PATH = "DATA/FINAL/Test.bin"
BODY = b"ABCDEFGHI"


@pytest.mark.parametrize("algorithm", [1, 2, 3, 4])
def test_verify_expanded_chunk_without_source(algorithm: int) -> None:
    raw, bundles = build_manifest({FILE_PATH: [BODY, BODY[::-1]]}, hash_type=algorithm)
    with Manifest(raw, range_source=lambda *_: pytest.fail("独立校验不应访问来源")) as manifest:
        file = manifest.files[FILE_PATH]
        chunk, other = file.chunks
        assert chunk.id == reference_id(BODY, algorithm)
        assert restore(chunk, algorithm, bundles[1][: chunk.compressed_size]) == BODY
        verify_chunk(chunk, file.hash_type, BODY)
        with pytest.raises(ManifestError, match="verify/size_mismatch") as short:
            verify_chunk(chunk, algorithm, BODY[:-1])
        assert (short.value.expected, short.value.actual) == (9, 8)
        with pytest.raises(ManifestError, match="verify/hash_mismatch") as mismatch:
            verify_chunk(chunk, algorithm, b"X" + BODY[1:])
        assert mismatch.value.chunk_id == chunk.id
        assert mismatch.value.actual == reference_id(b"X" + BODY[1:], algorithm)
        with pytest.raises(ManifestError, match="verify/hash_mismatch"):
            verify_chunk(other, algorithm, BODY)
        with pytest.raises(ManifestError, match="parameters/unsupported_hash"):
            verify_chunk(chunk, 9, BODY)
        assert manifest.stats.requests == 0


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


class _Store(dict[ChunkKey, bytes]):
    def put(self, key: ChunkKey, data: bytes) -> None:
        self[key] = data


def test_store_reuses_relocated_chunk_and_repairs_corruption() -> None:
    store = _Store()
    first, old = build_manifest({"old": [BODY]}, manifest_id=1)
    with Manifest(first, range_source=lambda b, o, n: old[b][o : o + n], chunk_store=store) as m, m.open("old") as s:
        assert s.read_at(2, 1) == b"C"
    key = ChunkKey(4, reference_id(BODY, 4), len(BODY))
    assert store == {key: BODY}

    second, new = build_manifest({"other": [b"x"], "new": [BODY, b"end"]}, manifest_id=2, chunks_per_bundle=1)
    calls = []

    def fetch(bundle: int, offset: int, length: int) -> bytes:
        calls.append((bundle, offset, length))
        return new[bundle][offset : offset + length]

    with Manifest(second, range_source=fetch, chunk_store=store, cache_bytes=0) as m, m.open("new") as s:
        assert s.read_many([(7, 5), (0, 1), (7, 5)]) == [b"HIend", b"A", b"HIend"]
        assert calls == [(3, 0, len(new[3]))]
        assert (m.stats.store_hits, m.stats.useful_bytes, m.stats.decoded_bytes) == (1, len(new[3]), 3)
        store[key] = BODY[::-1]
        assert s.read_at(0, 3) == b"ABC"
        assert calls[-1] == (2, 0, len(new[2]))
        assert store[key] == BODY
        del store[key]
        store[key._replace(hash_type=3)] = store[key._replace(size=2)] = BODY
        assert s.read_at(0, 1) == b"A"
        assert len(calls) == 3
        assert m.stats.store_errors == 1


def test_failed_store_is_optional_and_does_not_consume_retries() -> None:
    class Broken:
        def get(self, key: ChunkKey) -> bytes:
            raise OSError

        def put(self, key: ChunkKey, data: bytes) -> None:
            raise PermissionError

    raw, bundles = build_manifest({"a": [BODY]})
    with Manifest(raw, range_source=lambda *_: bundles[1], chunk_store=Broken(), max_retries=0) as m:
        with m.open("a") as s:
            assert s.read_at(0, 1) == s.read_at(0, 1) == b"A"
        assert (m.stats.requests, m.stats.store_errors, m.stats.cache_hits) == (1, 2, 1)


def test_shared_store_lookup_survives_prefetch_cancellation() -> None:
    started, release = Event(), Event()

    class Slow:
        def get(self, key: ChunkKey) -> bytes:
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return BODY

        def put(self, key: ChunkKey, data: bytes) -> None:
            pytest.fail("存储命中无需回写")

    async def run() -> None:
        raw, _ = build_manifest({"a": [BODY]})
        with Manifest(raw, range_source=lambda *_: pytest.fail("命中不应回源"), chunk_store=Slow()) as m, m.open("a") as s:
            prefetch = asyncio.create_task(s.prefetch([(0, 1)]))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                read = asyncio.create_task(s.aread_at(1, 2))
                await asyncio.sleep(0)
                prefetch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await prefetch
            finally:
                release.set()
            assert await asyncio.wait_for(read, 5) == b"BC"
            assert (m.stats.shared_hits, m.stats.store_hits, m.stats.requests) == (1, 1, 0)

    asyncio.run(run())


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
