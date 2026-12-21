"""在目标文件同目录准备独占临时文件，校验全部通过后逐个原子替换."""

from __future__ import annotations

import asyncio
import re
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from os import PathLike, stat_result
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import ParamSpec, TypeVar

from riotmanifest.errors import ManifestError

_P = ParamSpec("_P")
_T = TypeVar("_T")
STAGING_SUFFIX = ".rman-tmp"
_RESERVED = re.compile(
    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]) *(?:\.|$)",
    re.IGNORECASE,
)


async def run_blocking(fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """异步执行阻塞操作，取消时等线程退出后才允许调用方清理临时文件.

    Args:
        fn: 需要在线程中执行的函数。
        *args: 位置参数。
        **kwargs: 关键字参数。

    Returns:
        函数返回值。

    Raises:
        asyncio.CancelledError: 调用协程被取消。正常执行时透传函数异常。
    """
    return await run_native(lambda: fn(*args, **kwargs))


async def run_native(
    work: Callable[[], _T],
    cancel: Callable[[], None] | None = None,
    *,
    interval: float | None = None,
    tick: Callable[[], Awaitable[None]] | None = None,
) -> _T:
    """异步执行阻塞任务，取消时先发停止信号，再等工作线程释放所有文件句柄.

    Args:
        work: 同步执行的操作。
        cancel: 在事件循环中传递给原生层或写入线程的停止信号。
        interval: 周期上报间隔，非正数或 None 禁用。
        tick: 周期进度回调。

    Returns:
        阻塞操作的返回值。

    Raises:
        asyncio.CancelledError: 操作被取消，后台写入已结束。
    """
    task = asyncio.create_task(asyncio.to_thread(work))
    try:
        if tick is not None and interval is not None and interval > 0:
            while not task.done():
                done, _ = await asyncio.wait([task], timeout=interval)
                if not done:
                    await tick()
        return await asyncio.shield(task)
    finally:
        # asyncio 取消不会结束原生线程。包括重复取消在内，都必须等写入方释放句柄。
        if not task.done():
            if cancel is not None:
                cancel()
            done = asyncio.gather(task, return_exceptions=True)
            while not done.done():
                try:
                    await asyncio.shield(done)
                except asyncio.CancelledError:
                    continue


def _check_entry(path: Path, *, directory: bool) -> None:
    """用 lstat 拒绝符号链接、重解析点以及非预期的文件类型，允许不存在的节点."""
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return
    reparse = getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if reparse or not check(meta.st_mode):
        raise ManifestError("unsafe_path", "staging")


def validate_name(name: str, *, allow_state: bool = False) -> None:
    """验证相对路径组件，读取安装状态时无需访问磁盘.

    Args:
        name: 使用正斜杠的清单相对路径。
        allow_state: 仅在访问更新器自身状态时允许 .rman 路径。

    Raises:
        ManifestError: 路径可能越界或产生别名冲突。
    """
    # 在所有平台按同一规则拒绝驱动器、UNC、NTFS 数据流和 Windows 文件名别名。
    parts = name.split("/")
    if not allow_state and parts[0].casefold() == ".rman":
        raise ManifestError("unsafe_path", "staging")
    for part in parts:
        if (
            not part
            or part.endswith((" ", "."))
            or any(ord(char) < 32 or char in '<>:"\\|?*' for char in part)
            or _RESERVED.match(part)
        ):
            raise ManifestError("unsafe_path", "staging")


def safe_output(root: Path, name: str, *, allow_state: bool = False) -> Path:
    """验证清单路径在指定目录内且不经过链接，不创建目录或文件.

    Args:
        root: 用户指定的输出目录。
        name: 使用正斜杠的清单相对路径。
        allow_state: 仅在访问更新器自身状态时允许 .rman 路径。

    Returns:
        经检查的本机路径。

    Raises:
        ManifestError: 路径可能越界、别名冲突或存在不安全的目标节点。
        OSError: 无法读取路径状态。
    """
    validate_name(name, allow_state=allow_state)
    path = root.absolute()
    for part in name.split("/"):
        _check_entry(path, directory=True)
        path /= part
    _check_entry(path, directory=False)
    return path


@dataclass(slots=True)
class _Pending:
    """用于识别本次操作创建的临时文件，禁止替换同名的其他对象."""

    path: Path
    device: int
    inode: int
    size: int
    sealed: tuple[int, int] | ManifestError | None = None

    def check(self) -> stat_result:
        """检查身份并返回当前状态，发现被调包的文件时拒绝提交和清理."""
        current = self.path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_dev != self.device
            or current.st_ino != self.inode
            or current.st_nlink != 1
        ):
            raise ManifestError("staging_changed", "staging")
        return current


