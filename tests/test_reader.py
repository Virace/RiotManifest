"""验证公开区间源的流语义、共享请求和传输边界，格式兼容另用真实清单验收."""

from __future__ import annotations

import asyncio
import io
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest
from rman_sample import build_manifest, reference_id

from riotmanifest import Manifest, ManifestError, ReadBatch


def test_batch_costs_preserve_requests_and_deduplicate_across_files() -> None:
    a, b, c, d = (bytes([value]) * 4096 for value in range(4))
    raw, bundles = build_manifest({"map": [a, b, c, d], "other": [a, a]}, chunks_per_bundle=1)
    # 每个 Bundle 只有一个分片，压缩成本直接取输入长度，避免绑定 Zstd 版本。
    ca, cb, cc, cd = map(len, bundles.values())
    ranges = [(0, 1024), (512, 512), (4096, 1024), (8192, 1024)]
    with Manifest(raw, range_source=lambda *_: pytest.fail("规划不应读取 Bundle")) as manifest:
        file = manifest.files["map"]
        assert file.plan_batches(ranges, max_logical_bytes=16384, max_expanded_bytes=8192) == (
            ReadBatch(0, 3, 2560, 8192, ca + cb, ca + cb, False),
            ReadBatch(3, 4, 1024, 4096, cc, cc, False),
        )
        assert file.plan_batches([(0, 12288), (12288, 1024)], max_expanded_bytes=8192) == (
            ReadBatch(0, 1, 12288, 12288, ca + cb + cc, ca + cb + cc, True),
            ReadBatch(1, 2, 1024, 4096, cd, cd, False),
        )
        requests = [(file, 0, 1), ("other", 4095, 2), (file, 0, 1), ("other", 8192, 0)]
        assert manifest.plan_batches(requests, max_expanded_bytes=4096) == (ReadBatch(0, 4, 4, 4096, ca, ca, False),)
        assert file.plan_batches([]) == ()
        with pytest.raises(ManifestError) as error:
            file.plan_batches([*ranges, (16384, 1)], max_logical_bytes=0)
        assert (error.value.stage, error.value.code) == ("plan", "out_of_bounds")


def test_overlapping_reads_and_borrowed_windows() -> None:
    raw, bundles = build_manifest({"voice.wad": [b"abc", b"DEFG", b"abc"]})
    calls = []

    def fetch(bundle_id: int, offset: int, length: int) -> bytes:
        """保留实际传输区间，重复逻辑引用不应重复请求."""
        calls.append((bundle_id, offset, length))
        return bundles[bundle_id][offset : offset + length]

    with Manifest(raw, range_source=fetch, cache_bytes=7) as manifest, manifest.open("voice.wad") as stream:
        assert stream.read_at(10, 0) == b""
        with pytest.raises(ManifestError) as failure:
            stream.read_many([(1, 2), (2**64 - 1, 1)])
        assert failure.value.code == "overflow"
        assert not calls

        assert stream.read_many([(6, 4), (0, 7), (2, 3), (6, 4)]) == [b"Gabc", b"abcDEFG", b"cDE", b"Gabc"]
        assert stream.tell() == 0
        with stream.window(2, 6) as window:
            assert (window.name, window.size) == ("voice.wad", 6)
            with pytest.raises(ManifestError) as invalid:
                window.read_at(5, 2)
            assert invalid.value.code == "out_of_bounds"
            window.seek(-2, io.SEEK_END)
            assert window.read(5) == b"Ga"
            child = window.window(1, 3)
            assert child.read() == b"DEF"
        with pytest.raises(ManifestError) as closed:
            child.read_at(0, 0)
        assert closed.value.code == "closed"
        assert stream.read(3) == b"abc"
        assert calls == [(1, 0, len(bundles[1]))]
        assert manifest.stats.cache_bytes == 7
    assert manifest.stats.cache_bytes == 0


