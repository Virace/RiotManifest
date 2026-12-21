#!/usr/bin/env python3
"""Downloader 多轮基准测试脚本.

用于在同一批目标文件上重复执行下载，输出每轮吞吐与中位数汇总，
便于和其他实现（例如 Go 版本）做稳定对比。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter
from typing import TYPE_CHECKING

from riotmanifest import File, Manifest
from riotmanifest.downloader import DownloadProgress, plan_download

if TYPE_CHECKING:
    from riotmanifest._native import BatchPlan

DEFAULT_FLAG = "ja_JP"
DEFAULT_PATTERN = "wad.client"
DEFAULT_CONCURRENCY = 16
DEFAULT_ROUNDS = 3
DEFAULT_PROGRESS_INTERVAL_SECONDS = 0.5
DEFAULT_OUTPUT_ROOT = Path("out") / "downloader_bench_runs"
DEFAULT_OUTPUT_JSON = Path("out") / "downloader_bench_summary.json"
MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
MILESTONE_RATIOS = (0.1, 0.25, 0.5, 0.75, 0.9, 1.0)


@dataclass(frozen=True)
class MilestoneResult:
    """里程碑进度点的速度快照."""

    percent: int
    elapsed_seconds: float
    average_speed_mb_per_sec: float
    segment_speed_mb_per_sec: float
    finished_jobs: int
    total_jobs: int


@dataclass(frozen=True)
class RoundBenchResult:
    """单轮下载基准结果."""

    round_index: int
    output_dir: str
    elapsed_seconds: float
    downloaded_bytes: int
    downloaded_gib: float
    throughput_mb_per_sec: float
    transferred_bytes: int
    requests: int
    retries: int
    dropped_events: int
    p50_job_ms: float
    p95_job_ms: float
    p99_job_ms: float
    peak_segment_speed_mb_per_sec: float
    milestones: tuple[MilestoneResult, ...]


@dataclass(frozen=True)
class JobStats:
    """作业规划统计，衡量请求粒度与合并/整包带来的额外下载.

    字节口径均为 bundle 压缩域：`needed_bytes` 是目标文件全部 chunk 按
    chunk_id 去重后的压缩大小之和，`waste_bytes` 是请求覆盖字节超出
    实际所需的部分（gap 合并或整包 GET 引入）。
    """

    job_count: int
    plan_seconds: float
    bundle_count: int
    range_count: int
    unique_chunk_count: int
    target_count: int
    full_bundle_jobs: int
    total_request_bytes: int
    needed_bytes: int
    waste_bytes: int
    p50_job_bytes: int
    p90_job_bytes: int
    max_job_bytes: int


def _build_argument_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器."""
    parser = argparse.ArgumentParser(
        description="执行 downloader 多轮基准测试并输出中位数统计。",
    )
    parser.add_argument(
        "manifest",
        help="manifest 本地路径或 URL。",
    )
    parser.add_argument(
        "--flag",
        default=DEFAULT_FLAG,
        help="文件 flag 过滤（默认 ja_JP）。",
    )
    parser.add_argument(
        "--pattern",
        default=DEFAULT_PATTERN,
        help="文件名正则过滤（默认 wad.client）。",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help="下载并发 worker 数（默认 16）。",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_ROUNDS,
        help="基准轮数（默认 3）。",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=0,
        help="最多下载文件数（0 表示不限制）。",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help="每轮下载输出目录根路径。",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=DEFAULT_OUTPUT_JSON,
        help="基准汇总 JSON 输出路径。",
    )
    parser.add_argument(
        "--progress-interval-seconds",
        type=float,
        default=DEFAULT_PROGRESS_INTERVAL_SECONDS,
        help="进度 tick 上报间隔秒数（<=0 表示禁用周期上报）。",
    )
    parser.add_argument(
        "--keep-output",
        action="store_true",
        help="是否保留每轮下载输出目录。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅输出计划，不执行下载。",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="仅输出作业规划统计，不执行下载。",
    )
    parser.add_argument(
        "--gap-tolerance",
        type=int,
        default=None,
        help="Range 合并 gap 容忍字节数；缺省用库默认值。",
    )
    parser.add_argument(
        "--full-bundle-threshold",
        default=None,
        help="整包下载阈值（0-1 小数）；传 none 禁用整包路径；缺省用库默认值。",
    )
    parser.add_argument(
        "--bundle-urls",
        default=None,
        help="逗号分隔的等价镜像 bundle URL 列表；缺省仅用清单默认地址。",
    )
    return parser