class Staging:
    """一次批量写入的临时文件集合，退出上下文自动丢弃尚未提交的文件."""

    def __init__(self, output_dir: str | PathLike[str]) -> None:
        """记录目标目录，不提前创建目录.

        Args:
            output_dir: 下载或更新目标根目录。
        """
        self.root = Path(output_dir).absolute()
        self._pending: dict[str, _Pending] = {}

    def __enter__(self) -> Staging:
        """返回临时文件集合."""
        return self

    def __exit__(self, *exc: object) -> None:
        """逐一核验并清理本次临时文件，不让清理异常覆盖原始失败."""
        error: ManifestError | None = None
        for name, item in self._pending.items():
            try:
                safe_output(self.root, Path(name).with_name(item.path.name).as_posix())
                item.check()
                item.path.unlink()
            except (FileNotFoundError, ManifestError):
                # 原对象缺失、被替换或父目录不再可信时，当前路径不属于本次清理。
                # 相关文件的失败已经由写入或提交阶段交给调用方。
                continue
            except OSError as failure:
                error = ManifestError(
                    "io_error", "staging", reason=type(failure).__name__, errno=failure.errno
                )
        self._pending.clear()
        if error is not None and not exc[0]:
            raise error

    def stage(self, name: str, size: int) -> Path:
        """预分配同目录的独占文件，保证跨进程和旧的残留文件互不覆盖.

        Args:
            name: 清单文件名。
            size: 解压后的字节数。

        Returns:
            临时文件的绝对路径。

        Raises:
            ManifestError: 路径不安全或同一文件重复准备。
            OSError: 目录或临时文件创建失败。
        """
        if name in self._pending:
            raise ManifestError("duplicate_target", "staging")
        target = safe_output(self.root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        safe_output(self.root, name)
        with NamedTemporaryFile(
            dir=target.parent, prefix=".rman-", suffix=STAGING_SUFFIX, delete=False
        ) as stream:
            path = Path(stream.name)
            info = path.lstat()
            self._pending[name] = _Pending(path, info.st_dev, info.st_ino, size)
            stream.truncate(size)
        return path

    def seal(self) -> None:
        """在原生写入全部停止后记录文件时间，供提交时核对收尾期间的改动.

        首次检查失败的文件在提交时单独报错，其他文件及清单仍能独立提交。
        后续调用不能覆盖已取得的时间戳或清除失败记录。
        """
        for pending in self._pending.values():
            if pending.sealed is not None:
                continue
            try:
                current = pending.check()
            except ManifestError as exc:
                pending.sealed = exc.with_context()
            except OSError as exc:
                pending.sealed = ManifestError(
                    "io_error", "staging", reason=type(exc).__name__, errno=exc.errno
                )
            else:
                pending.sealed = current.st_mtime_ns, current.st_ctime_ns

    def commit(self, name: str) -> None:
        """检查临时文件身份和长度，原子替换目标文件.

        Args:
            name: 已由本次操作预分配且全部校验通过的清单文件名。

        Raises:
            ManifestError: 路径、文件身份或大小发生变化。
            OSError: 操作系统拒绝替换。
        """
        target = safe_output(self.root, name)
        pending = self._pending[name]
        if isinstance(pending.sealed, ManifestError):
            raise pending.sealed.with_context()
        current = pending.check()
        if current.st_size != pending.size:
            raise ManifestError("size_mismatch", "staging", expected=pending.size, actual=current.st_size)
        if pending.sealed is not None and pending.sealed != (current.st_mtime_ns, current.st_ctime_ns):
            raise ManifestError("staging_changed", "staging")
        pending.path.replace(target)
        del self._pending[name]
