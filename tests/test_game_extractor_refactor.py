import plistlib
import types

import pytest
from rman_sample import build_manifest

from riotmanifest.game import (
    ConsistentGameManifestNotFoundError,
    LcuVersionUnavailableError,
    LeagueManifestResolver,
    RegionConfigNotFoundError,
    VersionDisplayMode,
    VersionInfo,
    VersionMatchMode,
)
from riotmanifest.game.factory import _build_game_version_info, _build_lcu_version_info
from riotmanifest.game.metadata import fetch_lcu_data
from riotmanifest.manifest import Manifest


def _make_game_release(version: str, url: str, artifact_type: str = "lol-game-client", platforms=None):
    platforms = platforms or ["windows"]
    return {
        "release": {
            "labels": {
                "riot:artifact_type_id": {"values": [artifact_type]},
                "platform": {"values": platforms},
                "riot:artifact_version_id": {"values": [version]},
            }
        },
        "download": {"url": url},
    }


def test_load_game_data_for_non_default_region(monkeypatch):
    def _fake_http_get_json(url: str):
        assert "version-sets/KR" in url
        return {
            "releases": [
                _make_game_release("14.2.1234500+meta", "https://example.invalid/kr-1420.manifest"),
                _make_game_release("14.2.1234501+meta", "https://example.invalid/kr-1421.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    data.load_game_data(regions=["KR"])
    latest = data.list_game_candidates("KR")[-1]
    assert latest.version is not None
    assert latest.version.normalized_build == "14.2.1234501"
    assert latest.url == "https://example.invalid/kr-1421.manifest"


def test_build_game_extractor_requires_live_region(monkeypatch):
    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", lambda url: {})

    data = LeagueManifestResolver()
    with pytest.raises(RegionConfigNotFoundError, match="EUW"):
        data.build_game_extractor("EUW")


def test_build_game_extractor_uses_resolved_pair(monkeypatch):
    captured = {}

    class _DummyExtractor:
        def __init__(self, manifest, **kwargs):
            captured["manifest"] = manifest
            captured["kwargs"] = kwargs

    monkeypatch.setattr("riotmanifest.extractor.WADExtractor", _DummyExtractor)
    monkeypatch.setattr(
        LeagueManifestResolver,
        "resolve_manifest_pair",
        lambda self, region, match_mode=VersionMatchMode.IGNORE_REVISION: types.SimpleNamespace(
            game=types.SimpleNamespace(
                url="https://example.invalid/euw-live.manifest", manifest_id="71598DE0893FA296"
            )
        ),
    )

    data = LeagueManifestResolver()
    extractor = data.build_game_extractor("EUW", cache_bytes=64)
    assert isinstance(extractor, _DummyExtractor)
    assert captured["manifest"] == "https://example.invalid/euw-live.manifest"
    assert captured["kwargs"]["cache_bytes"] == 64
    assert captured["kwargs"]["expected_id"] == 0x71598DE0893FA296


def test_load_lcu_and_build_extractor(monkeypatch):
    captured = {}

    class _DummyExtractor:
        def __init__(self, manifest, **kwargs):
            captured["manifest"] = manifest
            captured["kwargs"] = kwargs

    def _fake_http_get_json(url: str):
        assert "clientconfig.rpg.riotgames.com" in url
        return {
            "league.live": {
                "platforms": {
                    "win": {
                        "configurations": [
                            {
                                "id": "EUW",
                                "patch_url": "https://example.invalid/lcu-euw.manifest",
                                "metadata": {
                                    "theme_manifest": "https://example.invalid/releases/14.4.1/theme/data"
                                },
                            }
                        ]
                    }
                }
            }
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)
    monkeypatch.setattr("riotmanifest.extractor.WADExtractor", _DummyExtractor)

    data = LeagueManifestResolver()
    data.load_lcu_data()
    assert data.get_lcu_manifest("EUW").url == "https://example.invalid/lcu-euw.manifest"
    assert fetch_lcu_data()["live"]["EUW"]["version_hint"] == "14.4.1"

    extractor = data.build_lcu_extractor("EUW", cache_bytes=1024)
    assert isinstance(extractor, _DummyExtractor)
    assert captured["manifest"] == "https://example.invalid/lcu-euw.manifest"
    assert captured["kwargs"]["cache_bytes"] == 1024


def test_resolve_manifest_pair_prefers_exact_build(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        assert "version-sets/EUW1" in url
        return {
            "releases": [
                _make_game_release("16.5.7496037+meta", "https://example.invalid/game-7496037.manifest"),
                _make_game_release("16.5.7511533+meta", "https://example.invalid/game-7511533.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7511533",
            patch_version="16.5",
            exe_version="16.5.751.1533",
        ),
    )

    pair = data.resolve_manifest_pair("EUW")

    assert pair.lcu.url == "https://example.invalid/lcu-euw.manifest"
    assert pair.game.url == "https://example.invalid/game-7511533.manifest"
    assert str(pair.version) == "16.5"
    assert pair.version.lcu.display_version == "16.5.751.1533"
    assert pair.version.game.display_version == "16.5.7511533"
    assert pair.is_exact_match is True
    assert pair.match_reason == "normalized_build_match"
    assert pair.candidate_count == 2


def test_resolve_manifest_pair_ignore_revision_fallback(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        assert "version-sets/EUW1" in url
        return {
            "releases": [
                _make_game_release("16.5.7496037+meta", "https://example.invalid/game-7496037.manifest"),
                _make_game_release("16.5.7511533+meta", "https://example.invalid/game-7511533.manifest"),
                _make_game_release("16.5.7519084+meta", "https://example.invalid/game-7519084.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7518496",
            patch_version="16.5",
            exe_version="16.5.751.8496",
        ),
    )

    pair = data.resolve_manifest_pair(
        "EUW",
        match_mode=VersionMatchMode.IGNORE_REVISION,
    )

    assert pair.game.url == "https://example.invalid/game-7511533.manifest"
    assert str(pair.version) == "16.5"
    assert pair.is_exact_match is False
    assert pair.match_reason == "ignore_revision_fallback"
    assert pair.region == "EUW"


def test_resolve_manifest_pair_supports_pbe_region_alias(monkeypatch):
    captured = {}

    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                },
                "league.pbe": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "PBE",
                                    "patch_url": "https://example.invalid/lcu-pbe.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.6/PBE/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "PBE1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                },
            }
        captured["url"] = url
        assert "version-sets/PBE1" in url
        return {
            "releases": [
                _make_game_release("16.6.7517822+meta", "https://example.invalid/game-pbe.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.6.7517822",
            patch_version="16.6",
            exe_version="16.6.751.7822",
        ),
    )

    pair = data.resolve_manifest_pair("PBE")

    assert pair.region == "PBE"
    assert pair.lcu.url == "https://example.invalid/lcu-pbe.manifest"
    assert pair.game.url == "https://example.invalid/game-pbe.manifest"
    assert "q%5Bartifact_type_id%5D=lol-game-client" in captured["url"]
    assert "q%5Bplatform%5D=windows" in captured["url"]


def test_resolve_manifest_pair_defaults_to_ignore_revision(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        return {
            "releases": [
                _make_game_release("16.5.7496037+meta", "https://example.invalid/game-7496037.manifest"),
                _make_game_release("16.5.7511533+meta", "https://example.invalid/game-7511533.manifest"),
                _make_game_release("16.5.7519084+meta", "https://example.invalid/game-7519084.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7518496",
            patch_version="16.5",
            exe_version="16.5.751.8496",
        ),
    )

    pair = data.resolve_manifest_pair("EUW")

    assert pair.game.url == "https://example.invalid/game-7511533.manifest"
    assert pair.match_mode is VersionMatchMode.IGNORE_REVISION
    assert pair.match_reason == "ignore_revision_fallback"


def test_resolve_manifest_pair_ignore_revision_raises_when_all_patch_candidates_newer(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        return {
            "releases": [
                _make_game_release("16.5.7511533+meta", "https://example.invalid/game-7511533.manifest"),
                _make_game_release("16.5.7519084+meta", "https://example.invalid/game-7519084.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7509999",
            patch_version="16.5",
            exe_version="16.5.750.9999",
        ),
    )

    with pytest.raises(
        ConsistentGameManifestNotFoundError,
        match="没有不高于 LCU build 16.5.7509999 的 GAME manifest",
    ):
        data.resolve_manifest_pair(
            "EUW",
            match_mode=VersionMatchMode.IGNORE_REVISION,
        )


def test_resolve_manifest_pair_patch_latest_picks_newest_same_patch(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        return {
            "releases": [
                _make_game_release("16.5.7496037+meta", "https://example.invalid/game-7496037.manifest"),
                _make_game_release("16.5.7511533+meta", "https://example.invalid/game-7511533.manifest"),
                _make_game_release("16.5.7519084+meta", "https://example.invalid/game-7519084.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7518496",
            patch_version="16.5",
            exe_version="16.5.751.8496",
        ),
    )

    pair = data.resolve_manifest_pair(
        "EUW",
        match_mode=VersionMatchMode.PATCH_LATEST,
    )

    assert pair.game.url == "https://example.invalid/game-7519084.manifest"
    assert pair.is_exact_match is False
    assert pair.match_reason == "patch_latest_fallback"


def test_resolve_manifest_pair_strict_raises_without_exact_match(monkeypatch):
    def _fake_http_get_json(url: str):
        if "clientconfig.rpg.riotgames.com" in url:
            return {
                "league.live": {
                    "platforms": {
                        "win": {
                            "configurations": [
                                {
                                    "id": "EUW",
                                    "patch_url": "https://example.invalid/lcu-euw.manifest",
                                    "metadata": {
                                        "theme_manifest": "https://example.invalid/channels/public/rccontent/theme/16.5/EUW/manifest.json"
                                    },
                                    "patch_artifacts": [
                                        {
                                            "id": "game_client",
                                            "type": "patchsieve",
                                            "patchsieve": {
                                                "version_set": "EUW1",
                                                "parameters": {
                                                    "artifact_type_id": "lol-game-client",
                                                    "platform": "windows",
                                                },
                                            },
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        return {
            "releases": [
                _make_game_release("16.5.7496037+meta", "https://example.invalid/game-7496037.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    monkeypatch.setattr(
        data._lcu_version_resolver,
        "resolve",
        lambda manifest_url: VersionInfo(
            normalized_build="16.5.7511533",
            patch_version="16.5",
            exe_version="16.5.751.1533",
        ),
    )

    with pytest.raises(ConsistentGameManifestNotFoundError, match="16.5.7511533"):
        data.resolve_manifest_pair(
            "EUW",
            match_mode=VersionMatchMode.STRICT,
        )


def test_extract_windows_version_from_utf16_payload():
    payload = (
        b"prefix"
        + "FileVersion".encode("utf-16le")
        + b"\x00\x00"
        + "16.5.751.1533".encode("utf-16le")
        + b"suffix"
    )

    assert LeagueManifestResolver()._lcu_version_resolver._extract_windows_version(payload) == "16.5.751.1533"


def test_build_game_version_info_normalizes_metadata_version():
    version = _build_game_version_info("16.5.7511533+branch.releases-16-5.content.release")

    assert version.metadata_version == "16.5.7511533"
    assert version.exe_version is None
    assert version.compact_version == "16.5.7511533"
    assert version.dotted_version == "16.5.751.1533"
    assert version.patch_version == "16.5"


def test_build_lcu_version_info_preserves_short_exe_revision():
    version = _build_lcu_version_info("17.1.846.50")

    assert version.exe_version == "17.1.846.50"
    assert version.dotted_version == "17.1.846.50"
    assert version.normalized_build == "17.1.8460050"


def test_build_lcu_version_info_rejects_revision_longer_than_four_digits():
    with pytest.raises(LcuVersionUnavailableError, match="第四段超过 4 位"):
        _build_lcu_version_info("17.1.846.00050")


def test_resolved_version_supports_multiple_display_modes():
    data = VersionInfo(
        normalized_build="16.5.7511533",
        patch_version="16.5",
        exe_version="16.5.751.1533",
    )
    game = VersionInfo(
        normalized_build="16.5.7511533",
        patch_version="16.5",
        metadata_version="16.5.7511533",
    )

    from riotmanifest.game import ResolvedVersion

    resolved = ResolvedVersion(lcu=data, game=game)

    assert str(resolved) == "16.5"
    assert str(resolved.with_display_mode(VersionDisplayMode.LCU)) == "16.5.751.1533"
    assert str(resolved.with_display_mode(VersionDisplayMode.GAME)) == "16.5.7511533"


def _version_manifest(files: dict[str, list[bytes]], *, expected_id: int | None = None) -> Manifest:
    raw, bundles = build_manifest(files)
    return Manifest(
        raw,
        expected_id=expected_id,
        range_source=lambda bundle_id, offset, length: bundles[bundle_id][offset : offset + length],
    )


def test_lcu_version_resolver_caches_by_manifest_url(monkeypatch: pytest.MonkeyPatch) -> None:
    import riotmanifest.game.factory as game_factory

    requests = []
    url = "https://example.invalid/lcu.manifest"

    def open_manifest(source: str, *, expected_id: int | None) -> Manifest:
        requests.append(source)
        payload = "ProductVersion\x00\x0016.5.751.8496".encode("utf-16le")
        return _version_manifest({"LeagueClient.exe": [payload]}, expected_id=expected_id)

    monkeypatch.setattr(game_factory, "Manifest", open_manifest)
    resolver = game_factory._LcuVersionResolver()
    first = resolver.resolve(url)
    second = resolver.resolve(url)

    assert first.normalized_build == "16.5.7518496"
    assert first is second
    assert requests == [url]


def test_lcu_version_resolver_supports_macos_plist() -> None:
    import riotmanifest.game.factory as game_factory

    payload = plistlib.dumps({"CFBundleVersion": "16.5.751.8496"})
    with _version_manifest({"Contents/LoL/LeagueClient.app/Contents/Info.plist": [payload]}) as manifest:
        version = game_factory._LcuVersionResolver()._resolve_from_manifest(manifest)

    assert version.normalized_build == "16.5.7518496"
    assert version.exe_version == "16.5.751.8496"


def test_lcu_version_resolver_requires_precise_version_carrier() -> None:
    import riotmanifest.game.factory as game_factory

    resolver = game_factory._LcuVersionResolver()
    with (
        _version_manifest({"system.yaml": [b"branch: Releases/16.5"]}) as manifest,
        pytest.raises(LcuVersionUnavailableError, match="只能解析到补丁版本 16.5"),
    ):
        resolver._resolve_from_manifest(manifest)
    with (
        _version_manifest({"other": [b"payload"]}) as manifest,
        pytest.raises(LcuVersionUnavailableError, match="不存在可用的 LCU 版本载体"),
    ):
        resolver._resolve_from_manifest(manifest)


def test_list_game_candidates_requires_game_version_set() -> None:
    import riotmanifest.game.factory as game_factory

    resolver = LeagueManifestResolver()
    resolver._lcu_data["EUW"] = game_factory._RegionConfigRecord(
        canonical_region="EUW",
        patchline="live",
        lcu_config_id="EUW",
        launcher_region="EUW",
        manifest_url="https://example.invalid/lcu-euw.manifest",
        manifest_id="euw",
        version_hint="16.5",
        game_version_set="",
        game_artifact_type="lol-game-client",
        game_platform="windows",
        aliases=("EUW",),
    )
    resolver._region_aliases["EUW"] = "EUW"

    with pytest.raises(RegionConfigNotFoundError, match="GAME version-set"):
        resolver.list_game_candidates("EUW")


def test_resolve_manifest_pair_rejects_versionless_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    import riotmanifest.game.factory as game_factory

    resolver = LeagueManifestResolver()
    resolver._game_data["KR"] = [
        game_factory.ManifestRef(
            artifact_group="game",
            region="KR",
            source="sieve",
            url="https://example.invalid/kr.manifest",
            manifest_id="kr",
            version=None,
        )
    ]

    monkeypatch.setattr(
        resolver,
        "_resolve_region_record",
        lambda region: types.SimpleNamespace(
            canonical_region="KR",
            manifest_url="https://example.invalid/lcu.manifest",
            manifest_id="lcu",
            game_version_set="KR",
        ),
    )
    monkeypatch.setattr(
        resolver._lcu_version_resolver, "resolve", lambda url: _build_lcu_version_info("14.2.123.4501")
    )
    with pytest.raises(ConsistentGameManifestNotFoundError, match="14.2"):
        resolver.resolve_manifest_pair("KR")
