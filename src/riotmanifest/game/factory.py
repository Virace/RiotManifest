"""LCU/GAME 元数据加载、版本配对与清单引用."""

from __future__ import annotations

import logging
import plistlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any
from xml.parsers.expat import ExpatError

from riotmanifest.diagnostics import emit, operation_id
from riotmanifest.errors import ManifestError
from riotmanifest.game.metadata import (
    expected_manifest_id,
    extract_manifest_id,
    fetch_game_data,
    fetch_lcu_data,
    version_key,
)
from riotmanifest.manifest import File, Manifest

LCU_EXE_PATH = "LeagueClient.exe"
LCU_MACOS_INFO_PLIST_PATH = "Contents/LoL/LeagueClient.app/Contents/Info.plist"
_ReadAt = Callable[[File, int, int], bytes]
_VERSION_SCAN_WINDOW = 1024 * 1024
_VERSION_LABEL_WINDOW = 512
WINDOWS_VERSION_PATTERN = re.compile(rb"(?:[0-9]\x00)+(?:\.\x00(?:[0-9]\x00)+){3}")
SYSTEM_BRANCH_PATTERN = re.compile(r"^\s*branch:\s*Releases/(?P<patch>\d+\.\d+)\s*$", re.MULTILINE)


class VersionMatchMode(str, Enum):  # noqa: UP042
    """版本匹配模式."""

    STRICT = "strict"
    IGNORE_REVISION = "ignore_revision"
    PATCH_LATEST = "patch_latest"


class VersionDisplayMode(str, Enum):  # noqa: UP042
    """统一版本号的显示模式."""

    IGNORE_REVISION = "ignore_revision"
    LCU = "lcu"
    GAME = "game"


@dataclass(frozen=True)
class VersionInfo:
    """版本信息标准模型."""

    normalized_build: str
    patch_version: str
    metadata_version: str | None = None
    exe_version: str | None = None

    @property
    def compact_version(self) -> str:
        """返回三段紧凑版本号."""
        return self.metadata_version or self.normalized_build

    @property
    def dotted_version(self) -> str:
        """返回四段点分版本号."""
        return self.exe_version or _compact_to_dotted_version(self.normalized_build)

    @property
    def display_version(self) -> str:
        """返回来源对应的默认展示版本号."""
        if self.metadata_version is not None:
            return self.metadata_version
        return self.dotted_version


@dataclass(frozen=True)
class ManifestRef:
    """Manifest 引用信息."""

    artifact_group: str
    region: str
    source: str
    url: str = field(repr=False)
    manifest_id: str
    version: VersionInfo | None

    def open(self, *, expected_id: int | None = None, **manifest_options: Any) -> Manifest:
        """直接打开此引用指向的清单，不重新查询版本或配对.

        Args:
            expected_id: 引用没有完整标识时可补充预期 ID，不能覆盖已有标识。
            **manifest_options: 传给 Manifest 的读取选项，例如 range_source 和 cache_bytes。

        Returns:
            由调用方负责关闭的新清单。

        Raises:
            ValueError: 指定的预期 ID 与引用冲突或读取参数无效。
            ManifestError: 清单不可读取、损坏或与预期 ID 不符。
        """
        pinned = expected_manifest_id(self.manifest_id)
        if expected_id is None:
            expected_id = pinned
        elif pinned is not None and expected_id != pinned:
            raise ValueError("expected_id 与清单引用的标识不一致")
        return Manifest(self.url, expected_id=expected_id, **manifest_options)


