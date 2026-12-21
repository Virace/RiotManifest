"""区间计划、整包策略、HTTP 范围与历史 multipart 降级行为."""

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from rman_sample import build_manifest

from riotmanifest import Manifest, ManifestError
from riotmanifest.downloader import plan_download
from riotmanifest.downloader.progress import Diagnostics
from riotmanifest.downloader.staging import Staging
from riotmanifest.downloader.transport import BundleJob, Transfer, fetch_job, parse_multipart


def _plan(
    count: int,
    chosen: Sequence[int],
    threshold: float | None,
) -> tuple[list[tuple[int, bool, list[tuple[int, int]], int]], int]:
    """以单字节等长块构造指定覆盖率，从受控输入取得物理 Bundle 长度."""
    raw, bundles = build_manifest({str(i): [bytes([i])] for i in range(count)})
    with Manifest(raw, full_bundle_threshold=threshold, gap_tolerance=0) as manifest:
        plan = plan_download(manifest, (str(i) for i in chosen))
        return [plan.job(i) for i in range(plan.job_count)], len(bundles[1])


def test_ctor_defaults_and_overrides() -> None:
    raw, _ = build_manifest({"a": [b"a"]})
    with Manifest(raw) as manifest:
        assert manifest.gap_tolerance == 32 * 1024
        assert manifest.max_ranges_per_request == 30
        assert manifest.full_bundle_threshold is None
        assert manifest.concurrency == 16
    with Manifest(
        raw, concurrency=8, gap_tolerance=1 << 20, max_ranges_per_request=10, full_bundle_threshold=0.7
    ) as overridden:
        assert overridden.gap_tolerance == 1 << 20
        assert overridden.max_ranges_per_request == 10
        assert overridden.full_bundle_threshold == 0.7
        assert overridden.concurrency == 8


@pytest.mark.parametrize(
    ("threshold", "full"),
    [(0.7, True), (None, False)],
)
def test_full_coverage_preserves_explicit_policy(threshold: float | None, full: bool) -> None:
    jobs, size = _plan(10, range(10), threshold)
    assert jobs == [(1, full, [(0, size)], size)]


def test_sparse_coverage_keeps_exact_ranges() -> None:
    jobs, size = _plan(10, [0, 5], 0.7)
    unit = size // 10
    assert jobs == [(1, False, [(0, unit), (5 * unit, 6 * unit)], 2 * unit)]


def test_full_bundle_overrides_range_limit_only_above_threshold() -> None:
    # 100 个等长块隔一取一。整包决策在单请求 30 段拆分前完成。
    jobs, size = _plan(100, range(0, 100, 2), 0.4)
    assert jobs == [(1, True, [(0, size)], size)]
    jobs, size = _plan(100, range(0, 100, 2), 0.6)
    assert len(jobs) == 2
    assert all(not full for _, full, _, _ in jobs)
    assert sorted(len(ranges) for _, _, ranges, _ in jobs) == [20, 30]
    assert sum(total for _, _, _, total in jobs) == size // 2


class _Response:
    def __init__(self, status: int, body: bytes, content_range: str = "") -> None:
        self.status = status
        self.body = body
        self.headers = {"Content-Range": content_range} if content_range else {}
        self.content_length = len(body)
        self.reads = 0

    async def read(self) -> bytes:
        self.reads += 1
        return self.body

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    def __init__(self, *responses: _Response) -> None:
        self.responses = iter(responses)
        self.headers: list[dict[str, str]] = []

    def get(self, url: str, *, headers: dict[str, str], **kwargs: Any) -> _Response:
        assert url.endswith("/0000000000000001.bundle")
        self.headers.append(headers)
        return next(self.responses)


async def _fetch(session: _Session, ranges: list[tuple[int, int]], *, full: bool = False) -> list[bytes]:
    """通过实际传输入口消耗可观测的响应，允许检查拒收时是否读取过正文."""
    job = BundleJob(0, 1, full, ranges, sum(end - start for start, end in ranges))
    events = Diagnostics("test")
    try:
        return await fetch_job(session, ["https://mirror.invalid/"], job, 0, Transfer(events, 1, 0, job, 30))
    finally:
        await events.close()


