"""在隔离环境中检查安装的 wheel 和实际加载的原生模块."""

import argparse
import sys
from importlib.metadata import distribution
from importlib.util import find_spec

from riotmanifest import Manifest, ManifestError
from riotmanifest.diff import diff_manifests


def main() -> None:
    """校验 wheel 版本、稳定 ABI、依赖隔离以及一次原生解析失败的结构化信息.

    Raises:
        RuntimeError: 安装产物不符合 3.0 的包或错误合同。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--extra", choices=["edge", "wad"])
    args = parser.parse_args()

    package = distribution("riotmanifest")
    if package.version != args.version:
        raise RuntimeError(f"Expected {args.version}, installed {package.version}")
    if "Tag: cp310-abi3-" not in (package.read_text("WHEEL") or ""):
        raise RuntimeError("Expected a CPython 3.10+ abi3 wheel")
    # 编辑安装也带 abi3 标签，但可能只包含指向本地源码树的 .pth。
    files = {file.as_posix(): file for file in package.files or ()}
    if not any(file.suffix in {".pyd", ".so"} and file.locate().is_file() for file in files.values()):
        raise RuntimeError("Native extension is missing from the installed wheel")
    licenses = f"riotmanifest-{package.version}.dist-info/licenses"
    for path in (
        "riotmanifest/py.typed",
        "riotmanifest/_native.pyi",
        f"{licenses}/LICENSE",
        f"{licenses}/THIRD_PARTY_NOTICES.txt",
    ):
        if path not in files or not files[path].locate().is_file():
            raise RuntimeError(f"Missing installed wheel file: {path}")
    if not callable(diff_manifests):
        raise RuntimeError("Manifest diff is unavailable")

    # 可选包即使装在环境里，普通清单与 diff 导入也不能触发对应模块的加载。
    for extra, module in {"edge": "dns", "wad": "league_tools"}.items():
        if module in sys.modules or (find_spec(module) is not None) != (args.extra == extra):
            raise RuntimeError(f"Unexpected optional dependency state for {module}")
    if find_spec("loguru") is not None:
        raise RuntimeError("Loguru unexpectedly installed")
    if args.extra is None and any(find_spec(module) is not None for module in ("pyzstd", "blake3")):
        raise RuntimeError("Base install unexpectedly needs Python decoding or hashing dependencies")

    try:
        Manifest(b"RMAN")
    except ManifestError as exc:
        if (exc.code, exc.stage) != ("truncated", "header"):
            raise RuntimeError(f"Unexpected error: {exc.code}, {exc.stage}") from exc
    else:
        raise RuntimeError("Truncated RMAN was accepted")


if __name__ == "__main__":
    main()
