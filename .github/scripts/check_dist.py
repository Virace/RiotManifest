"""在各自的运行器上核实候选文件、安装来源和试装前后的摘要."""

import argparse
import hashlib
import os
import subprocess
from pathlib import Path


def digest(path: Path) -> str:
    """每次重新读取文件，防止报告的摘要和试装的文件不一致."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    """通过 uv 在干净环境中逐个解释器验证唯一的目标分发包."""
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("platform", help="sdist 或预期的平台标签模式")
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--python", nargs="+", default=["3.12"])
    args = parser.parse_args()

    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if commit != os.environ.get("SOURCE_SHA", commit):
        raise RuntimeError("Checkout does not match the requested commit")
    prefix = f"riotmanifest-{args.version}"
    pattern = f"{prefix}.tar.gz" if args.platform == "sdist" else f"{prefix}-cp311-abi3-{args.platform}.whl"
    (archive,) = args.dist.resolve().glob(pattern)
    before = digest(archive)
    check = Path(__file__).with_name("check_wheel.py")
    for version in args.python:
        subprocess.run(
            [
                "uv", "run", "--isolated", "--no-project", "--python", version, "--with", str(archive),
                "python", "-I", str(check), args.version, "--archive", str(archive),
            ],
            check=True,
        )
        if digest(archive) != before:
            raise RuntimeError("Distribution changed during installation")
        print(f"Verified {archive.name} on CPython {version}", flush=True)

    result = f"{commit}  {before}  {archive.name}"
    print(f"SHA256  {result}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            print(f"Verified on CPython {', '.join(args.python)}\n\n    {result}", file=stream)


if __name__ == "__main__":
    main()
