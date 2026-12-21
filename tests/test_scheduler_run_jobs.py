"""批量并发、镜像重试、进度、诊断与清单失败归属."""

import asyncio
import logging
import socket
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from rman_sample import build_manifest

from riotmanifest import DownloadBatchError, DownloadProgress, Manifest, ManifestError
from riotmanifest.downloader import JobGroup, plan_download, run_job_groups
from riotmanifest.downloader.staging import Staging
from riotmanifest.downloader.transport import BundleJob, Transfer, dynamic_request_timeout


def test_dynamic_request_timeout_caps_total_and_sets_sock_read() -> None:
    timeout = dynamic_request_timeout(
        total_bytes=10_000_000,
        base_timeout_seconds=10,
        min_transfer_speed_bytes=1,
        max_timeout_seconds=30,
        sock_read_timeout_seconds=12,
    )
    assert timeout.total == 30
    assert timeout.sock_read == 12
    tiny = dynamic_request_timeout(
        total_bytes=1,
        base_timeout_seconds=10,
        min_transfer_speed_bytes=1024 * 1024,
        max_timeout_seconds=30,
        sock_read_timeout_seconds=20,
    )
    assert tiny.total == 11
    assert tiny.sock_read == 11


def test_largest_requests_first_and_progress_has_final_byte_counts(tmp_path: Path) -> None:
    files = {"small": [b"a"], "medium": [bytes(range(32))], "large": [bytes(range(64))]}
    raw, bundles = build_manifest(files, chunks_per_bundle=1)
    calls = []
    events: list[DownloadProgress] = []
    # 由首次 tick 解除等待，保证本地执行再快也实际走到周期进度分支。
    tick = threading.Event()

    def fetch(bundle: int, *_: int) -> bytes:
        calls.append(bundle)
        assert tick.wait(5)
        return bundles[bundle]

    def progress(event: DownloadProgress) -> None:
        events.append(event)
        if event.phase == "tick":
            tick.set()

    with Manifest(raw, range_source=fetch, concurrency=1) as manifest:
        results = asyncio.run(
            manifest.download(files, tmp_path, progress_callback=progress, progress_interval_seconds=0.01)
        )
    assert results == (True, True, True)
    assert calls == [3, 2, 1]
    assert events[0].phase == "start"
    assert any(event.phase == "tick" for event in events)
    assert sum(event.phase == "bundle_completed" for event in events) == 3
    final = events[-1]
    assert final.phase == "completed"
    assert final.total_jobs == final.finished_jobs == final.succeeded_jobs == 3
    assert final.failed_jobs == 0
    assert (
        final.total_bytes
        == final.finished_bytes
        == final.transferred_bytes
        == sum(map(len, bundles.values()))
    )
    assert final.expanded_bytes == 97
    assert final.progress == 1
    assert final.average_speed_bytes_per_sec > 0


def test_retry_counts_and_success_debug_transfer_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    raw, bundles = build_manifest({"file": [b"test"]})
    calls = []
    events = []

    async def no_wait(_delay: float) -> None:
        return None

    def fetch(*_: int) -> bytes:
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("do-not-log")
        return bundles[1]

    monkeypatch.setattr("riotmanifest.downloader.scheduler.asyncio.sleep", no_wait)
    caplog.set_level(logging.DEBUG, logger="riotmanifest.downloader")
    with Manifest(raw, range_source=fetch, max_retries=2) as manifest:
        asyncio.run(manifest.download(["file"], tmp_path, progress_callback=events.append))
    assert len(calls) == 3
    assert events[-1].retries == 2
    done = [event for event in caplog.records if getattr(event, "event", "") == "bundle_completed"]
    assert len(done) == 1
    record = done[0]
    assert record.operation_id == events[-1].operation_id
    assert record.bundle_id == 1
    assert record.bytes == len(bundles[1])
    assert record.retries == 2
    assert record.elapsed_seconds > 0
    assert record.speed_bytes_per_sec == pytest.approx(record.bytes / record.elapsed_seconds)
    assert "do-not-log" not in caplog.text