def test_fetch_full_bundle_sends_no_range_header_and_keeps_footer(tmp_path: Path) -> None:
    # 选中包中间的文件，核对整包请求、额外尾部和原生切片写入三个环节。
    raw, bundles = build_manifest({"skip": [b"abc"], "wanted": [b"123"], "other": [b"xyz"]})
    payload = bundles[1] + b"footer"
    session = _Session(_Response(200, payload))
    with Manifest(raw, full_bundle_threshold=0.3) as manifest, Staging(tmp_path) as staging:
        file = manifest.files["wanted"]
        plan = plan_download(manifest, [file])
        bundle, full, ranges, planned = plan.job(0)
        assert bundle == 1 and full and planned == len(bundles[1])
        parts = asyncio.run(_fetch(session, ranges, full=full))
        assert parts == [payload]
        plan.prepare({file.index: staging.stage(file.name, file.size)})
        assert plan.process(0, parts) == 3
        staging.commit(file.name)
    assert "Range" not in session.headers[0]
    assert (tmp_path / "wanted").read_bytes() == b"123"
    assert set(tmp_path.iterdir()) == {tmp_path / "wanted"}


def test_fetch_full_bundle_truncated_body_raises() -> None:
    with pytest.raises(ManifestError, match="short_read"):
        asyncio.run(_fetch(_Session(_Response(200, b"ab")), [(0, 3)], full=True))


def test_ignored_range_rejected_before_body() -> None:
    response = _Response(200, b"ABC")
    session = _Session(response)
    with pytest.raises(ManifestError, match="range_ignored"):
        asyncio.run(_fetch(session, [(0, 3)]))
    assert session.headers[0]["Range"] == "bytes=0-2"
    assert response.reads == 0


def test_single_range_start_and_length_must_match() -> None:
    session = _Session(_Response(206, b"ABC", "bytes 3-5/10"))
    assert asyncio.run(_fetch(session, [(3, 6)])) == [b"ABC"]
    assert session.headers[0]["Range"] == "bytes=3-5"
    with pytest.raises(ManifestError, match="range_mismatch"):
        asyncio.run(_fetch(_Session(_Response(206, b"ABC", "bytes 1-3/4")), [(0, 3)]))
    with pytest.raises(ManifestError, match="short_read"):
        asyncio.run(_fetch(_Session(_Response(206, b"AB", "bytes 0-2/4")), [(0, 3)]))


def test_multi_range_plain_206_falls_back_to_separate_requests() -> None:
    session = _Session(
        _Response(206, b"X", "bytes 99-99/100"),
        _Response(206, b"A", "bytes 0-0/2"),
        _Response(206, b"B", "bytes 1-1/2"),
    )
    assert asyncio.run(_fetch(session, [(0, 1), (1, 2)])) == [b"A", b"B"]
    assert [headers["Range"] for headers in session.headers] == ["bytes=0-0,1-1", "bytes=0-0", "bytes=1-1"]


def test_multipart_maps_by_content_range_and_rejects_missing_or_duplicate_parts() -> None:
    meta = 'multipart/byteranges; boundary="range"'
    tail = b"--range--\r\n"
    abc = b"--range\r\nContent-Range: bytes 0-2/6\r\n\r\nABC\r\n"
    other = b"--range\r\nContent-Range: bytes 3-5/6\r\n\r\nDEF\r\n"
    ranges = [(0, 3), (3, 6)]
    assert parse_multipart(other + abc + tail, meta, ranges) == [b"ABC", b"DEF"]
    for payload in (abc + tail, abc + abc + tail, abc + other + abc + tail):
        with pytest.raises(ManifestError, match="range_mismatch"):
            parse_multipart(payload, meta, ranges)