@dataclass(frozen=True)
class ResolvedVersion:
    """统一版本号对象，可按不同模式输出字符串."""

    lcu: VersionInfo
    game: VersionInfo
    display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION

    @property
    def patch_version(self) -> str:
        """返回统一补丁版本."""
        return self.lcu.patch_version

    @property
    def value(self) -> str:
        """返回当前显示模式下的字符串值."""
        if self.display_mode is VersionDisplayMode.LCU:
            return self.lcu.dotted_version
        if self.display_mode is VersionDisplayMode.GAME:
            return self.game.compact_version
        return self.patch_version

    def with_display_mode(self, display_mode: VersionDisplayMode) -> ResolvedVersion:
        """切换版本号显示模式.

        Args:
            display_mode: 输出补丁号、LCU 版本或 GAME 版本。

        Returns:
            原版本信息采用新显示模式的副本。
        """
        return ResolvedVersion(
            lcu=self.lcu,
            game=self.game,
            display_mode=display_mode,
        )

    def __str__(self) -> str:
        """返回当前显示模式下的统一版本号."""
        return self.value


@dataclass(frozen=True)
class ResolvedManifestPair:
    """按用户可见大区解析并匹配得到的一对 LCU/GAME manifest."""

    region: str
    version: ResolvedVersion
    lcu: ManifestRef
    game: ManifestRef
    match_mode: VersionMatchMode
    is_exact_match: bool
    match_reason: str
    candidate_count: int


@dataclass(frozen=True)
class _RegionConfigRecord:
    """单个用户可见大区对应的底层配置记录."""

    canonical_region: str
    patchline: str
    lcu_config_id: str
    launcher_region: str | None
    manifest_url: str = field(repr=False)
    manifest_id: str
    version_hint: str | None
    game_version_set: str | None
    game_artifact_type: str | None
    game_platform: str | None
    aliases: tuple[str, ...]


class LeagueManifestError(Exception):
    """League manifest 解析相关错误基类."""


class RegionConfigNotFoundError(LeagueManifestError):
    """目标大区不存在对应客户端配置时抛出."""


class LcuVersionUnavailableError(LeagueManifestError):
    """无法严格解析 LCU 版本时抛出."""


class ConsistentGameManifestNotFoundError(LeagueManifestError):
    """无法找到满足匹配规则的 GAME manifest 时抛出."""


def _compact_to_dotted_version(compact_version: str) -> str:
    """把三段紧凑版本号转换为四段点分版本号."""
    parts = compact_version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError("无法把紧凑版本号转换为四段格式")

    build = parts[2]
    if len(build) <= 4:
        raise ValueError("紧凑版本号第三段长度不足，无法拆分为 3/4 结构")
    return f"{parts[0]}.{parts[1]}.{build[:-4]}.{build[-4:]}"


def _normalize_metadata_version(metadata_version: str) -> tuple[str, str]:
    """标准化 metadata 版本号并返回紧凑 build 与补丁号."""
    sanitized = metadata_version.split("+", 1)[0]
    parts = sanitized.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ConsistentGameManifestNotFoundError("无法解析 GAME metadata 版本号")
    if len(parts[2]) <= 4:
        raise ConsistentGameManifestNotFoundError("GAME metadata 版本号不满足 3/4 结构约束")
    return sanitized, f"{parts[0]}.{parts[1]}"


def _normalize_exe_version(exe_version: str) -> tuple[str, str]:
    """标准化 exe 版本号并返回紧凑 build 与补丁号."""
    parts = exe_version.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        raise LcuVersionUnavailableError("无法解析 exe 版本号")

    major, minor, build, revision = parts
    if len(revision) > 4:
        raise LcuVersionUnavailableError("exe 版本号第四段超过 4 位")

    patch_version = f"{major}.{minor}"
    return f"{patch_version}.{build}{revision.zfill(4)}", patch_version


def _build_lcu_version_info(exe_version: str) -> VersionInfo:
    """把 LCU exe 版本转换为标准版本模型."""
    compact_version, patch_version = _normalize_exe_version(exe_version)
    return VersionInfo(
        normalized_build=compact_version,
        patch_version=patch_version,
        exe_version=exe_version,
    )