def _parse_full_bundle_threshold(value: str | None) -> float | None | object:
    """解析 --full-bundle-threshold：None 表示未指定（用库默认），"none" 表示禁用."""
    if value is None:
        return _UNSET
    if value.strip().lower() == "none":
        return None
    return float(value)


_UNSET = object()


def _validate_args(args: argparse.Namespace) -> None:
    """校验参数合法性."""
    if args.concurrency <= 0:
        raise ValueError("--concurrency 必须大于 0。")
    if args.rounds <= 0:
        raise ValueError("--rounds 必须大于 0。")
    if args.max_files < 0:
        raise ValueError("--max-files 不能小于 0。")


def _select_target_files(
    manifest: Manifest,
    *,
    flag: str | None,
    pattern: str | None,
    max_files: int,
) -> tuple[File, ...]:
    """按条件筛选并返回稳定顺序的目标文件列表."""
    selected = [
        file for file in manifest.filter_files(flag=flag, pattern=pattern) if not file.link and file.size > 0
    ]
    selected.sort(key=lambda item: item.name.lower())
    if max_files > 0:
        selected = selected[:max_files]
    if not selected:
        raise ValueError(f"未筛到可下载文件：flag={flag!r}, pattern={pattern!r}, max_files={max_files}")
    return tuple(selected)


def _percentile(sorted_values: list[int], ratio: float) -> int:
    """按最近秩法取分位值，输入必须已升序排序；空列表返回 0."""
    if not sorted_values:
        return 0
    index = min(len(sorted_values) - 1, max(0, math.ceil(ratio * len(sorted_values)) - 1))
    return sorted_values[index]


def _compute_job_stats(plan: BatchPlan, elapsed: float) -> JobStats:
    """统计作业规划的请求粒度指标，作为请求合并/整包策略的对照数据."""
    jobs = [plan.job(index) for index in range(plan.job_count)]
    job_bytes = sorted(size for _, _, _, size in jobs)
    return JobStats(
        job_count=plan.job_count,
        plan_seconds=elapsed,
        bundle_count=len({bundle for bundle, _, _, _ in jobs}),
        range_count=sum(len(ranges) for _, _, ranges, _ in jobs),
        unique_chunk_count=plan.chunk_count,
        target_count=plan.target_count,
        full_bundle_jobs=sum(full for _, full, _, _ in jobs),
        total_request_bytes=plan.total_bytes,
        needed_bytes=plan.useful_bytes,
        waste_bytes=plan.total_bytes - plan.useful_bytes,
        p50_job_bytes=_percentile(job_bytes, 0.5),
        p90_job_bytes=_percentile(job_bytes, 0.9),
        max_job_bytes=job_bytes[-1] if job_bytes else 0,
    )


def _print_job_stats(stats: JobStats) -> None:
    """输出作业规划统计摘要."""
    print(
        "[BENCH] job_stats: "
        f"plan={stats.plan_seconds * 1000:.2f}ms, jobs={stats.job_count}, "
        f"targets={stats.target_count}, full_bundle_jobs={stats.full_bundle_jobs}, "
        f"request={stats.total_request_bytes / MIB:.6g}MiB, "
        f"needed={stats.needed_bytes / MIB:.6g}MiB, "
        f"waste={stats.waste_bytes / MIB:.6g}MiB"
    )
    print(
        "[BENCH] job_stats: "
        f"p50_job={stats.p50_job_bytes / MIB:.6g}MiB, "
        f"p90_job={stats.p90_job_bytes / MIB:.6g}MiB, "
        f"max_job={stats.max_job_bytes / MIB:.6g}MiB"
    )


