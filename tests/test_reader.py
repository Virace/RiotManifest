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


def test_multi_range_uses_only_missing_segments_and_shares_inflight() -> None:
    raw, bundles = build_manifest({"map": [bytes([x]) for x in b"ABCDEF"]}, chunks_per_bundle=5)
    n = len(bundles[2])
    calls = []
    started, release = Event(), Event()

    class Source:
        def __call__(self, bundle, offset, length):
            calls.append((bundle, ((offset, length),)))
            return bundles[bundle][offset : offset + length]

        def read_ranges(self, bundle, ranges):
            calls.append((bundle, ranges))
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return [(o, bundles[bundle][o : o + length]) for o, length in reversed(ranges)]

    async def run() -> None:
        with Manifest(raw, range_source=Source(), read_max_ranges=8, max_retries=0) as m, m.open("map") as s:
            assert await s.aread_at(2, 1) == b"C"
            batch = asyncio.create_task(s.aread_many([(4, 2), (2, 1), (0, 1), (4, 1)]))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                other = asyncio.create_task(s.aread_at(0, 1))
                await asyncio.sleep(0)
                other.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await other
            finally:
                release.set()
            assert await asyncio.wait_for(batch, 5) == [b"EF", b"C", b"A", b"E"]
            assert (m.stats.requests, m.stats.cache_hits, m.stats.shared_hits) == (3, 1, 1)
            assert m.stats.transferred_bytes == m.stats.useful_bytes == 4 * n

    asyncio.run(run())
    assert sorted(calls) == [(1, ((0, n), (4 * n, n))), (1, ((2 * n, n),)), (2, ((0, n),))]


def test_multi_range_gap_budget_is_shared_by_the_whole_request() -> None:
    raw, bundles = build_manifest({"map": [bytes([i]) for i in range(8)]})
    unit = len(bundles[1]) // 8
    calls = []

    class Source:
        def __call__(self, bundle, offset, length):
            calls.append(((offset, length),))
            return bundles[bundle][offset : offset + length]

        def read_ranges(self, bundle, ranges):
            calls.append(ranges)
            return [(o, bundles[bundle][o : o + n]) for o, n in ranges]

    # 两段各跨过一个 10 字节的间隙，单次预算仅够其中一段。
    with (
        Manifest(raw, range_source=Source(), read_max_ranges=8, read_gap_bytes=unit) as m,
        m.open("map") as s,
    ):
        indices = (0, 2, 5, 7)
        assert s.read_many([(i, 1) for i in indices]) == [bytes([i]) for i in indices]
    assert sorted(calls) == [((0, 3 * unit),), ((5 * unit, 3 * unit),)]


@pytest.mark.parametrize("repair", [True, False])
def test_multi_range_retries_only_corrupt_part_with_original_budget(repair: bool) -> None:
    raw, bundles = build_manifest({"file": [b"A", b"B", b"C"]})
    n = len(bundles[1]) // 3
    calls = []

    class Source:
        def __call__(self, bundle, offset, length):
            calls.append(((offset, length),))
            return bundles[1][-n:] if repair else bundles[1][:n]

        def read_ranges(self, bundle, ranges):
            calls.append(ranges)
            return [(offset, bundles[1][:n]) for offset, _ in ranges]

    with Manifest(raw, range_source=Source(), read_max_ranges=2, max_retries=1) as m, m.open("file") as s:
        if repair:
            assert s.read_many([(2, 1), (0, 1)]) == [b"C", b"A"]
        else:
            with pytest.raises(ManifestError, match="hash_mismatch") as failed:
                s.read_many([(2, 1), (0, 1)])
            assert failed.value.chunk_id == reference_id(b"C", 4)
            assert failed.value.context["attempt"] == 2
            assert failed.value.context["compressed_offset"] == 2 * n
        assert s.read_at(0, 1) == b"A"
        assert calls == [((0, n), (2 * n, n)), ((2 * n, n),)]
        assert (m.stats.requests, m.stats.retries) == (2, 1)


def test_multi_range_http_reorders_parts_and_rejects_invalid_responses() -> None:
    raw, bundles = build_manifest({"map": [b"A", b"B", b"C"]})
    n = len(bundles[1]) // 3
    requests = []

    def part(offset: int, extra: bytes = b"") -> bytes:
        header = f"--r\r\nContent-Range: bytes {offset}-{offset + n - 1}/{3 * n}\r\n".encode()
        return header + extra + b"\r\n" + bundles[1][offset : offset + n] + b"\r\n"

    a, c, end = part(0), part(2 * n), b"--r--\r\n"
    good = c + a + end
    cases = [
        (200, good, "range_ignored"),
        (206, a + end, "range_mismatch"),
        (206, c + c + end, "range_mismatch"),
        (206, a + part(n) + end, "range_mismatch"),
        (206, part(0, b"Content-Encoding: gzip\r\n") + c + end, "range_mismatch"),
        (206, good, None),
    ]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, body, _ = cases[len(requests)]
            requests.append(self.headers["Range"])
            self.send_response_only(status)
            self.send_header("Content-Type", "multipart/byteranges; boundary=r")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if status == 206:
                self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"
            with Manifest(raw, bundle_urls=[url], read_max_ranges=8, max_retries=0) as m, m.open("map") as s:
                for _, _, code in cases[:-1]:
                    with pytest.raises(ManifestError, match=code):
                        s.read_many([(0, 1), (2, 1)])
                    assert m.stats.cache_bytes == 0
                assert s.read_many([(0, 1), (2, 1)]) == [b"A", b"C"]
                assert m.stats.transferred_bytes == sum(len(body) for status, body, _ in cases if status == 206)
                assert m.stats.useful_bytes == 2 * n
        finally:
            server.shutdown()
            thread.join()
    assert requests == [f"bytes=0-{n - 1},{2 * n}-{3 * n - 1}"] * len(cases)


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
