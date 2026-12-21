import builtins

import pytest

from riotmanifest.game import (
    LeagueManifestResolver,
    RegionConfigNotFoundError,
)
from riotmanifest.game.metadata import (
    fetch_game_data,
    fetch_lcu_data,
    first_value,
    parse_game_release,
    version_key,
)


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


def test_game_static_helpers_cover_branches():
    assert first_value([]) is None
    assert first_value("not-list") is None
    assert first_value([123]) == "123"
    assert version_key("14..A-B") == ((0, 14), (1, "a"), (1, "b"))


@pytest.mark.parametrize(
    "release",
    [
        _make_game_release("14.1.0+meta", "https://example.invalid/a.manifest", artifact_type="lcu"),
        _make_game_release("14.1.0+meta", "https://example.invalid/a.manifest", platforms=["mac"]),
        {
            "release": {
                "labels": {
                    "riot:artifact_type_id": {"values": ["lol-game-client"]},
                    "platform": {"values": ["windows"]},
                    "riot:artifact_version_id": {"values": []},
                }
            },
            "download": {"url": "https://example.invalid/a.manifest"},
        },
        {
            "release": {
                "labels": {
                    "riot:artifact_type_id": {"values": ["lol-game-client"]},
                    "platform": {"values": ["windows"]},
                    "riot:artifact_version_id": {"values": ["14.1.0"]},
                }
            },
            "download": {},
        },
    ],
)
def test_parse_game_release_filters_invalid_inputs(release):
    assert parse_game_release(release) is None