def _verify_and_sum_downloaded_bytes(
    output_dir: Path,
    files: tuple[File, ...],
) -> int:
    """校验每个输出文件大小并汇总下载字节."""
    downloaded_bytes = 0
    for file in files:
        output = output_dir / file.name
        if not output.is_file():
            raise RuntimeError(f"下载输出缺失: {file.name}")
        file_size = output.stat().st_size
        if file_size != file.size:
            raise RuntimeError(f"下载文件大小不匹配: {file.name}, actual={file_size}, expected={file.size}")
        downloaded_bytes += file_size
    return downloaded_bytes


def _build_milestones(samples: list[DownloadProgress]) -> tuple[MilestoneResult, ...]:
    """把进度采样转换为固定里程碑结果."""
    if not samples:
        return tuple()

    compact_samples: list[DownloadProgress] = []
    for sample in samples:
        if not compact_samples:
            compact_samples.append(sample)
            continue
        if sample.finished_bytes == compact_samples[-1].finished_bytes:
            compact_samples[-1] = sample
            continue
        compact_samples.append(sample)

    total_bytes = compact_samples[-1].total_bytes
    if total_bytes <= 0:
        return tuple()

    output: list[MilestoneResult] = []
    previous_elapsed = 0.0
    previous_finished_bytes = 0
    for ratio in MILESTONE_RATIOS:
        target_bytes = int(total_bytes * ratio)
        hit = next((sample for sample in compact_samples if sample.finished_bytes >= target_bytes), None)
        if hit is None:
            continue
        delta_elapsed = max(hit.elapsed_seconds - previous_elapsed, 1e-9)
        delta_bytes = max(hit.finished_bytes - previous_finished_bytes, 0)
        output.append(
            MilestoneResult(
                percent=int(ratio * 100),
                elapsed_seconds=hit.elapsed_seconds,
                average_speed_mb_per_sec=hit.average_speed_bytes_per_sec / MIB,
                segment_speed_mb_per_sec=delta_bytes / MIB / delta_elapsed,
                finished_jobs=hit.finished_jobs,
                total_jobs=hit.total_jobs,
            )
        )
        previous_elapsed = hit.elapsed_seconds
        previous_finished_bytes = hit.finished_bytes

    return tuple(output)


def _run_single_round(
    *,
    manifest: Manifest,
    files: tuple[File, ...],
    round_index: int,
    output_dir: Path,
    concurrency: int,
    progress_interval_seconds: float | None,
) -> RoundBenchResult:
    """执行单轮下载并返回基准结果."""
    samples: list[DownloadProgress] = []

    def on_progress(progress: DownloadProgress) -> None:
        """保存进度里程碑与终态的网络读量，忽略阶段外事件."""
        if progress.phase in {"start", "tick", "bundle_completed", "completed"}:
            samples.append(progress)

    start = perf_counter()
    results = asyncio.run(
        manifest.download(
            files,
            output_dir,
            concurrency=concurrency,
            raise_on_error=True,
            progress_callback=on_progress,
            progress_interval_seconds=progress_interval_seconds,
        )
    )
    elapsed_seconds = perf_counter() - start
    if not all(results):
        raise RuntimeError(f"第 {round_index} 轮存在下载失败项。")

    downloaded_bytes = _verify_and_sum_downloaded_bytes(output_dir, files)
    throughput = downloaded_bytes / MIB / max(elapsed_seconds, 1e-9)
    milestones = _build_milestones(samples)
    peak_segment_speed = max((item.segment_speed_mb_per_sec for item in milestones), default=0.0)

    terminal = samples[-1]
    job_us = sorted(round(sample.job_seconds * 1e6) for sample in samples if sample.job_seconds is not None)
    return RoundBenchResult(
        round_index=round_index,
        output_dir=output_dir.name,
        elapsed_seconds=elapsed_seconds,
        downloaded_bytes=downloaded_bytes,
        downloaded_gib=downloaded_bytes / GIB,
        throughput_mb_per_sec=throughput,
        transferred_bytes=terminal.transferred_bytes,
        requests=terminal.requests,
        retries=terminal.retries,
        dropped_events=terminal.dropped_events,
        p50_job_ms=_percentile(job_us, 0.50) / 1000,
        p95_job_ms=_percentile(job_us, 0.95) / 1000,
        p99_job_ms=_percentile(job_us, 0.99) / 1000,
        peak_segment_speed_mb_per_sec=peak_segment_speed,
        milestones=milestones,
    )