def _build_game_version_info(metadata_version: str) -> VersionInfo:
    """把 GAME metadata 版本转换为标准版本模型."""
    compact_version, patch_version = _normalize_metadata_version(metadata_version)
    return VersionInfo(
        normalized_build=compact_version,
        patch_version=patch_version,
        metadata_version=compact_version,
    )


def _is_not_newer_than_lcu(*, game_version: VersionInfo, lcu_version: VersionInfo) -> bool:
    """判断 GAME build 是否不高于给定 LCU build.

    Args:
        game_version: GAME 侧版本信息。
        lcu_version: LCU 侧版本信息。

    Returns:
        当 GAME build 小于等于 LCU build 时返回 `True`。
    """
    return version_key(game_version.normalized_build) <= version_key(lcu_version.normalized_build)


def _select_highest_game_candidate(candidates: list[ManifestRef]) -> ManifestRef:
    """从 GAME 候选中选出版本号最大的一个.

    Args:
        candidates: 已保证携带版本信息的 GAME 候选列表。

    Returns:
        版本号最大的 GAME 候选。
    """
    return max(
        candidates,
        key=lambda item: version_key(item.version.normalized_build if item.version else ""),
    )


def _version_bytes(file: File, read_at: _ReadAt | None, offset: int = 0, length: int | None = None) -> bytes:
    """按当前文件的逻辑坐标读取版本载体，不接管应用的窗口或取消控制."""
    size = file.size if length is None else length
    if read_at is None:
        with file.open() as source:
            return source.read_at(offset, size)
    file.manifest._require_open()
    context = {"manifest_id": file.manifest.manifest_id, "file_index": file.index}
    if file.link:
        raise ManifestError("invalid_file", "read", **context)
    data = read_at(file, offset, size)
    file.manifest._require_open()
    if not isinstance(data, bytes):
        raise ManifestError("source_error", "read", reason="invalid_result", **context)
    if len(data) != size:
        raise ManifestError("short_read", "read", expected=size, actual=len(data), logical_offset=offset, **context)
    return data


