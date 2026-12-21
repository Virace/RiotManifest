"""3.0 区域发现与可选提取器的导入边界."""

import builtins

import pytest

from riotmanifest.game import LeagueManifestResolver


def test_resolver_without_wad(monkeypatch: pytest.MonkeyPatch) -> None:
    """禁用 league-tools 后仍可查询版本；创建提取器应先提示安装."""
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
    for build in (resolver.build_game_extractor, resolver.build_lcu_extractor):
        with pytest.raises(ModuleNotFoundError, match=r"riotmanifest\[wad\]"):
            build("KR")
    assert len(requests) == 1