def _build_summary_payload(
    *,
    args: argparse.Namespace,
    target_files: tuple[File, ...],
    planned_bytes: int,
    job_count: int,
    bundle_count: int,
    range_count: int,
    unique_chunk_count: int,
    job_stats: JobStats,
    rounds: tuple[RoundBenchResult, ...],
) -> dict[str, object]:
    """构建可序列化的汇总 JSON 对象."""
    throughput_values = [result.throughput_mb_per_sec for result in rounds]
    elapsed_values = [result.elapsed_seconds for result in rounds]
    peak_values = [result.peak_segment_speed_mb_per_sec for result in rounds]

    aggregate = {
        "median_throughput_mb_per_sec": median(throughput_values),
        "best_throughput_mb_per_sec": max(throughput_values),
        "worst_throughput_mb_per_sec": min(throughput_values),
        "peak_segment_speed_mb_per_sec": max(peak_values),
        "median_elapsed_seconds": median(elapsed_values),
    }

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "manifest": f"{target_files[0].manifest.manifest_id:016X}",
            "flag": args.flag,
            "pattern": args.pattern,
            "concurrency": args.concurrency,
            "rounds": args.rounds,
            "max_files": args.max_files,
            "keep_output": bool(args.keep_output),
            "progress_interval_seconds": (
                args.progress_interval_seconds if args.progress_interval_seconds > 0 else None
            ),
        },
        "plan": {
            "target_file_count": len(target_files),
            "planned_bytes": planned_bytes,
            "planned_gib": planned_bytes / GIB,
            "job_count": job_count,
            "bundle_count": bundle_count,
            "range_count": range_count,
            "unique_chunk_count": unique_chunk_count,
        },
        "job_stats": asdict(job_stats),
        "aggregate": aggregate,
        "rounds": [asdict(item) for item in rounds],
    }


def _print_plan(
    *,
    manifest: str,
    flag: str,
    pattern: str,
    concurrency: int,
    rounds: int,
    target_file_count: int,
    planned_bytes: int,
    job_count: int,
    bundle_count: int,
    range_count: int,
    unique_chunk_count: int,
) -> None:
    """输出测试计划摘要."""
    print("[BENCH] 下载计划")
    print(f"[BENCH] manifest={manifest}")
    print(f"[BENCH] filter: flag={flag}, pattern={pattern}")
    print(f"[BENCH] rounds={rounds}, concurrency={concurrency}")
    print(
        "[BENCH] "
        f"files={target_file_count}, planned={planned_bytes / GIB:.6g}GiB, "
        f"jobs={job_count}, bundles={bundle_count}, ranges={range_count}, "
        f"unique_chunks={unique_chunk_count}"
    )


def _print_round_result(result: RoundBenchResult) -> None:
    """输出单轮结果摘要."""
    print(
        "[BENCH] "
        f"round={result.round_index} elapsed={result.elapsed_seconds:.3f}s "
        f"throughput={result.throughput_mb_per_sec:.5g}MiB/s "
        f"peak_seg={result.peak_segment_speed_mb_per_sec:.5g}MiB/s "
        f"transferred={result.transferred_bytes / MIB:.6g}MiB "
        f"requests={result.requests} retries={result.retries} dropped={result.dropped_events} "
        f"downloaded={result.downloaded_gib:.6g}GiB "
        f"job_p50/p95/p99={result.p50_job_ms:.2f}/{result.p95_job_ms:.2f}/{result.p99_job_ms:.2f}ms"
    )
    for milestone in result.milestones:
        print(
            "[BENCH] "
            f"round={result.round_index} m{milestone.percent:>3}% "
            f"t={milestone.elapsed_seconds:.3f}s "
            f"avg={milestone.average_speed_mb_per_sec:.5g}MiB/s "
            f"seg={milestone.segment_speed_mb_per_sec:.5g}MiB/s "
            f"jobs={milestone.finished_jobs}/{milestone.total_jobs}"
        )