def test_fetch_game_data_adds_server_side_filters(monkeypatch):
    captured = {}

    def _fake_http_get_json(url: str):
        captured["url"] = url
        return {
            "releases": [
                _make_game_release("14.2.1234501+meta", "https://example.invalid/kr-1421.manifest"),
            ]
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    result = fetch_game_data("KR", published=True)

    assert result == [{"version": "14.2.1234501", "url": "https://example.invalid/kr-1421.manifest"}]
    assert "version-sets/KR" in captured["url"]
    assert "q%5Bartifact_type_id%5D=lol-game-client" in captured["url"]
    assert "q%5Bplatform%5D=windows" in captured["url"]
    assert "q%5Bpublished%5D=true" in captured["url"]


def test_load_lcu_data_non_dict_response(monkeypatch):
    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", lambda url: [])

    data = LeagueManifestResolver()
    data.load_lcu_data()

    assert data.available_regions() == []


def test_load_lcu_data_skips_invalid_configs(monkeypatch):
    def _fake_http_get_json(url: str):
        return {
            "league.live": {
                "platforms": {
                    "win": {
                        "configurations": [
                            {
                                "id": "A",
                                "patch_url": "https://example.invalid/a.manifest",
                                "metadata": {"theme_manifest": 1},
                            },
                            {
                                "id": "B",
                                "patch_url": "https://example.invalid/b.manifest",
                                "metadata": {"theme_manifest": "bad/path"},
                            },
                            {
                                "id": "EUW",
                                "patch_url": "https://example.invalid/euw.manifest",
                                "metadata": {"theme_manifest": "https://example.invalid/releases/14.4.1/theme/data"},
                            },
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
                                "patch_url": "https://example.invalid/pbe.manifest",
                                "metadata": {"theme_manifest": "https://example.invalid/releases/14.4.1/theme/pbe"},
                            },
                        ]
                    }
                }
            },
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    data.load_lcu_data()

    assert data.get_lcu_manifest("EUW").url == "https://example.invalid/euw.manifest"
    assert data.get_lcu_manifest("PBE").url == "https://example.invalid/pbe.manifest"
    records = fetch_lcu_data()
    assert records["live"]["EUW"]["version_hint"] == "14.4.1"
    assert records["pbe"]["PBE"]["version_hint"] == "14.4.1"
    assert data.available_regions() == ["A", "B", "EUW", "PBE"]


def test_load_game_data_skips_non_dict_release_and_available_regions(monkeypatch):
    def _fake_http_get_json(url: str):
        if "version-sets/KR" in url:
            return {
                "releases": [
                    123,
                    _make_game_release("14.2.1234501+meta", "https://example.invalid/kr-1421.manifest"),
                ]
            }
        return {
            "releases": [],
        }

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    data = LeagueManifestResolver()
    data.load_game_data(regions=["KR", "EUW1"])

    (candidate,) = data.list_game_candidates("KR")
    assert candidate.version is not None
    assert candidate.version.normalized_build == "14.2.1234501"
    assert candidate.url == "https://example.invalid/kr-1421.manifest"
    assert data.available_game_regions() == ["EUW1", "KR"]


def test_get_lcu_manifest_requires_live_region(monkeypatch):
    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", lambda url: {})

    data = LeagueManifestResolver()
    with pytest.raises(RegionConfigNotFoundError, match="EUW"):
        data.get_lcu_manifest("EUW")


def test_metadata_helper_normalizes_region_alias_inputs() -> None:
    import riotmanifest.game.metadata as game_metadata

    raw_aliases = ["BR1", "br1", 123]

    assert game_metadata._extract_patchline_id(123) is None
    assert game_metadata._extract_patchline_id("league.live") == "live"
    assert game_metadata._extract_patchline_id("   ") is None
    assert game_metadata._extract_launcher_region("--region=BR") is None
    assert game_metadata._extract_launcher_region([1, "--locale=pt_BR", "--region=", "--region=BR"]) == "BR"
    assert game_metadata._collect_region_aliases(
        " br ",
        "BR",
        None,
        "",
        extra_aliases=raw_aliases,
    ) == ["BR", "BR1"]


def test_load_lcu_data_supports_version_set_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_http_get_json(url: str):
        assert "clientconfig.rpg.riotgames.com" in url
        return {
            1: {
                "platforms": {
                    "win": {
                        "configurations": [
                            {
                                "id": "IGNORED",
                                "patch_url": "https://example.invalid/ignored.manifest",
                            }
                        ]
                    }
                }
            },
            "league.live": {
                "platforms": {
                    "win": {
                        "configurations": [
                            {
                                "id": "BR",
                                "patch_url": "https://example.invalid/br.manifest",
                                "metadata": {"theme_manifest": "https://example.invalid/releases/16.5.1/theme/data"},
                                "region_data": {
                                    "default_region": "BR",
                                    "available_regions": ["BR", "BR1"],
                                },
                                "launcher": {
                                    "arguments": [123, "--locale=pt_BR", "--region=BR"],
                                },
                                "patch_artifacts": [
                                    {
                                        "id": "game_client",
                                        "type": "patchsieve",
                                        "patchsieve": {
                                            "version_set": "BR1",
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

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", _fake_http_get_json)

    resolver = LeagueManifestResolver()
    resolver.load_lcu_data()

    manifest = resolver.get_lcu_manifest("BR1")

    assert manifest.region == "BR"
    assert manifest.url == "https://example.invalid/br.manifest"
    assert resolver.available_regions() == ["BR"]


def test_resolver_without_wad(monkeypatch: pytest.MonkeyPatch) -> None:
    """禁用 league-tools 后仍可查询版本."""
    original = builtins.__import__

    def import_without_wad(name, *args, **kwargs):
        if name.split(".", 1)[0] == "league_tools":
            raise ModuleNotFoundError(name="league_tools")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_wad)
    requests = []

    def get_json(url: str) -> dict:
        requests.append(url)
        return {"releases": []}

    monkeypatch.setattr("riotmanifest.game.metadata.http_get_json", get_json)
    resolver = LeagueManifestResolver()
    resolver.load_game_data(["KR"])
    assert resolver.list_game_candidates("KR") == []
    assert len(requests) == 1