class _LcuVersionResolver:
    """从 LCU manifest 中提取真实客户端版本."""

    def __init__(self) -> None:
        """初始化版本缓存."""
        self._cache: dict[str, VersionInfo] = {}

    def resolve(self, manifest_url: str) -> VersionInfo:
        """解析 manifest 对应的 LCU 精确版本.

        Args:
            manifest_url: 固定版本清单的 URL。

        Returns:
            已验证的 LCU 版本信息。

        Raises:
            LcuVersionUnavailableError: 无法从清单取得精确版本。
        """
        cached = self._cache.get(manifest_url)
        if cached is not None:
            return cached

        with Manifest(manifest_url, expected_id=expected_manifest_id(manifest_url)) as manifest:
            version = self._resolve_from_manifest(manifest)

        self._cache[manifest_url] = version
        return version

    def _resolve_from_manifest(self, manifest: Manifest, read_at: _ReadAt | None = None) -> VersionInfo:
        """优先读 Windows 版本，其次读 macOS 属性表；仅有补丁提示时拒绝推测 build."""
        if LCU_EXE_PATH in manifest.files:
            return self._read_windows_version(manifest, LCU_EXE_PATH, read_at)

        if LCU_MACOS_INFO_PLIST_PATH in manifest.files:
            payload = _version_bytes(manifest.files[LCU_MACOS_INFO_PLIST_PATH], read_at)
            return _build_lcu_version_info(self._extract_macos_version(payload))

        patch_version = self._extract_patch_version_hint(manifest, read_at)
        if patch_version is not None:
            raise LcuVersionUnavailableError(
                f"清单 {manifest.manifest_id:016X} 只能解析到补丁版本 {patch_version}，无法得到精确 LCU build"
            )
        raise LcuVersionUnavailableError(f"清单 {manifest.manifest_id:016X} 中不存在可用的 LCU 版本载体")

    def _read_windows_version(self, manifest: Manifest, name: str, read_at: _ReadAt | None = None) -> VersionInfo:
        """从 PE 尾部向前搜索版本，保留相邻窗口间可能被截断的标签和值."""
        file = manifest.files[name]
        end = file.size
        overlap = b""
        # 常见版本资源靠近文件尾，只要找到精确版本就无需再取剩余分片。
        while end:
            start = max(0, end - _VERSION_SCAN_WINDOW)
            window = _version_bytes(file, read_at, start, end - start) + overlap
            try:
                version = self._extract_windows_version(window)
            except LcuVersionUnavailableError:
                overlap = window[:_VERSION_LABEL_WINDOW]
                end = start
            else:
                return _build_lcu_version_info(version)
        raise LcuVersionUnavailableError(f"清单 {manifest.manifest_id:016X} 的 {name} 缺少 FileVersion/ProductVersion")

    @staticmethod
    def _extract_windows_version(payload: bytes) -> str:
        """从 Windows PE 文件中提取 `FileVersion` 或 `ProductVersion`."""
        for label in ("ProductVersion", "FileVersion"):
            marker = label.encode("utf-16le")
            index = payload.find(marker)
            # 代码或资源表也可能包含标签文本，继续查找带版本值的项。
            while index >= 0:
                match = WINDOWS_VERSION_PATTERN.search(payload, index, index + _VERSION_LABEL_WINDOW)
                if match:
                    return match.group(0).decode("utf-16le")
                index = payload.find(marker, index + len(marker))

        raise LcuVersionUnavailableError("无法从 PE 中提取 FileVersion/ProductVersion")

    @staticmethod
    def _extract_macos_version(payload: bytes) -> str:
        """从 macOS Info.plist 中提取版本.

        Notes:
            这是非主要支持路径，当前主要版本提取目标仍是 Windows 客户端载体。
        """
        try:
            plist_data = plistlib.loads(payload)
        except (plistlib.InvalidFileException, ValueError, ExpatError):
            raise LcuVersionUnavailableError("无法解析 Info.plist") from None
        if not isinstance(plist_data, dict):
            raise LcuVersionUnavailableError("Info.plist 缺少属性字典")
        for key in ("FileVersion", "CFBundleVersion", "CFBundleShortVersionString"):
            value = plist_data.get(key)
            if isinstance(value, str) and value:
                return value
        raise LcuVersionUnavailableError("无法从 Info.plist 中提取客户端版本")

    @staticmethod
    def _extract_patch_version_hint(manifest: Manifest, read_at: _ReadAt | None = None) -> str | None:
        """从 system.yaml 读取仅供报错的补丁提示，绝不当作精确 build."""
        if "system.yaml" not in manifest.files:
            return None
        content = _version_bytes(manifest.files["system.yaml"], read_at).decode("utf-8", errors="ignore")
        match = SYSTEM_BRANCH_PATTERN.search(content)
        return match.group("patch") if match else None


