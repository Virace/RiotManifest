"""GitHub 等不到 Apple Silicon 时，取回同一发布提交的 Codemagic M2 产物."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

WORKFLOW = "macos-arm-release"
ARCHIVE = Path(WORKFLOW + ".zip")
METADATA = Path(WORKFLOW + ".json")
MAX_BYTES = 128 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    """带个人令牌的 API 请求只发往指定服务."""

    def redirect_request(self, *args, **kwargs):
        """阻止将请求令牌转发到其他地址."""
        return None


def api(path: str, body: dict | None = None) -> dict:
    """查询或创建当前应用的构建."""
    request = Request(
        f"https://codemagic.io/api/v3/{path}",
        headers={
            "x-auth-token": os.environ["CODEMAGIC_API_TOKEN"],
            "Content-Type": "application/json",
        },
        data=json.dumps(body).encode() if body is not None else None,
    )
    # 只重试读取，避免网络中断时重复创建或取消构建。
    attempt = 0
    while True:
        try:
            with build_opener(NoRedirect).open(request, timeout=30) as response:
                if response.status == 204:
                    return {}
                return json.load(response)["data"]
        except OSError as exc:
            if body is not None or attempt == 2:
                raise
            if isinstance(exc, HTTPError) and exc.code not in {429, 500, 502, 503, 504}:
                raise
            attempt += 1
            time.sleep(5 * attempt)


def start(app: str) -> str | None:
    """按本次发布工作流的分支或标签派发一次 M2 构建."""
    env = os.environ
    payload = {
        "workflow_id": WORKFLOW,
        env["GITHUB_REF_TYPE"]: env["GITHUB_REF_NAME"],
        "instance_type": "mac_mini_m2",
        "environment": {
            "variables": {
                "RELEASE_VERSION": env["RELEASE_VERSION"],
                "RELEASE_SHA": env["RELEASE_SHA"],
                "WORKFLOW_SHA": env["GITHUB_SHA"],
            }
        },
    }
    try:
        build_id = api(f"apps/{app}/builds", payload)["id"]
    except HTTPError as exc:
        if exc.code != 402:
            raise
        print("::warning::No Codemagic build minutes available. Keeping GitHub retries.")
        return None
    if not re.fullmatch("[a-f0-9]{24}", build_id):
        raise RuntimeError("Unexpected Codemagic build ID")
    print(f"Codemagic: https://codemagic.io/app/{app}/build/{build_id}", flush=True)
    return build_id


def wait(app: str, build_id: str) -> dict | None:
    """确认构建来源和完成状态，提交与机型在原包留档后核对."""
    path = f"builds/{build_id}"
    started = time.monotonic()
    last_status = None
    queue_overdue = False
    while True:
        elapsed = time.monotonic() - started
        try:
            build = api(path)
        except HTTPError as exc:
            # 创建接口返回 202 后，查询端可能还看不到这次构建。
            if exc.code != 404 or elapsed > 60 or last_status is not None:
                raise
            time.sleep(5)
            continue
        if (
            build["id"] != build_id
            or build["app_id"] != app
            or build["workflow"]["id"] != WORKFLOW
            or build["workflow"]["source"] != "file"
        ):
            raise RuntimeError("Unexpected Codemagic build source")
        status = build["status"]
        if status != last_status:
            print(f"Codemagic status: {status}", flush=True)
            last_status = status
        if status == "finished":
            return build
        if status in {"failed", "timeout", "skipped", "canceled"}:
            raise RuntimeError(f"Codemagic build {build_id} ended with {status}")
        if elapsed >= 55 * 60:
            raise RuntimeError("Codemagic status did not settle")
        # 个人账户只有一个并发名额，排在其他仓库后面的构建也要有机会启动。
        if status in {"queued", "waiting"} and not build.get("started_at") and elapsed >= 30 * 60:
            if not queue_overdue:
                queue_overdue = True
                continue
            try:
                api(f"{path}/cancel", {})
            except HTTPError as exc:
                if exc.code != 409:
                    raise
                # 刚好完成时由下一轮读取最终状态。
                time.sleep(5)
                continue
            print("::warning::M2 queue timeout. Keeping GitHub retries.")
            return None
        time.sleep(12)


def download(build: dict) -> None:
    """保存有大小限制的原包，只把核验需要的元数据留在本机."""
    archives = [a for a in build["artifacts"] if a["name"] == ARCHIVE.name]
    if len(archives) != 1 or not 0 < archives[0]["size_in_bytes"] <= MAX_BYTES:
        raise RuntimeError("Expected one Codemagic release archive")
    artifact = archives[0]
    url = artifact["short_lived_download_url"]
    if urlsplit(url).scheme != "https":
        raise RuntimeError("Invalid artifact URL")
    # 临时下载地址不需要 API 令牌，也不能写入日志。
    try:
        with urlopen(url, timeout=90) as response:
            data = response.read(MAX_BYTES + 1)
    except OSError:
        raise RuntimeError("Codemagic archive download failed") from None
    if len(data) > MAX_BYTES:
        raise RuntimeError("Codemagic archive exceeds size limit")
    ARCHIVE.write_bytes(data)
    commit = build.get("commit")
    metadata = {
        "revision": commit.get("hash") if isinstance(commit, dict) else None,
        "instance_type": build.get("instance_type"),
        "size_in_bytes": artifact["size_in_bytes"],
    }
    METADATA.write_text(json.dumps(metadata), encoding="utf-8")


def verify_revision(revision: str | None) -> None:
    """允许当前工作流的提交，或由远端同名标签指向该提交的附注标签对象."""
    expected = os.environ["GITHUB_SHA"]
    if revision == expected:
        return
    ref = os.environ["GITHUB_REF"]
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision) or not ref.startswith("refs/tags/"):
        raise RuntimeError(f"Codemagic revision does not match workflow commit {expected}")

    # 浅检出可能只保留提交。一次查询同一个远端标签的对象和最终提交。
    peeled = ref + "^{}"
    output = subprocess.check_output(["git", "ls-remote", "--tags", "--exit-code", "origin", ref, peeled], text=True, timeout=30)
    refs = {name: sha for sha, name in (line.split("\t") for line in output.splitlines())}
    if refs.get(ref) != revision or refs.get(peeled) != expected:
        raise RuntimeError(f"Codemagic revision {revision} does not match {ref} at {expected}")
    print(f"Verified annotated tag {ref}: {revision} -> {expected}")


def verify() -> None:
    """原包留档后，分别检查机型、工作流版本和下载长度."""
    metadata = json.loads(METADATA.read_text(encoding="utf-8"))
    if metadata["instance_type"] != "mac_mini_m2":
        raise RuntimeError("Unexpected Codemagic machine, expected mac_mini_m2")
    verify_revision(metadata["revision"])
    if ARCHIVE.stat().st_size != metadata["size_in_bytes"]:
        raise RuntimeError("Incomplete Codemagic archive")


def main() -> None:
    """分别执行构建取包和留档后的核验，额度不足时保留 GitHub 重试."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("fetch", "verify"))
    if parser.parse_args().action == "verify":
        verify()
        return
    if not os.environ.get("CODEMAGIC_API_TOKEN"):
        print("::warning::No Codemagic token. Keeping GitHub retries.")
        return
    app = os.environ["CODEMAGIC_APP_ID"]
    if not re.fullmatch("[a-f0-9]{24}", app):
        raise RuntimeError("Invalid Codemagic app ID")
    build_id = start(app)
    if not build_id:
        return
    build = wait(app, build_id)
    if build is not None:
        download(build)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            print("received=true", file=stream)


if __name__ == "__main__":
    main()