def _write_json(path: Path, payload: dict[str, object]) -> None:
    """写入 JSON 文件."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main() -> None:
    """脚本入口."""
    parser = _build_argument_parser()
    args = parser.parse_args()
    _validate_args(args)
    manifest_kwargs: dict[str, object] = {}
    if args.gap_tolerance is not None:
        manifest_kwargs["gap_tolerance"] = args.gap_tolerance
    threshold = _parse_full_bundle_threshold(args.full_bundle_threshold)
    if threshold is not _UNSET:
        manifest_kwargs["full_bundle_threshold"] = threshold
    if args.bundle_urls:
        manifest_kwargs["bundle_urls"] = [
            item.strip() for item in args.bundle_urls.split(",") if item.strip()
        ]
    with Manifest(args.manifest, concurrency=args.concurrency, **manifest_kwargs) as manifest:
        _benchmark(manifest, args)


def _benchmark(manifest: Manifest, args: argparse.Namespace) -> None:
    """只读规划阶段不创建目录，实测时每一轮使用新的独占目录."""
    target_files = _select_target_files(
        manifest,
        flag=args.flag or None,
        pattern=args.pattern or None,
        max_files=args.max_files,
    )
    planned_bytes = sum(file.size for file in target_files)
    started = perf_counter()
    plan = plan_download(manifest, target_files)
    job_stats = _compute_job_stats(plan, perf_counter() - started)
    # 实际下载会建立自己的可写计划，避免在测量时同时持有两份目标表。
    del plan
    _print_plan(
        manifest=f"{manifest.manifest_id:016X}",
        flag=args.flag,
        pattern=args.pattern,
        concurrency=args.concurrency,
        rounds=args.rounds,
        target_file_count=len(target_files),
        planned_bytes=planned_bytes,
        job_count=job_stats.job_count,
        bundle_count=job_stats.bundle_count,
        range_count=job_stats.range_count,
        unique_chunk_count=job_stats.unique_chunk_count,
    )
    _print_job_stats(job_stats)

    if args.plan_only:
        print("[BENCH] plan-only 模式，仅输出作业规划统计。")
        return

    if args.dry_run:
        print("[BENCH] dry-run 模式，不执行下载。")
        return

    rounds: list[RoundBenchResult] = []
    progress_interval = args.progress_interval_seconds if args.progress_interval_seconds > 0 else None
    args.output_root.mkdir(parents=True, exist_ok=True)
    for round_index in range(1, args.rounds + 1):
        prefix = f"round_{round_index:02d}_"
        directory = (
            nullcontext(mkdtemp(dir=args.output_root, prefix=prefix))
            if args.keep_output
            else TemporaryDirectory(dir=args.output_root, prefix=prefix)
        )
        with directory as output:
            round_result = _run_single_round(
                manifest=manifest,
                files=target_files,
                round_index=round_index,
                output_dir=Path(output),
                concurrency=args.concurrency,
                progress_interval_seconds=progress_interval,
            )
            rounds.append(round_result)
            _print_round_result(round_result)

    summary = _build_summary_payload(
        args=args,
        target_files=target_files,
        planned_bytes=planned_bytes,
        job_count=job_stats.job_count,
        bundle_count=job_stats.bundle_count,
        range_count=job_stats.range_count,
        unique_chunk_count=job_stats.unique_chunk_count,
        job_stats=job_stats,
        rounds=tuple(rounds),
    )
    _write_json(args.output_json, summary)

    aggregate = summary["aggregate"]
    print(
        "[BENCH] "
        f"median={aggregate['median_throughput_mb_per_sec']:.5g}MiB/s "
        f"best={aggregate['best_throughput_mb_per_sec']:.5g}MiB/s "
        f"worst={aggregate['worst_throughput_mb_per_sec']:.5g}MiB/s "
        f"peak_seg={aggregate['peak_segment_speed_mb_per_sec']:.5g}MiB/s"
    )
    print(f"[BENCH] summary={args.output_json}")


if __name__ == "__main__":
    main()