class LeagueManifestResolver:
    """按用户可见大区整合《英雄联盟》LCU/GAME 清单并构造一致版本对."""

    def __init__(self) -> None:
        """初始化大区映射缓存与版本解析器."""
        self._lcu_data: dict[str, _RegionConfigRecord] = {}
        self._region_aliases: dict[str, str] = {}
        self._game_data: dict[str, list[ManifestRef]] = {}
        self._lcu_version_resolver = _LcuVersionResolver()

    def _resolve_region_record(self, region: str) -> _RegionConfigRecord:
        """按用户输入的大区标识解析底层配置记录."""
        if not self._lcu_data:
            self.load_lcu_data()

        normalized_region = region.strip().upper()
        canonical_region = self._region_aliases.get(normalized_region, normalized_region)
        record = self._lcu_data.get(canonical_region)
        if record is None:
            raise RegionConfigNotFoundError(f"区域 {region} 没有可用的客户端配置")
        return record

    def load_lcu_data(self) -> None:
        """加载并解析所有 patchline 的 LCU 配置数据."""
        operation = operation_id()
        raw_data = fetch_lcu_data(operation=operation)
        records: dict[str, _RegionConfigRecord] = {}
        aliases: dict[str, str] = {}

        for patchline_items in raw_data.values():
            for item in patchline_items.values():
                canonical_region = str(item.get("canonical_region") or "").strip().upper()
                if not canonical_region:
                    continue

                alias_values = tuple(
                    alias.strip().upper()
                    for alias in (item.get("region_aliases") or [])
                    if isinstance(alias, str) and alias.strip()
                ) or (canonical_region,)
                record = _RegionConfigRecord(
                    canonical_region=canonical_region,
                    patchline=str(item.get("patchline") or "").strip().lower(),
                    lcu_config_id=str(item.get("lcu_config_id") or "").strip().upper(),
                    launcher_region=(str(item.get("launcher_region") or "").strip().upper() or None),
                    manifest_url=item["url"],
                    manifest_id=item["manifest_id"],
                    version_hint=item.get("version_hint") or None,
                    game_version_set=(str(item.get("game_version_set") or "").strip().upper() or None),
                    game_artifact_type=item.get("game_artifact_type") or None,
                    game_platform=item.get("game_platform") or None,
                    aliases=alias_values,
                )
                records[canonical_region] = record
                for alias in alias_values:
                    existing_region = aliases.get(alias)
                    if existing_region is not None and existing_region != canonical_region:
                        emit(
                            "game",
                            logging.WARNING,
                            "region_alias_conflict",
                            operation_id=operation,
                            stage="discovery",
                            alias=alias,
                            retained_region=existing_region,
                            ignored_region=canonical_region,
                        )
                        continue
                    aliases[alias] = canonical_region

        self._lcu_data = records
        self._game_data.clear()
        self._region_aliases = aliases

    def load_game_data(self, regions: list[str] | None = None) -> None:
        """加载并解析指定大区的 GAME 候选数据.

        Args:
            regions: 区域名或 version-set 列表，默认查询 EUW1 和 PBE1。
        """
        regions = regions or ["EUW1", "PBE1"]
        operation = operation_id()

        for region in regions:
            normalized_region = region.strip().upper()
            record = None
            if self._lcu_data:
                try:
                    record = self._resolve_region_record(region)
                except RegionConfigNotFoundError:
                    record = None

            if record is None:
                canonical_region = normalized_region
                version_set = normalized_region
                artifact_type = "lol-game-client"
                artifact_platform = "windows"
            else:
                canonical_region = record.canonical_region
                version_set = record.game_version_set or canonical_region
                artifact_type = record.game_artifact_type or "lol-game-client"
                artifact_platform = record.game_platform or "windows"

            releases = fetch_game_data(
                operation=operation,
                region=version_set,
                artifact_type=artifact_type,
                platform=artifact_platform,
            )
            self._game_data[canonical_region] = [
                ManifestRef(
                    artifact_group="game",
                    region=canonical_region,
                    source="sieve",
                    url=item["url"],
                    manifest_id=extract_manifest_id(item["url"]),
                    version=_build_game_version_info(item["version"]),
                )
                for item in releases
            ]

    def get_lcu_manifest(self, region: str = "EUW") -> ManifestRef:
        """返回指定大区当前 LCU 配置中的 manifest 引用.

        Args:
            region: 用户可见的大区标识，例如 `EUW`、`EUW1` 或 `PBE`。

        Returns:
            当前大区对应的 LCU manifest 引用。

        Raises:
            RegionConfigNotFoundError: 当目标大区不存在对应配置时抛出。
        """
        record = self._resolve_region_record(region)

        return ManifestRef(
            artifact_group="lcu",
            region=record.canonical_region,
            source="clientconfig",
            url=record.manifest_url,
            manifest_id=record.manifest_id,
            version=None,
        )

    def list_game_candidates(self, region: str = "EUW") -> list[ManifestRef]:
        """列出指定大区对应的 GAME 候选集合.

        Args:
            region: 用户可见的大区标识，例如 `EUW`、`EUW1` 或 `PBE`。

        Returns:
            该大区关联的 GAME manifest 候选列表。

        Raises:
            RegionConfigNotFoundError: 当目标大区不存在对应配置时抛出。
        """
        # 单独按 version-set 预加载时未必有 clientconfig，优先复用该次请求的结果。
        key = region.strip().upper()
        if not self._lcu_data and key in self._game_data:
            return list(self._game_data[key])
        record = self._resolve_region_record(region)
        if not record.game_version_set:
            raise RegionConfigNotFoundError(f"区域 {region} 缺少可用的 GAME version-set")

        if record.canonical_region not in self._game_data:
            self.load_game_data([record.canonical_region])
        return list(self._game_data[record.canonical_region])

    @contextmanager
    def open_pair_with_lcu(
        self,
        region: str = "EUW",
        *,
        match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION,
        version_display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION,
        **lcu_options: Any,
    ) -> Iterator[tuple[ResolvedManifestPair, Manifest]]:
        """配对并借用解析版本时打开的 LCU，退出时关闭。GAME 仍由调用方按需打开.

        lcu_options 直接传给当前 LCU 引用的 open，包括 range_source 和 expected_id。
        版本取自本次打开的清单，不读写按 URL 保存的版本缓存。
        """
        match_mode = VersionMatchMode(match_mode)
        version_display_mode = VersionDisplayMode(version_display_mode)
        ref = self.get_lcu_manifest(region)
        with ref.open(**lcu_options) as lcu:
            version = self._lcu_version_resolver._resolve_from_manifest(lcu)
            yield self._match_pair(region, ref, version, match_mode, version_display_mode), lcu

    def resolve_manifest_pair(
        self,
        region: str = "EUW",
        *,
        match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION,
        version_display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION,
    ) -> ResolvedManifestPair:
        """解析指定大区当前版本规则明确的一对 LCU/GAME manifest.

        Args:
            region: 用户可见的大区标识，例如 `EUW`、`EUW1` 或 `PBE`。
            match_mode: 版本匹配模式。`strict` 需要 build 完全一致；
                `ignore_revision` 允许只按 `major.minor` 匹配。
            version_display_mode: 统一版本号的默认显示模式。

        Returns:
            指定大区解析出的 manifest 对。

        Raises:
            RegionConfigNotFoundError: 当目标大区不存在有效配置时抛出。
            LcuVersionUnavailableError: 当无法解析 LCU 精确版本时抛出。
            ConsistentGameManifestNotFoundError: 当找不到满足规则的 GAME 清单时抛出。
        """
        if isinstance(match_mode, str):
            match_mode = VersionMatchMode(match_mode)
        if isinstance(version_display_mode, str):
            version_display_mode = VersionDisplayMode(version_display_mode)

        ref = self.get_lcu_manifest(region)
        version = self._lcu_version_resolver.resolve(ref.url)
        return self._match_pair(region, ref, version, match_mode, version_display_mode)

    def _match_pair(
        self,
        region: str,
        ref: ManifestRef,
        lcu_version: VersionInfo,
        match_mode: VersionMatchMode,
        version_display_mode: VersionDisplayMode,
    ) -> ResolvedManifestPair:
        resolved_region = ref.region
        lcu_manifest = replace(ref, version=lcu_version)

        candidates = self.list_game_candidates(region)
        exact_matches = [
            candidate
            for candidate in candidates
            if candidate.version and candidate.version.normalized_build == lcu_version.normalized_build
        ]
        if exact_matches:
            selected = max(
                exact_matches,
                key=lambda item: version_key(item.version.display_version if item.version else ""),
            )
            return ResolvedManifestPair(
                region=resolved_region,
                version=ResolvedVersion(
                    lcu=lcu_version,
                    game=selected.version,
                    display_mode=version_display_mode,
                ),
                lcu=lcu_manifest,
                game=selected,
                match_mode=match_mode,
                is_exact_match=True,
                match_reason="normalized_build_match",
                candidate_count=len(candidates),
            )

        if match_mode is VersionMatchMode.STRICT:
            raise ConsistentGameManifestNotFoundError(
                f"区域 {resolved_region} 未找到与 LCU build {lcu_version.normalized_build} 完全一致的 GAME manifest"
            )

        patch_matches = [
            candidate
            for candidate in candidates
            if candidate.version and candidate.version.patch_version == lcu_version.patch_version
        ]
        if not patch_matches:
            raise ConsistentGameManifestNotFoundError(
                f"区域 {resolved_region} 未找到与补丁版本 {lcu_version.patch_version} 一致的 GAME manifest"
            )

        if match_mode is VersionMatchMode.PATCH_LATEST:
            selected = _select_highest_game_candidate(patch_matches)
            return ResolvedManifestPair(
                region=resolved_region,
                version=ResolvedVersion(
                    lcu=lcu_version,
                    game=selected.version,
                    display_mode=version_display_mode,
                ),
                lcu=lcu_manifest,
                game=selected,
                match_mode=match_mode,
                is_exact_match=bool(selected.version and selected.version.normalized_build == lcu_version.normalized_build),
                match_reason="patch_latest_fallback",
                candidate_count=len(candidates),
            )

        # live 实测表明安装器不会优先选择比当前 LCU 更高的 GAME build，
        # 因此默认宽松模式也必须把候选限制在“同补丁且不高于 LCU”这一安全子集内。
        compatible_patch_matches = [
            candidate
            for candidate in patch_matches
            if candidate.version
            and _is_not_newer_than_lcu(
                game_version=candidate.version,
                lcu_version=lcu_version,
            )
        ]
        if not compatible_patch_matches:
            raise ConsistentGameManifestNotFoundError(
                f"区域 {resolved_region} 在补丁 {lcu_version.patch_version} 下没有不高于 "
                f"LCU build {lcu_version.normalized_build} 的 GAME manifest"
            )

        selected = _select_highest_game_candidate(compatible_patch_matches)
        return ResolvedManifestPair(
            region=resolved_region,
            version=ResolvedVersion(
                lcu=lcu_version,
                game=selected.version,
                display_mode=version_display_mode,
            ),
            lcu=lcu_manifest,
            game=selected,
            match_mode=match_mode,
            is_exact_match=bool(selected.version and selected.version.normalized_build == lcu_version.normalized_build),
            match_reason="ignore_revision_fallback",
            candidate_count=len(candidates),
        )

    def resolve_version(
        self,
        region: str = "EUW",
        *,
        match_mode: VersionMatchMode = VersionMatchMode.IGNORE_REVISION,
        display_mode: VersionDisplayMode = VersionDisplayMode.IGNORE_REVISION,
    ) -> ResolvedVersion:
        """返回指定大区的统一版本号对象.

        Args:
            region: 区域名或平台别名。
            match_mode: LCU 和 GAME 版本匹配规则。
            display_mode: 转成字符串时采用的显示格式。

        Returns:
            成功匹配的版本对。

        Raises:
            LeagueManifestError: 区域不可用或未找到匹配版本。
        """
        pair = self.resolve_manifest_pair(
            region=region,
            match_mode=match_mode,
            version_display_mode=display_mode,
        )
        return pair.version

    def available_regions(self) -> list[str]:
        """首次调用会加载区域配置.

        Returns:
            已排序的主区域名列表。
        """
        if not self._lcu_data:
            self.load_lcu_data()
        return sorted(self._lcu_data.keys())

    def available_game_regions(self) -> list[str]:
        """查看当前缓存中的 GAME 候选大区.

        Returns:
            已排序的区域名列表。
        """
        return sorted(self._game_data.keys())
