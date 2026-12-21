"""多镜像分摊和重试，以本地 HTTP 服务核验实际请求头、地址和落盘内容."""

import asyncio
import logging
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from rman_sample import build_manifest

from riotmanifest import DownloadBatchError, DownloadProgress, Manifest


def test_jobs_spread_deterministically_and_preserve_queries(tmp_path: Path) -> None:
    raw, bundles = build_manifest({"odd": [b"A"], "even": [b"B"]}, chunks_per_bundle=1)
    requests: dict[int, str] = {}

    async def serve(request: web.Request) -> web.Response:
        bundle_id = int(request.match_info["id"], 16)
        payload = bundles[bundle_id]
        requests[bundle_id] = request.match_info["mirror"]
        assert request.query["key"] == "test"
        assert request.headers["Range"] == f"bytes=0-{len(payload) - 1}"
        return web.Response(
            status=206,
            body=payload,
            headers={"Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}"},
        )

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/{mirror}/{id}.bundle", serve)
        async with TestServer(app, host="127.0.0.1") as server:
            urls = [str(server.make_url(f"/{mirror}/?key=test")) for mirror in ("a", "b")]
            with Manifest(raw, bundle_urls=urls, max_retries=0) as manifest:
                assert manifest.bundle_urls == tuple(urls)
                assert await manifest.download(["odd", "even"], tmp_path) == (True, True)

    asyncio.run(run())
    assert requests == {1: "b", 2: "a"}
    assert (tmp_path / "odd").read_bytes() == b"A"
    assert (tmp_path / "even").read_bytes() == b"B"


@pytest.mark.parametrize("success", [True, False])
def test_retry_switches_mirror_and_preserves_last_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, success: bool
) -> None:
    raw, bundles = build_manifest({"file": [b"data"]})
    calls: list[str] = []
    progress: list[DownloadProgress] = []
    caplog.set_level(logging.DEBUG, logger="riotmanifest.downloader")

    async def serve(request: web.Request) -> web.Response:
        calls.append(request.match_info["mirror"])
        if len(calls) == 1 or not success:
            return web.Response(status=500)
        payload = bundles[1]
        return web.Response(
            status=206,
            body=payload,
            headers={"Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}"},
        )

    async def run() -> None:
        app = web.Application()
        app.router.add_get("/{mirror}/{id}.bundle", serve)
        async with TestServer(app, host="127.0.0.1") as server:
            urls = [str(server.make_url(f"/{mirror}/?key=mirror-secret")) for mirror in ("a", "b")]
            with Manifest(raw, bundle_urls=urls, max_retries=1) as manifest:
                await manifest.download(["file"], tmp_path, progress_callback=progress.append)

    if success:
        asyncio.run(run())
        assert (tmp_path / "file").read_bytes() == b"data"
        assert progress[-1].phase == "completed"
    else:
        with pytest.raises(DownloadBatchError) as caught:
            asyncio.run(run())
        (failure,) = caught.value.failures
        assert failure.bundle_id == 1
        assert failure.paths == ("file",)
        assert failure.error.code == "http_status"
        assert failure.error.actual == 500
        assert failure.error.context["attempt"] == 2
        assert failure.error.operation_id == progress[-1].operation_id
        assert "mirror-secret" not in repr(failure.error.context)
        assert progress[-1].phase == "failed"
    assert calls == ["b", "a"]
    assert progress[-1].requests == 2
    assert progress[-1].retries == 1
    diagnostics = [r for r in caplog.records if r.name == "riotmanifest.downloader"]
    assert all("mirror-secret" not in repr(vars(record)) for record in diagnostics)
    assert sum(r.levelno == logging.ERROR for r in diagnostics) == int(not success)
    assert sum(r.event == "retry" for r in diagnostics) == 1