def test_cancelling_prefetch_does_not_cancel_a_shared_read() -> None:
    raw, bundles = build_manifest({"voice.wad": [b"abcdef"]})
    started, release = Event(), Event()

    def fetch(bundle_id: int, offset: int, length: int) -> bytes:
        """保持请求在途，直到首个等待者取消为止."""
        started.set()
        if not release.wait(5):
            raise TimeoutError
        return bundles[bundle_id][offset : offset + length]

    async def run() -> None:
        """在两个文件窗口间共享在途请求，取消预取不应触发第二次传输."""
        with (
            Manifest(raw, range_source=fetch, max_retries=0) as manifest,
            manifest.open("voice.wad") as stream,
            stream.window(1, 4) as window,
        ):
            prefetch = asyncio.create_task(stream.prefetch([(0, 2)]))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                other = asyncio.create_task(window.aread_at(0, 4))
                await asyncio.sleep(0)
                prefetch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await prefetch
            finally:
                release.set()
            assert await asyncio.wait_for(other, 5) == b"bcde"
            assert stream.read_at(5, 1) == b"f"
            stats = manifest.stats
            assert (stats.requests, stats.shared_hits, stats.cache_hits) == (1, 1, 1)
            assert stats.logical_bytes == 5

    asyncio.run(run())


def test_short_and_corrupt_reads_cannot_seed_cache_or_move_cursor(tmp_path: Path) -> None:
    raw, bundles = build_manifest({"voice.wad": [b"good"]})
    _, other = build_manifest({"voice.wad": [b"evil"]})
    bundle = tmp_path / "0000000000000001.bundle"
    bundle.write_bytes(bundles[1][:-1])

    with (
        Manifest(raw, range_source=tmp_path, max_retries=0) as manifest,
        manifest.open("voice.wad") as stream,
    ):
        with pytest.raises(ManifestError) as short:
            stream.read()
        assert short.value.code == "short_read"
        assert (short.value.expected, short.value.actual) == (len(bundles[1]), len(bundles[1]) - 1)
        bundle.write_bytes(other[1])
        with pytest.raises(ManifestError) as mismatch:
            stream.read()
        error = mismatch.value
        assert (error.code, error.stage) == ("hash_mismatch", "verify")
        assert (error.expected, error.actual) == (reference_id(b"good", 4), reference_id(b"evil", 4))
        assert error.operation_id and error.request_id and error.chunk_id == error.expected
        assert error.context["logical_ranges"] == ((0, 4),)
        assert stream.tell() == manifest.stats.cache_bytes == 0
        bundle.write_bytes(bundles[1])
        assert stream.read() == b"good"
        assert manifest.stats.requests == 3


def test_reject_wrong_http_ranges_before_consuming_body(caplog: pytest.LogCaptureFixture) -> None:
    raw, bundles = build_manifest({"voice.wad": [b"valid"]})
    compressed = bundles[1]
    requests = []
    release = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            """前两次只回头部，试图接收错误正文的实现会超时."""
            requests.append(self.headers.get("Range"))
            number = len(requests)
            self.send_response_only(200 if number == 1 else 206)
            if number == 2:
                self.send_header("Content-Range", f"bytes 1-{len(compressed)}/*")
            elif number == 3:
                self.send_header("Content-Range", f"bytes 0-{len(compressed) - 1}/*")
            self.send_header("Content-Length", str(len(compressed)))
            self.end_headers()
            if number == 3:
                self.wfile.write(compressed)
            else:
                release.wait(5)

    caplog.set_level(logging.DEBUG, logger="riotmanifest.reader")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/bundles/?token=private-test-value"
        try:
            with (
                Manifest(raw, bundle_urls=[url], timeout=1, max_retries=0) as manifest,
                manifest.open("voice.wad") as stream,
            ):
                for code in ("range_ignored", "range_mismatch"):
                    with pytest.raises(ManifestError) as failed:
                        stream.read()
                    assert failed.value.code == code
                    assert manifest.stats.transferred_bytes == 0
                assert stream.read() == b"valid"
        finally:
            release.set()
            server.shutdown()
            thread.join()
    assert requests == [f"bytes=0-{len(compressed) - 1}"] * 3
    events = [record for record in caplog.records if record.name == "riotmanifest.reader"]
    assert "private-test-value" not in repr([record.__dict__ for record in events])
    failures = [record for record in events if record.levelno == logging.ERROR]
    assert [record.code for record in failures] == ["range_ignored", "range_mismatch"]
    assert failures[-1].operation_id == failed.value.operation_id
    assert failures[-1].request_id == failed.value.request_id