def test_run_job_groups_merges_progress_and_isolates_equal_bundle_ids(tmp_path: Path) -> None:
    groups: list[JobGroup] = []
    events: list[DownloadProgress] = []
    with ExitStack() as stack:
        for number in (10, 20):
            raw, data = build_manifest({"file": [b"data"]}, manifest_id=number)
            payload = data[1]

            def source(*_: int, body: bytes = payload if number == 10 else b"") -> bytes:
                return body

            manifest = stack.enter_context(Manifest(raw, range_source=source, max_retries=0))
            staging = stack.enter_context(Staging(tmp_path / str(number)))
            plan = plan_download(manifest, ["file"])
            plan.prepare({0: staging.stage("file", 4)})
            groups.append(JobGroup(manifest, plan))
        failures = asyncio.run(run_job_groups(groups, progress_callback=events.append))
    assert failures[0] == []
    (failure,) = failures[1]
    assert failure.manifest_id == 20
    assert failure.bundle_id == 1
    assert failure.paths == ("file",)
    assert failure.error.code == "short_read"
    assert groups[0].expanded_bytes == 4
    assert groups[1].expanded_bytes == 0
    assert events[0].total_jobs == 2
    assert events[0].total_bytes == len(payload) * 2
    assert any(event.phase == "bundle_failed" and event.manifest_id == 20 for event in events)
    assert events[-1].phase == "failed"
    assert events[-1].failed_jobs == events[-1].succeeded_jobs == 1
    assert events[-1].finished_bytes == len(payload)


def test_run_job_groups_empty_returns_empty() -> None:
    assert asyncio.run(run_job_groups([])) == []


class _Resolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list:
        raise AssertionError("不应触发实际域名解析")

    async def close(self) -> None:
        return None


@pytest.mark.parametrize("custom", [False, True])
def test_dns_cache_disabled_only_for_custom_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: bool
) -> None:
    raw, bundles = build_manifest({"file": [b"data"]})
    captures = {}
    resolver = _Resolver() if custom else None

    class _Connector(aiohttp.TCPConnector):
        def __init__(self, **kwargs: Any) -> None:
            captures.update(kwargs)
            super().__init__(**kwargs)

    async def fetch(
        session: aiohttp.ClientSession,
        urls: tuple[str, ...],
        job: BundleJob,
        attempt: int,
        transfer: Transfer,
    ) -> list[bytes]:
        return [bundles[job.bundle_id]]

    monkeypatch.setattr("riotmanifest.downloader.scheduler.aiohttp.TCPConnector", _Connector)
    monkeypatch.setattr("riotmanifest.downloader.transport.fetch_job", fetch)
    with Manifest(raw, resolver=resolver) as manifest:
        asyncio.run(manifest.download(["file"], tmp_path))
    assert captures["resolver"] is resolver
    assert captures["use_dns_cache"] is (not custom)


def test_raising_listeners_do_not_change_failure_detail(tmp_path: Path) -> None:
    raw, _ = build_manifest({"file": [b"data"]})
    phases = []

    async def broken(event: DownloadProgress) -> None:
        phases.append(event.phase)
        raise RuntimeError("callback")

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("handler")

    handler = _Handler()
    logger = logging.getLogger("riotmanifest.downloader")
    logger.addHandler(handler)
    try:
        with (
            Manifest(raw, range_source=lambda *_: b"", max_retries=0) as manifest,
            pytest.raises(DownloadBatchError) as caught,
        ):
            asyncio.run(manifest.download(["file"], tmp_path, progress_callback=broken))
    finally:
        logger.removeHandler(handler)
    assert phases == ["start", "bundle_failed", "failed"]
    (failure,) = caught.value.failures
    assert isinstance(failure.error, ManifestError)
    assert failure.error.code == "short_read"
    assert failure.error.actual == 0
    assert failure.error.expected > 0


def test_slow_debug_listener_reports_dropped_events_without_losing_progress(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("riotmanifest.downloader.progress._MAX_DETAIL_EVENTS", 2)
    files = {str(i): [bytes([i])] for i in range(8)}
    raw, bundles = build_manifest(files, chunks_per_bundle=1)
    events: list[DownloadProgress] = []
    release = threading.Event()

    # 在滤器中等候，避免阻塞 logging.Handler 的锁。最后一份完成快照解除等待。
    class _Slow(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if record.levelno == logging.DEBUG:
                release.wait(5)
            return True

    def progress(event: DownloadProgress) -> None:
        events.append(event)
        if event.finished_jobs == len(files):
            release.set()

    logger = logging.getLogger("riotmanifest.downloader")
    slow = _Slow()
    caplog.set_level(logging.DEBUG, logger="riotmanifest.downloader")
    logger.addFilter(slow)
    try:
        with Manifest(raw, range_source=lambda bundle, *_: bundles[bundle], concurrency=1) as manifest:
            assert all(asyncio.run(manifest.download(files, tmp_path, progress_callback=progress)))
    finally:
        release.set()
        logger.removeFilter(slow)
    assert events[-1].phase == "completed"
    assert events[-1].succeeded_jobs == len(files)
    assert events[-1].dropped_events > 0
    assert any(getattr(record, "event", "") == "diagnostics_dropped" for record in caplog.records)
