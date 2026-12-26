"""归档来自本次确认的构建，按白名单检查内容，再交给原发布作业."""

import hashlib
import os
import re
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

MAX_SIZE = 128 * 1024 * 1024


def validate(payloads: dict[str, bytes], version: str) -> None:
    """每种 ABI 只接受一个当前版本的 Apple Silicon wheel."""
    tags = {"cp311-abi3"}
    if len(payloads) != len(tags):
        raise ValueError("Unexpected ARM wheel count")
    for name, data in payloads.items():
        pattern = rf"riotmanifest-{re.escape(version)}-(cp3[0-9]+-(?:abi3|cp3[0-9]+))-macosx_[0-9]+_[0-9]+_arm64\.whl"
        match = re.fullmatch(pattern, name)
        if not match or match[1] not in tags:
            raise ValueError("Unexpected wheel version or ABI")
        tags.remove(match[1])
        with ZipFile(BytesIO(data)) as wheel:
            (native,) = (p for p in wheel.namelist() if re.fullmatch(r"riotmanifest/_native[.\w-]*\.so", p))
            with wheel.open(native) as binary:
                if binary.read(8) != bytes.fromhex("cffaedfe0c000001"):
                    raise ValueError("Expected an arm64 Mach-O file")
            tag = name.removesuffix(".whl").split("-", 2)[-1]
            metadata = wheel.read(f"riotmanifest-{version}.dist-info/WHEEL").decode().splitlines()
            if f"Tag: {tag}" not in metadata:
                raise ValueError("Wheel tag mismatch")


def main() -> None:
    """先检查每个文件，再写入新的归集目录."""
    with ZipFile("macos-arm-release.zip") as archive:
        entries = archive.infolist()
        names = set(archive.namelist())
        files = names - {"source-commit.txt", "SHA256SUMS"}
        if (
            len(names) != len(entries)
            or len(names) != len(files) + 2
            or sum(entry.file_size for entry in entries) > MAX_SIZE
            or any(not re.fullmatch(r"[a-zA-Z0-9_.+-]+", name) for name in files)
        ):
            raise ValueError("Unexpected archive contents")
        if archive.read("source-commit.txt").decode().strip() != os.environ["RELEASE_SHA"]:
            raise ValueError("Wrong release commit")
        payloads = {name: archive.read(name) for name in files}
        expected = sorted([hashlib.sha256(data).hexdigest(), name] for name, data in payloads.items())
        manifest = archive.read("SHA256SUMS").decode().splitlines()
        if sorted(line.split() for line in manifest) != expected:
            raise ValueError("Invalid file digest list")
    validate(payloads, os.environ["RELEASE_VERSION"])
    out = Path("verified-arm")
    out.mkdir()
    for digest, name in expected:
        print(f"Verified {name} sha256={digest}")
        (out / name).write_bytes(payloads[name])


if __name__ == "__main__":
    main()
