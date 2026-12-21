"""可选传输基准，固定清单与目标并对照实际提交的每个文件.

默认比较 aiohttp 和 urllib3。额外 Rust 原型由环境指定的实验模块提供，
不打进 wheel。原型的 open_manifest(raw) 在计时前解析同一清单，返回
download(names, directory, bundle_urls, concurrency) 接口，结果为
(按 plan.job(i) 形状排列的作业列表, 请求数, 响应字节, 重试数)。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import aiohttp
import pytest
import urllib3

from riotmanifest import Manifest, ManifestError
from riotmanifest.downloader import DownloadProgress, plan_download, transport
from riotmanifest.downloader.staging import run_blocking
from riotmanifest.downloader.transport import BundleJob, Transfer
from riotmanifest.utils.http_client import http_get_bytes

_DEFAULT_MANIFEST = "https://lol.secure.dyn.riotcdn.net/channels/public/releases/BA80B75282F55531.manifest"
_MODES = {
    "both": ("aiohttp", "urllib3"),
    "all": ("aiohttp", "urllib3", "rust"),
    "aiohttp": ("aiohttp",),
    "urllib3": ("urllib3",),
    "rust": ("rust",),
}


@dataclass(slots=True)
class _PoolResponse:
    """仅转换流式读取接口，复用正式入口对状态码、范围及 multipart 的校验."""

    response: urllib3.HTTPResponse

    @property
    def status(self) -> int:
        """返回远端 HTTP 状态."""
        return self.response.status

    @property
    def headers(self) -> urllib3.HTTPHeaderDict:
        """返回未经改写的响应头."""
        return self.response.headers

    @property
    def content_length(self) -> int | None:
        """返回剩余可读字节，分块编码时未知."""
        return self.response.length_remaining

    @property
    def content(self) -> _PoolResponse:
        """供无 Content-Length 时执行有限长度读取."""
        return self

    async def read(self) -> bytes:
        """读取已核对声明长度的响应正文.

        Returns:
            未经 HTTP 自动解码的字节。

        Raises:
            urllib3.exceptions.HTTPError: 连接提前中断或读取超时。
        """
        return await run_blocking(self.response.read)

    async def readexactly(self, count: int) -> bytes:
        """最多取指定字节数，提前到达 EOF 时保留已读正文.

        Args:
            count: 响应预算加一字节。

        Returns:
            指定长度的字节。

        Raises:
            asyncio.IncompleteReadError: 响应不足指定字节。
        """
        payload = await run_blocking(self.response.read, count)
        if len(payload) < count:
            raise asyncio.IncompleteReadError(payload, count)
        return payload


@dataclass(slots=True)
class _PoolSession:
    """用线程池执行阻塞 I/O，其余工作交给相同的下载调度."""

    pool: urllib3.PoolManager

    @asynccontextmanager
    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str],
        timeout: aiohttp.ClientTimeout,
        allow_redirects: bool,
    ) -> AsyncIterator[_PoolResponse]:
        """仅取响应头，未消费完的连接关闭后再交回连接池.

        Args:
            url: 调度器为本次尝试选中的镜像地址。
            headers: Range 和编码限制。
            timeout: 与正式传输相同的超时配置。
            allow_redirects: 是否允许重定向。

        Yields:
            可在作用域内消费的响应。

        Raises:
            ManifestError: 网络错误或超时。
        """
        try:
            response = await run_blocking(
                self.pool.request,
                "GET",
                url,
                headers=headers,
                timeout=urllib3.Timeout(
                    total=timeout.total, connect=timeout.sock_connect, read=timeout.sock_read
                ),
                redirect=allow_redirects,
                retries=False,
                preload_content=False,
                decode_content=False,
            )
            try:
                yield _PoolResponse(response)
            finally:
                if not response.isclosed():
                    response.close()
                response.release_conn()
        except urllib3.exceptions.HTTPError as exc:
            code = "timeout" if isinstance(exc, urllib3.exceptions.TimeoutError) else "transport_error"
            raise ManifestError(code, "fetch", retryable=True, reason=type(exc).__name__) from None


def _use_urllib3(patch: pytest.MonkeyPatch, pool: urllib3.PoolManager) -> None:
    """只替换会话，避免让两个基准各自维护 Range 和重试语义."""
    original = transport.fetch_job
    replacement = cast(aiohttp.ClientSession, _PoolSession(pool))

    async def fetch(
        session: aiohttp.ClientSession,
        urls: Sequence[str],
        job: BundleJob,
        attempt: int,
        transfer: Transfer,
    ) -> list[bytes]:
        """用同一会话执行当前作业，响应由正式传输函数校验."""
        return await original(replacement, urls, job, attempt, transfer)

    patch.setattr(transport, "fetch_job", fetch)


def _check_output(directory: Path, targets: dict[str, int]) -> dict[str, bytes]:
    """在计时区间外检查提交结果，避免总字节数相同却把分片写错位置."""
    digests = {}
    for name, expected in targets.items():
        path = directory / name
        assert path.is_file() and path.stat().st_size == expected, name
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while block := stream.read(1 << 20):
                digest.update(block)
        digests[name] = digest.digest()
    return digests


def _python_download(
    manifest: Manifest,
    names: list[str],
    directory: Path,
    concurrency: int,
    mode: str,
) -> tuple[float, int, int, int]:
    """仅对完整下载计时，返回秒数、实际请求、传输及重试计数."""
    events: deque[DownloadProgress] = deque(maxlen=1)
    with pytest.MonkeyPatch.context() as patch, urllib3.PoolManager(maxsize=concurrency) as pool:
        if mode == "urllib3":
            _use_urllib3(patch, pool)
        started = time.perf_counter()
        results = asyncio.run(
            manifest.download(
                names,
                directory,
                concurrency=concurrency,
                progress_callback=events.append,
                progress_interval_seconds=None,
            ),
        )
        elapsed = time.perf_counter() - started
    assert len(results) == len(names) and all(results)
    last = events[-1]
    return elapsed, last.requests, last.transferred_bytes, last.retries


@pytest.mark.integration
def test_downloader_transport_compare_on_full_zh_cn_wad(tmp_path: Path) -> None:
    """在同一清单、镜像、作业划分和并发下轮换传输实现，按文件核对输出."""
    if os.getenv("RIOT_TRANSPORT_BENCH_RUN", "0") != "1":
        pytest.skip("设置 RIOT_TRANSPORT_BENCH_RUN=1 运行真实传输对照")

    mode = os.getenv("RIOT_TRANSPORT_MODE", "both").strip().lower()
    concurrency = int(os.getenv("RIOT_TRANSPORT_CONCURRENCY", "16"))
    rounds = int(os.getenv("RIOT_TRANSPORT_ROUNDS", "1"))
    assert mode in _MODES and concurrency > 0 and rounds > 0
    modes = _MODES[mode]
    module = os.getenv("RIOT_TRANSPORT_NATIVE_MODULE")
    if "rust" in modes and not module:
        pytest.fail("Rust 对照需要 RIOT_TRANSPORT_NATIVE_MODULE 指定实验模块")
    source = os.getenv("RIOT_TRANSPORT_MANIFEST_URL", _DEFAULT_MANIFEST)
    raw = http_get_bytes(source) if source.startswith(("http://", "https://")) else Path(source).read_bytes()
    url = os.getenv("RIOT_TRANSPORT_BUNDLE_URL")
    pattern = os.getenv("RIOT_TRANSPORT_PATTERN", "wad.client")
    with Manifest(raw, bundle_urls=[url] if url else None, concurrency=concurrency) as manifest:
        targets = {
            file.name: file.size
            for file in manifest.filter_files(flag="zh_CN", pattern=pattern)
            if not file.link and file.size > 0
        }
        assert targets, "未筛选出 zh_CN WAD"
        names = list(targets)
        planned_bytes = sum(targets.values())
        plan = plan_download(manifest, names)
        jobs = [plan.job(i) for i in range(plan.job_count)]
        print(
            f"\n[TRANSPORT] manifest={manifest.manifest_id:016X} targets={len(names)} bytes={planned_bytes} "
            f"concurrency={concurrency} jobs={len(jobs)} bundles={len({job[0] for job in jobs})} "
            f"ranges={sum(len(job[2]) for job in jobs)} unique_chunks={plan.chunk_count}",
        )

        expected = None
        for index in range(rounds):
            shift = index % len(modes)
            speeds = {}
            for backend in modes[shift:] + modes[:shift]:
                directory = tmp_path / f"{index}-{backend}"
                directory.mkdir()
                if backend == "rust":
                    assert module
                    native = importlib.import_module(module).open_manifest(raw)
                    started = time.perf_counter()
                    actual, requests, wire, retries = native.download(
                        names,
                        directory,
                        list(manifest.bundle_urls),
                        concurrency,
                    )
                    elapsed = time.perf_counter() - started
                    assert actual == jobs, "对照实现的请求计划不一致"
                else:
                    elapsed, requests, wire, retries = _python_download(
                        manifest,
                        names,
                        directory,
                        concurrency,
                        backend,
                    )
                digests = _check_output(directory, targets)
                if expected is None:
                    expected = digests
                assert digests == expected
                speeds[backend] = planned_bytes / (1024 * 1024) / elapsed
                assert speeds[backend] > 0 and requests >= len(jobs) and wire >= plan.total_bytes
                print(
                    f"[TRANSPORT] round={index + 1} {backend} elapsed={elapsed:.3f}s "
                    f"throughput={speeds[backend]:.2f}MiB/s requests={requests} bytes={wire} retries={retries}",
                )
            if "aiohttp" in speeds:
                for backend, speed in speeds.items():
                    if backend != "aiohttp":
                        print(f"[TRANSPORT] speed_ratio({backend}/aiohttp)={speed / speeds['aiohttp']:.3f}")
